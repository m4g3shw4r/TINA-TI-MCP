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


def model_record(label, tag, pins, descriptor, body):
    """Frame a synthetic revision 57 device independently of the model reader."""
    def string(value):
        return bytes([len(value) + 1]) + value + b"\0"

    header = (bytes(9) + string(label.encode()) + bytes(2) + struct.pack("<I", pins)
              + string(b"0123456720260101000000") + string(b"") + bytes(51) + b"\x01")
    return record(tag, 57, header + string(b"Demo") + string(descriptor) + body)


def card(*lines, tag=0x218, label="D1"):
    """Wrap one embedded SPICE card with byte-length lines and vendor metadata."""
    diode = tag in (0x218, 0x241)
    body = b"\x01" + struct.pack("<I", len(lines))
    for line in lines:
        body += bytes([len(line) + 1]) + line + bytes(5)
    body += b"\x04Mfr\0" + bytes(36 if diode else 49)
    return model_record(label, tag, 2 if diode else 3, b"Standard" if diode else b"SPICE-BJT (3F5)", body)


def opamp(offset):
    """Create a standard five-pin op-amp with a 20-double parameter block."""
    values = struct.pack("<20d", 200000, 1e13, 75, 13e6, 15, 9450000, offset, *([0] * 13))
    return model_record("OP1", 0x256, 5, b"Standard", b"\0\x01\xa0\0" + values + bytes(20))


def vendor_macro(label="U1", gain=b"100"):
    """Frame a two-pin vendor subcircuit with an unrelated sibling and a local model."""
    lines = [b".SUBCKT STAGE A B PARAMS: GAIN=" + gain, b".param OFF=-2m",
             b".model Inner D(IS=1p RS=1)", b".ends STAGE",
             b".subckt OTHER 1 2", b".param gain=777", b".ends OTHER"]
    payload = struct.pack("<BBI", 0, 1, len(lines))
    for line in lines:
        payload += bytes([len(line) + 1]) + line + bytes(5)
    payload += b"\0\x01\0\x01\x02\0\0\0" + bytes(50)
    return model_record(label, 0x23A, 2, b"macro", payload)


def nested_macro(label, *children):
    """Wrap child records in an embedded length-prefixed circuit."""
    inner = (b"OBSS\x1a\x01" + bytes(5) + record(512, 21, b"fixture")
             + b"".join(children) + record(255, 0, b""))
    body = b"\0" + struct.pack("<I", len(inner)) + inner + b"\0\xff\xff" + bytes(40)
    return model_record(label, 0x23A, 2, b"macro", body)


def circuit(*records):
    """Keep an unrelated opaque record in every fixture to check preservation."""
    return (b"OBSS\x1a\x01" + bytes(5) + record(2, 0, b"\x14Circuit Description\0\x06V1.10\0")
            + record(512, 21, b"fixture") + record(0x106, 1, b"R1 1000")
            + b"".join(records) + record(255, 0, b""))


SOURCE = circuit(passive(), passive("C1", 523, 1e-9), passive("L1", 524, 2e-3))
SWEEP = {"source": "input.tsc", "analysis": "transient", "parameters": {"end_seconds": 0.002},
         "component_axes": {"R1": {"unit": "ohm", "values": [1000, 2200]}}}
LIBRARY = b"* library\r\n.subckt Stage A B\r\n.param Gain=100\r\n.ends Stage\r\n"
LIB_SWEEP = {**SWEEP, "source": "demo.lib",
             "component_axes": {"SUB:STAGE@GAIN": {"unit": "raw", "values": [100, 50, 200]}}}
TARGET = {"filename": "input.tsc", "bindings": {"SUB:STAGE@GAIN": "U1/SUB:STAGE@GAIN"}}
DERIVED_SWEEP = {**SWEEP, "source": "stage.lib", "target": TARGET,
                 "component_axes": {"GLOBAL@RF": {"unit": "raw", "values": [1000, 2000, 500]}}}


