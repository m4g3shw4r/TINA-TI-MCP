"""Synthetic OBSS records and offline component sweep integration checks."""

import hashlib
from pathlib import Path
import struct
import sys
import tempfile
import unittest

from mcp.server.mcpserver.exceptions import ToolError

from server import build_server
from test_batch import BatchFixture

import schematic
if sys.platform == "win32":
    import desktop
    import win32con as con
    import win32gui as gui


def record(tag, version, payload):
    """Wrap an isolated synthetic record with its byte length."""
    return struct.pack("<HHI", tag, version, len(payload)) + payload


def passive(label="R1", tag=522, value=1000, version=66):
    """Construct a minimal record with independently placed field markers."""
    name = label.encode() + b"\0"
    identity = b"0123456720260101000000\0"
    pins = b"\x02" if version == 53 else b"\x02\0\0\0"
    prefix = (bytes(9) + bytes([len(name)]) + name + bytes(2) + pins
              + bytes([len(identity)]) + identity)
    marker = b"\x01\0\x01" if version == 66 else b"\0\0\x01"
    trailer = {522: 57, 523: 68 if version == 66 else 67, 524: 67 if version == 66 else 66}
    return record(tag, version, prefix.ljust(108, b"\0") + marker
                  + struct.pack("<dfH", value, 5, 1) + bytes(trailer[tag]))


def source_record(label, tag, level, signal=b"", version=66):
    """Build an independent source with a nonempty footprint and a fixed resistance."""
    name = label.encode() + b"\0"
    pins = b"\x02" if version == 53 else b"\x02\0\0\0"
    header = (bytes(9) + bytes([len(name)]) + name + bytes(2) + pins
              + b"\x170123456720260101000000\0\x04ABC\0")
    flags = bytes(51) + (b"\x01\0\x01" if version == 66 else b"\x01")
    tail = (struct.pack("<BdB", 0, 1e6, 1) if tag in (0x20E, 0x210)
            else struct.pack("<Bd", 0, 0))
    return record(tag, version, header + flags + struct.pack("<d", level) + signal
                  + tail + b"\0\x01\0\0")


def circuit(*records):
    """Keep an unrelated opaque record in every fixture to check preservation."""
    return (b"OBSS\x1a\x01" + bytes(5) + record(2, 0, b"\x14Circuit Description\0\x06V1.10\0")
            + record(512, 21, b"fixture") + record(0x106, 1, b"R1 1000")
            + b"".join(records) + record(255, 0, b""))


SOURCE = circuit(passive(), passive("C1", 523, 1e-9), passive("L1", 524, 2e-3))
SWEEP = {"source": "input.tsc", "analysis": "transient", "parameters": {"end_seconds": 0.002},
         "component_axes": {"R1": {"unit": "ohm", "values": [1000, 2200]}}}


class SchematicFiles(unittest.IsolatedAsyncioTestCase):
    """Exercise the real offline tools against a private workspace."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "input.tsc"
        self.source.write_bytes(SOURCE)
        self.server = build_server(self.root, None, False)

    async def call(self, tool, **arguments):
        return (await self.server.call_tool(tool, arguments)).structured_content

    async def test_edit_changes_only_requested_binary64_fields(self):
        listing = await self.call("tina_list_components", filename=self.source.name)
        self.assertEqual([item["unit"] for item in listing["components"]], ["ohm", "F", "H"])
        result = await self.call("tina_edit_components", source=self.source.name, filename="edited.tsc",
                                 changes={"R1": {"unit": "ohm", "value": 3300},
                                          "C1": {"unit": "F", "value": 47e-9}})
        expected = circuit(passive(value=3300), passive("C1", 523, 47e-9), passive("L1", 524, 2e-3))
        self.assertEqual((self.root / "edited.tsc").read_bytes(), expected)
        self.assertEqual(result["sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(self.source.read_bytes(), SOURCE)

    async def test_rejects_unsafe_or_ambiguous_changes(self):
        for label, unit, value, target in [("R1", "F", 1, "bad.tsc"), ("R9", "ohm", 1, "bad.tsc"),
                                          ("R1", "ohm", 1, "input.tsc"), ("C1", "F", 0, "bad.tsc"),
                                          ("R1", "ohm", -1, "bad.tsc"), ("R1", "ohm", 1, "../out.tsc")]:
            with self.subTest(label=label, target=target), self.assertRaises(ToolError):
                await self.call("tina_edit_components", source=self.source.name, filename=target,
                                changes={label: {"unit": unit, "value": value}})
        self.assertEqual(list(self.root.iterdir()), [self.source])
        self.assertEqual(self.source.read_bytes(), SOURCE)

    async def test_component_grid_is_preflighted_and_each_copy_uses_the_source(self):
        plan = {**SWEEP, "component_axes": {**SWEEP["component_axes"],
                                           "C1": {"unit": "F", "values": [1e-9, 2e-9]}}}
        preview = await self.call("tina_plan_batch", plan=plan)
        self.assertEqual(preview["run_count"], 4)
        self.assertEqual(list(self.root.iterdir()), [self.source])
        prepared = await self.call("tina_prepare_component_sweep", plan=plan)
        pairs = []
        for run in prepared["runs"]:
            part = schematic.inspect(Path(run["schematic"]["path"]).read_bytes())
            pairs.append((part["C1"].value, part["R1"].value))
            self.assertEqual(run["schematic"]["source_sha256"], preview["source_sha256"])
        self.assertEqual(pairs, [(1e-9, 1000), (1e-9, 2200), (2e-9, 1000), (2e-9, 2200)])

    async def test_unknown_reference_prevents_all_writes(self):
        plan = {**SWEEP, "component_axes": {**SWEEP["component_axes"], "R9": {"unit": "ohm", "values": [1]}}}
        with self.assertRaisesRegex(ToolError, "R9"):
            await self.call("tina_prepare_component_sweep", plan=plan)
        self.assertEqual(list(self.root.iterdir()), [self.source])

    async def test_edit_dc_and_signal_values_preserves_all_other_bytes(self):
        def design(voltage, current, offset, amplitude, frequency, phase):
            signal = struct.pack("<BBddd", 0, 4, amplitude, frequency, phase)
            return circuit(passive(), source_record("V1", 0x244, voltage),
                           source_record("IS1", 0x20E, current, version=54),
                           source_record("Iin", 0x210, offset, signal))

        original = design(5, 0.001, 0, 0.1, 60, -90)
        self.source.write_bytes(original)
        listing = await self.call("tina_list_components", filename=self.source.name)
        self.assertEqual([item["reference"] for item in listing["components"]],
                         ["R1", "V1", "IS1", "Iin@offset", "Iin@amplitude", "Iin@frequency", "Iin@phase"])
        result = await self.call("tina_edit_components", source=self.source.name, filename="new.tsc",
                                 changes={"V1": {"unit": "V", "value": -5},
                                          "IS1": {"unit": "A", "value": 0},
                                          "Iin@offset": {"unit": "A", "value": -0.002},
                                          "Iin@amplitude": {"unit": "A", "value": 0.02},
                                          "Iin@frequency": {"unit": "Hz", "value": 500},
                                          "Iin@phase": {"unit": "deg", "value": 45}})
        self.assertEqual(result["changes"]["Iin@phase"]["previous"], -90)
        self.assertEqual((self.root / "new.tsc").read_bytes(), design(-5, 0, -0.002, 0.02, 500, 45))
        self.assertEqual(self.source.read_bytes(), original)

    async def test_entire_signal_grid_checked_before_writing(self):
        signal = struct.pack("<BBddd", 1, 5, 1, 1000, 0.0004)
        self.source.write_bytes(circuit(source_record("Vin:1", 0x211, 0, signal)))
        axes = {"Vin:1@frequency": {"unit": "Hz", "values": [1000, 2000]}}
        with self.assertRaisesRegex(ToolError, "half a period"):
            await self.call("tina_prepare_component_sweep", plan={**SWEEP, "component_axes": axes})
        self.assertEqual(list(self.root.iterdir()), [self.source])
        axes["Vin:1@edge"] = {"unit": "s", "values": [0, 0.00025]}
        result = await self.call("tina_prepare_component_sweep", plan={**SWEEP, "component_axes": axes})
        self.assertEqual(len(result["runs"]), 4)
        last = Path(result["runs"][-1]["schematic"]["path"])
        expected = struct.pack("<BBddd", 1, 5, 1, 2000, 0.00025)
        self.assertEqual(last.read_bytes(), circuit(source_record("Vin:1", 0x211, 0, expected)))

    async def test_invalid_source_changes_leave_workspace_untouched(self):
        self.source.write_bytes(circuit(source_record("VS", 0x20F, 5, version=53),
                                        source_record("IG", 0x210, 0, struct.pack("<BBdd", 0, 1, 1, 1)),
                                        source_record("VG", 0x211, 0, struct.pack("<BBdd", 0, 6, 1, 60))))
        for key, unit, value in [("VS", "A", 1), ("VS", "V", True), ("VS", "V", "5"),
                                 ("IG@width", "s", 0), ("IG@frequency", "Hz", 1),
                                 ("VG@frequency", "Hz", -1), ("VG@phase", "deg", 20)]:
            with self.subTest(key=key, value=value), self.assertRaises(ToolError):
                await self.call("tina_edit_components", source=self.source.name, filename="bad.tsc",
                                changes={key: {"unit": unit, "value": value}})
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_ambiguous_and_unsupported_sources_are_not_editable(self):
        step = struct.pack("<BBdd", 0, 2, 2, 0)
        data = circuit(passive(), source_record("V1", 0x244, 5), source_record("v1", 0x211, 0, step),
                       source_record("IG", 0x210, 1, b"\0\x09"),
                       source_record("IS", 0x20E, 1, version=51))
        self.assertEqual(list(schematic.inspect(data)), ["R1"])

    def test_generator_parameter_keys_depend_on_signal_type(self):
        for wave, values, keys in [
            (1, [2, 0.5], ["amplitude", "width"]),
            (2, [-2, 0], ["amplitude", "delay"]),
            (3, [1] * 9, []),
            (4, [1, 30, -45], ["amplitude", "frequency", "phase"]),
            (5, [1, 60, 1e-6], ["amplitude", "frequency", "edge"]),
            (6, [2, 100], ["amplitude", "frequency"]),
            (7, [3, 50, 90], ["amplitude", "frequency", "phase"]),
        ]:
            with self.subTest(wave=wave):
                signal = struct.pack(f"<BB{len(values)}d", 0, wave, *values)
                parts = schematic.inspect(circuit(source_record("VG", 0x211, -1, signal, version=57)))
                expected = {"VG@offset": -1, **{f"VG@{k}": v for k, v in zip(keys, values)}}
                self.assertEqual({key: part.value for key, part in parts.items()}, expected)

    def test_malformed_known_source_layouts_rejected(self):
        for part in (source_record("VG", 0x211, 0, b"\0\x05" + bytes(23)),
                     source_record("IG", 0x210, 0, struct.pack("<BBdd", 0, 6, 1, -60)),
                     source_record("IS", 0x20E, float("inf")),
                     source_record("VS", 0x20F, 1).replace(b"ABC\0", b"ABCD")):
            with self.assertRaises(ValueError):
                schematic.inspect(circuit(part))

    def test_all_supported_passive_layouts(self):
        for revision in (53, 54, 55, 57, 66):
            for tag, label in [(522, "R1"), (523, "C1"), (524, "L1")]:
                with self.subTest(revision=revision, tag=tag):
                    part = schematic.inspect(circuit(passive(label, tag, 0.007, revision)))[label]
                    self.assertEqual(part.value, 0.007)

    def test_invalid_and_ambiguous_records_fail_closed(self):
        for data in [SOURCE + b"x", circuit(passive(version=51)), circuit(passive(), passive("r1")),
                     circuit(passive(), passive(tag=0x20a).replace(b"\x0a\x02", b"\x3a\x02", 1)),
                     circuit(passive(value=float("nan"))), circuit(passive().replace(b"\x01\0\x01", b"bad"))]:
            with self.assertRaises(ValueError):
                schematic.inspect(data)
        for end in range(len(SOURCE)):
            with self.assertRaises(ValueError):
                schematic.inspect(SOURCE[:end])


class ComponentRuns(BatchFixture):
    """Simulate File > Open in addition to the analysis and result dialogs."""

    def setUp(self):
        super().setUp()
        (self.root / "input.tsc").write_bytes(SOURCE)
        gui.AppendMenu(gui.GetSubMenu(self.menu, 0), con.MF_STRING, 83, "&Open...")
        self.opening = False
        self.wrong_title = False
        self.tamper = False
        self.opened = []
        self.field = "R1"
        original = gui.GetWindow.side_effect
        gui.GetWindow.side_effect = lambda h, flag: self.editor if self.opening else original(h, flag)

    def message(self, hwnd, msg, size, buffer):
        if self.opening and hwnd == self.button and msg == con.WM_GETTEXT:
            buffer.value = "&Open"
            return len(buffer.value)
        response = super().message(hwnd, msg, size, buffer)
        if self.opening and self.tamper and msg == con.WM_SETTEXT:
            Path(self.destination).write_bytes(b"changed test fixture")
        return response

    def dispatch(self, hwnd, message, command, unused):
        if hwnd == self.editor and command == 83:
            self.opening = self.visible = True
            self.titles[self.dialog] = "Open"
            return
        if self.opening and hwnd == self.button:
            self.opening = self.visible = False
            self.titles[self.dialog] = "Save As"
            path = Path(self.destination)
            self.opened.append(schematic.inspect(path.read_bytes())[self.field].value)
            title = ("other" if self.wrong_title else path.stem) + " - Schematic Editor"
            self.windows[self.editor] = title
            current = {"editor_id": f"{len(self.opened):024x}", "title": title}
            desktop.editor_window.return_value = current
            desktop.editors.return_value = {self.editor: current}
            return
        super().dispatch(hwnd, message, command, unused)
        if hwnd == self.ok and self.field == "IS1":
            # Synthetic load voltage across 1 kohm, using the actual opened variant.
            self.samples = f"Time\tV\n0\t0\n0.002\t{self.opened[-1] * 1000}\n".encode()

    async def test_source_sweep_compares_exports_against_first_variant(self):
        self.field = "IS1"
        data = circuit(passive(), source_record("IS1", 0x20E, 0.001))
        (self.root / "input.tsc").write_bytes(data)
        currents = [0.001, 0, 0.003]
        report = await self.execute({**SWEEP, "component_axes": {"IS1": {"unit": "A", "values": currents}}})
        self.assertEqual(report["status"], "completed", report.get("failure"))
        self.assertEqual(self.opened, currents)
        runs = report["runs"]
        self.assertEqual([run["metrics"][0]["delta_max"] for run in runs], [0, -1, 2])
        self.assertEqual([run["schematic"]["changes"]["IS1"]["value"] for run in runs], currents)
        self.assertEqual((self.root / "input.tsc").read_bytes(), data)

    async def test_sweep_links_each_export_to_opened_copy(self):
        report = await self.execute(SWEEP)
        self.assertEqual(report["status"], "completed", report.get("failure"))
        self.assertEqual(self.opened, [1000, 2200])
        for index, run in enumerate(report["runs"]):
            self.assertIn(Path(run["schematic"]["filename"]).stem, run["editor_title"])
            self.assertEqual(run["schematic"]["changes"]["R1"]["value"], self.opened[index])
        self.assertEqual(report["runs"][1]["metrics"][0]["delta_max"], 1)
        self.assertEqual((self.root / "input.tsc").read_bytes(), SOURCE)

    async def test_wrong_document_stops_before_analysis(self):
        self.wrong_title = True
        report = await self.execute(SWEEP)
        self.assertEqual(report["failure"]["stage"], "open_schematic")
        self.assertEqual(self.count, 0)

    async def test_modified_copy_is_never_opened(self):
        self.tamper = True
        report = await self.execute(SWEEP)
        self.assertIn("changed", report["failure"]["reason"])
        self.assertEqual(self.opened, [])