def include_chain(root):
    """Create a library whose embedded gain depends on a parameter two includes away."""
    (root / "stage.lib").write_bytes(b'.include "gain stage.inc" ; origin\r\n')
    (root / "gain stage.inc").write_bytes(
        b".INC 'values.mod'\n.subckt STAGE A B\n.param gain={RF / Rin}\n.ends STAGE")
    (root / "values.mod").write_bytes(b"\xef\xbb\xbf.param RF=1k Rin=10")
    (root / "input.tsc").write_bytes(circuit(vendor_macro()))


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

    async def test_edit_external_preserves_scopes_comments_crlf_and_bom(self):
        source = (b"\xef\xbb\xbf* demo\r\n.subckt outer 1 2\r\n.param offset=-5m ; untouched\r\n"
                  b".subckt IN 1 2 PARAMS: Gain=10\r\n.model Q1 PNP (IS=2p\r\n+ BF=125)\r\n"
                  b".ends IN\r\n.ends outer\r\n.model Q1 NPN BF=80\r\n")
        path = self.root / "external.mod"
        path.write_bytes(source)
        listing = await self.call("tina_list_components", filename=path.name)
        fields = {item["reference"]: item for item in listing["components"]}
        self.assertEqual(fields["SUB:OUTER@OFFSET"]["value"], -0.005)
        self.assertEqual(fields["SUB:OUTER/SUB:IN@GAIN"]["unit"], "raw")
        changes = {"SUB:OUTER/SUB:IN/MODEL:Q1@BF": {"unit": "1", "value": 2000},
                   "SUB:OUTER@OFFSET": {"unit": "raw", "value": -0.01}}
        await self.call("tina_edit_components", source=path.name, filename="edit.mod", changes=changes)
        expected = source.replace(b"125", b"2000").replace(b"-5m", b"-0.01")
        self.assertEqual((self.root / "edit.mod").read_bytes(), expected)
        self.assertEqual(path.read_bytes(), source)

    async def test_external_sweep_offline_without_target_creates_models_only(self):
        (self.root / "demo.lib").write_bytes(LIBRARY)
        report = await self.call("tina_prepare_component_sweep", plan=LIB_SWEEP)
        outputs = [Path(run["external_model"]["path"]) for run in report["runs"]]
        self.assertEqual([path.read_bytes() for path in outputs],
                         [LIBRARY.replace(b"100", value) for value in (b"100", b"50", b"200")])
        self.assertEqual(list(self.root.glob("*.tsc")), [self.source])

    async def test_include_chain_edit_inlines_copies_and_recalculates_dependencies(self):
        include_chain(self.root)
        originals = {p: p.read_bytes() for p in self.root.iterdir()}
        listing = await self.call("tina_list_components", filename="stage.lib")
        gain = next(x for x in listing["components"] if x["reference"] == "SUB:STAGE@GAIN")
        self.assertEqual(gain["value"], 100)
        self.assertEqual(gain["dependencies"], ["GLOBAL@RF", "GLOBAL@RIN"])
        self.assertEqual(listing["includes"]["values.mod"], hashlib.sha256(originals[self.root/"values.mod"]).hexdigest())
        await self.call("tina_edit_components", source="stage.lib", filename="out.lib", changes={
            "GLOBAL@RF": {"unit": "raw", "value": 1500},
            "SUB:STAGE@GAIN": {"unit": "raw", "expression": "1 + RF / Rin"}})
        output = (self.root / "out.lib").read_bytes()
        self.assertEqual(output, b".param RF=1500 Rin=10\n.subckt STAGE A B\n.param gain={1 + RF / Rin}\n.ends STAGE\r\n")
        self.assertEqual(schematic.Snapshot.load(self.root, "out.lib").parts["SUB:STAGE@GAIN"].value, 151)
        self.assertTrue(all(p.read_bytes() == raw for p, raw in originals.items()))

    async def test_local_forward_references_and_model_formula_sweep(self):
        (self.root / "scoped.lib").write_bytes(
            b".param x=8\n.subckt A 1 2\n.model Q NPN (BF={gain * 2})\n"
            b".param gain='sqrt(x) + max(1, y)' y=2 x=9\n.ends A\n.param z={-2^2 + 2**3**2}")
        snapshot = schematic.Snapshot.load(self.root, "scoped.lib")
        self.assertEqual(snapshot.parts["GLOBAL@Z"].value, 508)
        self.assertEqual(snapshot.parts["SUB:A/MODEL:Q@BF"].value, 10)
        plan = {**SWEEP, "source": "scoped.lib", "component_axes": {"SUB:A@X": {"unit": "raw", "values": [9, 16]}}}
        report = await self.call("tina_prepare_component_sweep", plan=plan)
        values = [schematic.Snapshot.load(self.root, r["external_model"]["filename"]).parts["SUB:A/MODEL:Q@BF"].value
                  for r in report["runs"]]
        self.assertEqual(values, [10, 12])

    async def test_sweeping_a_formula_replaces_it_even_at_nominal_value(self):
        (self.root / "stage.lib").write_bytes(b".param A=2 B={A*5}\n")
        plan = {**SWEEP, "source": "stage.lib", "component_axes": {
            "GLOBAL@A": {"unit": "raw", "values": [3, 4]}, "GLOBAL@B": {"unit": "raw", "values": [10]}}}
        report = await self.call("tina_prepare_component_sweep", plan=plan)
        self.assertEqual([Path(r["external_model"]["path"]).read_bytes() for r in report["runs"]],
                         [b".param A=3 B=10\n", b".param A=4 B=10\n"])

    async def test_nested_macro_formula_updates_every_length_and_resolves_locally(self):
        self.source.write_bytes(circuit(nested_macro("Box", vendor_macro())))
        key = "Box/U1/SUB:STAGE@GAIN"
        report = await self.call("tina_edit_components", source=self.source.name, filename="new.tsc",
                                 changes={key: {"unit": "raw", "expression": "abs(OFF) * 50k"}})
        self.assertEqual(report["changes"][key]["value"], 100)
        self.assertEqual(report["changes"][key]["dependencies"], ["Box/U1/SUB:STAGE@OFF"])
        self.assertEqual((self.root / "new.tsc").read_bytes(),
                         circuit(nested_macro("Box", vendor_macro(gain=b"{abs(OFF) * 50k}"))))

    async def test_formula_input_rejects_unsafe_or_invalid_computation_before_writing(self):
        (self.root / "test.lib").write_bytes(b".param A=2 B={A*3}\n")
        for expression in ["B + 1", "unknown", "1/0", "sqrt(-1)", "10**1000", "1 +",
                           "1,2", "1\n.include bad.inc", "1} X={2", "open(1)", "__import__('os')",
                           "(" * 20 + "1" + ")" * 20, "1+" * 50 + "1"]:
            with self.subTest(expr=expression), self.assertRaises(ToolError):
                await self.call("tina_edit_components", source="test.lib", filename="bad.lib",
                                changes={"GLOBAL@A": {"unit": "raw", "expression": expression}})
        self.assertFalse((self.root / "bad.lib").exists())

    async def test_late_invalid_derived_value_prevents_every_write(self):
        include_chain(self.root)
        plan = {**DERIVED_SWEEP, "component_axes": {"GLOBAL@RIN": {"unit": "raw", "values": [10, 0]}}}
        with self.assertRaisesRegex(ToolError, "arithmetic"):
            await self.call("tina_prepare_component_sweep", plan=plan)
        self.assertEqual(len(list(self.root.iterdir())), 4)

    async def test_unsupported_vendor_expression_cannot_shadow_into_a_global_value(self):
        path = self.root / "model.lib"
        path.write_bytes(b".param a=5\n.subckt stage 1 2\n.param a={IF(X>0,1,2)}\n"
                         b".param b={a*2} c={5V / 10mA}\n.ends\n")
        result = await self.call("tina_list_components", filename=path.name)
        self.assertEqual({x["reference"]: x["value"] for x in result["components"]},
                         {"GLOBAL@A": 5, "SUB:STAGE@C": 500})

    async def test_include_paths_cycles_and_budget_are_bounded(self):
        path = self.root / "root.lib"
        (self.root / "cycle.inc").write_bytes(b".include root.lib")
        (self.root / "fragment.inc").write_bytes(b".end")
        (self.root / "huge.inc").write_bytes(b"*" * 65536)
        for index in range(9):
            (self.root / f"part{index}.inc").write_text(f".inc part{index + 1}.inc", encoding="ascii")
        for name in ["../demo.lib", "file.txt", "C:/outside.lib", "cycle.inc", "huge.inc", "part0.inc",
                     "fragment.inc", "missing.lib", "https://invalid.example/bad.lib"]:
            path.write_text(f'.include "{name}"', encoding="ascii")
            with self.subTest(name=name), self.assertRaises(ToolError):
                await self.call("tina_list_components", filename=path.name)

    async def test_subcircuit_defaults_and_instance_overrides_have_distinct_paths(self):
        source = (b".subckt Amp 1 2\n+ PARAMS: gain=2\n.ends Amp\n"
                  b".subckt Main A B\nX1 A B Amp\n+ PARAMS: GAIN=3\n"
                  b"X2 B A Amp PARAMS: GAIN=4\n.ends Main\n")
        (self.root / "amp.lib").write_bytes(source)
        result = await self.call("tina_list_components", filename="amp.lib")
        self.assertEqual({x["reference"]: x["value"] for x in result["components"]},
                         {"SUB:AMP@GAIN": 2, "SUB:MAIN/INST:X1@GAIN": 3, "SUB:MAIN/INST:X2@GAIN": 4})
        await self.call("tina_edit_components", source="amp.lib", filename="new.lib",
                        changes={"SUB:MAIN/INST:X1@GAIN": {"unit": "raw", "value": -10}})
        self.assertEqual((self.root / "new.lib").read_bytes(), source.replace(b"GAIN=3", b"GAIN=-10"))

    async def test_invalid_external_inputs_fail_without_writes(self):
        path = self.root / "demo.lib"
        for raw in [b".include other.lib", b".control\nshell xyz", LIBRARY + LIBRARY,
                    b".param X=10 x=3", b".param X=1\n.param x={2*y}", b".subckt A 1 2\n.param a=10", b".lib section",
                    b".subckt A 1 2\n" * 5, b".param a=3\0", b".model T NPN BF=1" + bytes(65536)]:
            path.write_bytes(raw)
            with self.subTest(data=raw[:24]), self.assertRaises(ToolError):
                await self.call("tina_list_components", filename=path.name)
        path.write_bytes(b".param x={y*2}\n.model D1 D (IS=1p+5)\n* .param Z=1\n")
        result = await self.call("tina_list_components", filename=path.name)
        self.assertEqual(result["components"], [])
        self.assertEqual(set(self.root.iterdir()), {path, self.source})

    async def test_bindings_require_matching_scope_and_parameter_before_writing(self):
        (self.root / "demo.lib").write_bytes(LIBRARY)
        self.source.write_bytes(circuit(vendor_macro()))
        for dest in ("U1/SUB:OTHER@GAIN", "U1/SUB:STAGE@OFF", "U9/SUB:STAGE@GAIN"):
            target = {**TARGET, "bindings": {"SUB:STAGE@GAIN": dest}}
            with self.subTest(dest=dest), self.assertRaisesRegex(ToolError, "Binding"):
                await self.call("tina_prepare_component_sweep", plan={**LIB_SWEEP, "target": target})
        self.assertEqual(len(list(self.root.iterdir())), 2)

    async def test_deep_macro_edit_reframes_every_parent_and_ignores_siblings(self):
        def design(gain, resistance):
            inner = nested_macro("Box", vendor_macro(gain=gain), passive(value=resistance))
            return circuit(nested_macro("Top", inner), vendor_macro(), passive())

        original = design(b"100", 1000)
        self.source.write_bytes(original)
        changes = {"Top/Box/U1/SUB:STAGE@GAIN": {"unit": "raw", "value": -1.25},
                   "Top/Box/R1": {"unit": "ohm", "value": 470}}
        await self.call("tina_edit_components", source=self.source.name, filename="output.tsc", changes=changes)
        self.assertEqual((self.root / "output.tsc").read_bytes(), design(b"-1.25", 470))
        self.assertEqual(self.source.read_bytes(), original)

    def test_duplicate_macro_instances_and_bad_lengths_are_opaque(self):
        macro = vendor_macro()
        broken = macro.replace(b"\x00\x01\x07\x00\x00\x00", b"\x00\x01\x06\x00\x00\x00")
        for records in [(macro, vendor_macro(label="u1")), (broken,),
                        (nested_macro("Box", macro, macro),)]:
            self.assertEqual(list(schematic.inspect(circuit(*records, passive()))), ["R1"])

    async def test_model_edits_resize_multiple_lines_and_preserve_following_fields(self):
        def design(current, resistance, capacitance, gain, offset, load):
            return circuit(card(b".model demo D (Is=" + current + b" Rs=" + resistance,
                                b"+ CJO=" + capacitance + b" TT=0)"),
                           card(b".MODEL Demo NPN BF=" + gain + b" IS=56.7f", tag=0x258, label="T4"),
                           opamp(offset), passive(value=load))

        original = design(b"1p", b"22.4M", b"3.6PF", b"367", 0.005, 1000)
        self.source.write_bytes(original)
        result = await self.call("tina_list_components", filename=self.source.name)
        fields = {item["reference"]: item for item in result["components"]}
        self.assertEqual(fields["D1@RS"]["value"], 0.0224)
        self.assertEqual(fields["T4@IS"]["value"], 56.7e-15)
        self.assertEqual(fields["OP1@SR"]["unit"], "V/s")
        self.assertEqual(fields["T4@BF"]["model"], "Demo")
        changes = {"D1@IS": {"unit": "A", "value": 2.5e-12}, "D1@RS": {"unit": "ohm", "value": 0},
                   "D1@CJO": {"unit": "F", "value": 0}, "T4@BF": {"unit": "1", "value": 90},
                   "OP1@VOS": {"unit": "V", "value": -0.001}, "R1": {"unit": "ohm", "value": 2200}}
        report = await self.call("tina_edit_components", source=self.source.name,
                                 filename="edited.tsc", changes=changes)
        self.assertEqual(report["changes"]["D1@CJO"]["previous"], 3.6e-12)
        self.assertEqual((self.root / "edited.tsc").read_bytes(),
                         design(b"2.5e-12", b"0", b"0", b"90", -0.001, 2200))
        self.assertEqual(self.source.read_bytes(), original)

    async def test_model_sweep_preflights_last_line_length_before_creating_copies(self):
        self.source.write_bytes(circuit(card(b".MODEL Demo D IS=1".ljust(254))))
        plan = {**SWEEP, "component_axes": {"D1@IS": {"unit": "A", "values": [1, 1e-10]}}}
        with self.assertRaisesRegex(ToolError, "254"):
            await self.call("tina_prepare_component_sweep", plan=plan)
        self.assertEqual(list(self.root.iterdir()), [self.source])

    async def test_model_grid_combines_diode_and_opamp_edits(self):
        self.source.write_bytes(circuit(card(b".MODEL Demo D N=1", tag=0x241), opamp(0.005)))
        plan = {**SWEEP, "component_axes": {"D1@N": {"unit": "1", "values": [1, 1.5]},
                                           "OP1@VOS": {"unit": "V", "values": [-0.001, 0]}}}
        result = await self.call("tina_prepare_component_sweep", plan=plan)
        files = [Path(run["schematic"]["path"]).read_bytes() for run in result["runs"]]
        self.assertEqual(files, [circuit(card(b".MODEL Demo D N=" + n, tag=0x241), opamp(offset))
                                 for n in (b"1", b"1.5") for offset in (-0.001, 0)])

    async def test_model_units_and_ranges_are_checked_before_writing(self):
        self.source.write_bytes(circuit(card(b".MODEL Demo D RS=1 IS=2p"), opamp(0)))
        for key, unit, value in [("IS", "V", 1), ("IS", "A", 0), ("RS", "ohm", -1),
                                 ("N", "1", 1), ("AOL", "1", 0), ("SR", "V/s", -10)]:
            reference = ("OP1@" if key in ("SR", "AOL") else "D1@") + key
            with self.subTest(key=key), self.assertRaises(ToolError):
                await self.call("tina_edit_components", source=self.source.name, filename="bad.tsc",
                                changes={reference: {"unit": unit, "value": value}})
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_unsupported_and_ambiguous_model_cards_are_never_partial_edits(self):
        for raw in (b".MODEL Different D IS=1p", b".MODEL Demo NPN IS=1p", b".MODEL Demo D (IS=1p",
                    b".MODEL Demo D IS=1p is=2p", b".MODEL Demo D IS=1p RS={temp}",
                    b".MODEL Demo D IS=1p .include test"):
            with self.subTest(raw=raw):
                self.assertEqual(list(schematic.inspect(circuit(card(raw), passive()))), ["R1"])
        duplicate = card(b".MODEL Demo D RS=2")
        self.assertEqual(schematic.inspect(circuit(duplicate, duplicate)), {})

    def test_binary_transistor_fields_require_known_block_and_trailer(self):
        for tag, descriptor, size, tail, field in [
            (0x258, b"SPICE-BJT", 304, 48, "IS"), (0x259, b"SPICE-BJT", 304, 48, "IS"),
            (0x25A, b"Spice Level-3", 280, 152, "VTO"),
        ]:
            body = struct.pack("<BBHdd", 0, 1, size, 0.25, 0.5) + bytes(size - 16 + tail)
            part = model_record("T1", tag, 3, descriptor, body)
            self.assertEqual(schematic.inspect(circuit(part))["T1@" + field].value, 0.25)
            bad = model_record("T1", tag, 3, descriptor, body[:-1])
            self.assertEqual(schematic.inspect(circuit(bad)), {})

    def test_malformed_model_line_framing_and_nonfinite_values_fail_closed(self):
        part = card(b".MODEL Demo D IS=1p")
        for bad in (part.replace(b"1p\0", b"1px"), card(b".MODEL Demo D IS=1e999"),
                    card(b".MODEL Demo D TT=1e-999"), opamp(float("nan"))):
            with self.assertRaises(ValueError):
                schematic.inspect(circuit(bad))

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
        if hwnd == self.ok and self.field == "T1@BF":
            # Synthetic collector current at 1 mA base drive.
            self.samples = f"Time\tA\n0\t0\n0.002\t{self.opened[-1] / 1000}\n".encode()
        if hwnd == self.ok and self.field == "U1/SUB:STAGE@GAIN":
            self.samples = f"Time\tV\n0\t0\n0.002\t{self.opened[-1]}\n".encode()

    async def test_unbound_library_never_opens_or_simulates(self):
        (self.root / "demo.lib").write_bytes(LIBRARY)
        with self.assertRaisesRegex(ToolError, "Bind external"):
            await self.execute(LIB_SWEEP)
        self.assertEqual(self.opened, [])
        self.assertEqual(self.count, 0)
        self.assertEqual(len(list(self.root.iterdir())), 2)

    async def test_bound_library_compares_results_from_actual_macro_variants(self):
        self.field = "U1/SUB:STAGE@GAIN"
        (self.root / "demo.lib").write_bytes(LIBRARY)
        (self.root / "input.tsc").write_bytes(circuit(vendor_macro()))
        report = await self.execute({**LIB_SWEEP, "target": TARGET})
        self.assertEqual(report["status"], "completed", report.get("failure"))
        self.assertEqual(self.opened, [100, 50, 200])
        self.assertEqual([r["metrics"][0]["delta_max"] for r in report["runs"]], [0, -50, 100])
        for value, run in zip(self.opened, report["runs"], strict=True):
            variant = run["schematic"]
            external = variant["external_model"]
            self.assertEqual(variant["changes"][self.field]["value"], value)
            self.assertEqual(Path(external["path"]).read_bytes(), LIBRARY.replace(b"100", str(int(value)).encode()))
            self.assertEqual(external["source_sha256"], hashlib.sha256(LIBRARY).hexdigest())

    async def test_included_axis_drives_recalculated_bound_gain_and_baseline_deltas(self):
        include_chain(self.root)
        self.field = "U1/SUB:STAGE@GAIN"
        report = await self.execute(DERIVED_SWEEP)
        self.assertEqual(report["status"], "completed", report.get("failure"))
        self.assertEqual(self.opened, [100, 200, 50])
        self.assertEqual([r["metrics"][0]["delta_max"] for r in report["runs"]], [0, 100, -50])
        self.assertEqual(report["plan"]["runs"][1]["target_changes"][self.field]["value"], 200)
        self.assertEqual(len(report["plan"]["includes"]), 2)

    async def test_model_sweep_collects_and_compares_each_opened_variant(self):
        self.field = "T1@BF"
        data = circuit(card(b".MODEL Demo PNP (BF=250)", tag=0x259, label="T1"))
        (self.root / "input.tsc").write_bytes(data)
        gains = [250, 500, 125]
        plan = {**SWEEP, "component_axes": {self.field: {"unit": "1", "values": gains}}}
        report = await self.execute(plan)
        self.assertEqual(report["status"], "completed", report.get("failure"))
        self.assertEqual(self.opened, gains)
        runs = report["runs"]
        self.assertEqual([run["metrics"][0]["delta_max"] for run in runs], [0, 0.25, -0.125])
        self.assertEqual([run["schematic"]["changes"][self.field]["value"] for run in runs], gains)
        self.assertEqual(runs[1]["schematic"]["changes"][self.field]["model"], "Demo")
        self.assertEqual((self.root / "input.tsc").read_bytes(), data)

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
