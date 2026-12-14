"""Offline MCP, file and Windows menu checks. No desktop session is used."""

import asyncio
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters, stdio_client

import desktop
import files
from dc_table import parse_dc_table
from results import summarize

DECK = "Divider\nV1 1 0 DC 2\nR1 1 2 1k\nR2 2 0 1k\n.END\n"


class OfflineProtocol(unittest.IsolatedAsyncioTestCase):
    """Exercise the public tools over a real, bounded stdio connection."""

    async def test_stdio_workflow(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            library = root / "EXAMPLES" / "Category"
            library.mkdir(parents=True)
            source = library / "Demo.TSC"
            source.write_bytes(b"fixture schematic")
            (root / "trace.txt").write_bytes(b"Time\tVoltage\n0\t3\n1\t-4\n2\t2\n")
            (root / "second.txt").write_bytes(b"Time\tVoltage\n0\t5\n1\t-3\n2\t2\n")
            (root / "point.tsv").write_bytes(b"VP_1\t3.3 V\nI_R1[1,0]\t-25 uA\n")
            params = StdioServerParameters(
                command=sys.executable,
                args=["-B", str(Path(__file__).with_name("server.py")),
                      "--workspace", str(root), "--tina-home", str(root)],
            )
            async with asyncio.timeout(30), stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                tools = {tool.name for tool in (await client.list_tools()).tools}
                self.assertEqual(tools, {"tina_status", "tina_list_files", "tina_copy_example",
                                         "tina_create_netlist", "tina_read_netlist", "tina_read_results",
                                         "tina_read_dc_table", "tina_validate_parameters",
                                         "tina_plan_batch", "tina_compare_results", "tina_edit_components",
                                         "tina_list_components", "tina_prepare_component_sweep"})

                async def call(tool, **arguments):
                    result = await client.call_tool(tool, arguments)
                    self.assertFalse(result.is_error, result.content)
                    self.assertIsInstance(result.structured_content, dict)
                    return result.structured_content

                self.assertFalse((await call("tina_status"))["desktop_enabled"])
                self.assertEqual((await call("tina_status"))["dc_tables"], [])
                plan = await call("tina_plan_batch", plan={
                    "analysis": "transient", "axes": {"end_seconds": [0.1, 0.2]},
                })
                self.assertEqual(plan["runs"][1]["baseline"], "run-01")
                comparison = await call("tina_compare_results", analysis="transient",
                                        filenames=["trace.txt", "second.txt"])
                delta = comparison["runs"][1]["metrics"][0]
                self.assertEqual((delta["delta_min"], delta["delta_max"]), (1, 2))
                sweep = {"start_value": 5, "end_value": -5, "points": 101, "hysteresis": True}
                checked = await call("tina_validate_parameters", analysis="dc_sweep", parameters=sweep)
                self.assertEqual(checked, {"analysis": "dc_sweep", "parameters": sweep})
                transient = await call("tina_validate_parameters", analysis="transient",
                                       parameters={"end_seconds": 1e-6})
                self.assertEqual(transient["parameters"], {"start_seconds": 0, "end_seconds": 1e-6})
                point = await call("tina_read_dc_table", filename="point.tsv", offset=1, limit=1)
                self.assertEqual(point["row_count"], 2)
                self.assertEqual(point["rows"], [{"label": "I_R1[1,0]", "kind": "component_current",
                                                  "display": "-25 uA", "value": -25e-6, "unit": "A"}])
                listing = await call("tina_list_files", source="examples", query="DEMO")
                self.assertEqual(listing["names"], ["Category/Demo.TSC"])
                await call("tina_copy_example", example=listing["names"][0], filename="copy.tsc")
                self.assertEqual((root / "copy.tsc").read_bytes(), source.read_bytes())
                await call("tina_create_netlist", filename="new.cir", text=DECK)
                saved = await call("tina_read_netlist", filename="new.cir")
                self.assertEqual(saved["text"], DECK.replace("\n", "\r\n"))
                results = await call("tina_read_results", filename="trace.txt", offset=2, limit=1)
                self.assertEqual(results["rows"], [[2, 2]])
                self.assertEqual(results["extrema"][1], {
                    "column": "Voltage", "min": -4, "min_at_x": 1, "max": 3, "max_at_x": 0,
                })
                for tool, args, reason in [
                    ("tina_compare_results", {"analysis": "transient",
                                              "filenames": ["trace.txt", "../bad.txt"]}, "plain filename"),
                    ("tina_validate_parameters", {"analysis": "ac_transfer", "parameters": sweep}, "match"),
                    ("tina_create_netlist", {"filename": "new.cir", "text": DECK + "\n"}, "already exists"),
                    ("tina_read_results", {"filename": "../trace.txt"}, "plain filename"),
                    ("tina_read_dc_table", {"filename": "../point.tsv"}, "plain filename"),
                    ("tina_read_dc_table", {"filename": "trace.txt"}, "line 1"),
                    ("tina_copy_example", {"example": "../demo.tsc", "filename": "a.tsc"}, "exact example"),
                    ("tina_read_netlist", {"filename": "missing.cir"}, "missing"),
                    ("tina_list_files", {"limit": 101}, "limit"),
                ]:
                    with self.subTest(tool=tool):
                        error = await client.call_tool(tool, args)
                        self.assertTrue(error.is_error)
                        self.assertIn(reason, error.content[0].text)
                self.assertEqual((root / "new.cir").read_text(), DECK)


class OperatingPoint(unittest.TestCase):
    """Synthetic named readings from the TINA 9 DC table help conventions."""

    def test_kinds_and_signs_across_whole_table(self):
        data = (b"Table of DC Results\r\nName\tValue\tUnit\r\nVP_3\t5\r\n"
                b"V_R2[3, 1] = -1.25 mV\r\nI_R2(3,1);2,5;uA\r\nOut: +1.2e-3 [V]\r\n")
        result = parse_dc_table(data, 1, 2)
        self.assertEqual(result["counts"], {"node_voltage": 1, "component_voltage": 1,
                                           "component_current": 1, "output": 1})
        self.assertEqual(result["rows"][0], {"label": "V_R2[3, 1]", "kind": "component_voltage",
                                             "display": "-1.25 mV", "value": -0.00125, "unit": "V"})
        self.assertEqual(result["rows"][1]["value"], 2.5e-6)
        self.assertEqual(parse_dc_table(data, 3, 1)["rows"][0]["value"], 0.0012)

    def test_encodings_preserve_micro_sign(self):
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "cp1252"):
            with self.subTest(encoding=encoding):
                result = parse_dc_table("I_VG1 = -3 µA".encode(encoding), 0, 1)
                self.assertEqual(result["rows"][0]["display"], "-3 µA")
                self.assertEqual(result["rows"][0]["value"], -3e-6)

    def test_signed_si_prefixes(self):
        for prefix, exponent in [("f", -15), ("p", -12), ("n", -9), ("μ", -6), ("m", -3),
                                 ("", 0), ("k", 3), ("M", 6), ("Meg", 6), ("G", 9), ("T", 12)]:
            for sign in ("+", "-"):
                with self.subTest(prefix=prefix, sign=sign):
                    data = f"VP_1 {sign}1.234e1{prefix}V".encode()
                    result = parse_dc_table(data, 0, 1)
                    self.assertEqual(result["rows"][0]["value"], float(f"{sign}12.34e{exponent}"))

    def test_rejects_invalid_rows_outside_page(self):
        for row in ("I_R1 5V", "V_R1 6 A", "VP_1 NaN", "VP_3 1e999", "I_R2 1e-999",
                    "Out 5", "V_ 1V", "Out 1.2.3V", "Out 1W", "I_R2(1,2] 1A",
                    "VP_1 0 2", "bad\x00 1V", "A" * 4097):
            with self.subTest(row=row[:20]), self.assertRaisesRegex(ValueError, "line 2"):
                parse_dc_table(("VP_1 0V\n" + row).encode(), 0, 1)

    def test_headers_without_readings(self):
        with self.assertRaisesRegex(ValueError, "No DC readings"):
            parse_dc_table(b"Voltages/Currents\nNodal voltages:\n", 0, 1)

    def test_table_titles_do_not_capture_plots(self):
        for title in ["Voltages/Currents", "Demo - Table of DC Results", "DC Results"]:
            self.assertTrue(desktop.matches_title(title, desktop.WindowKind.DC_TABLE))
            self.assertFalse(desktop.matches_title(title, desktop.WindowKind.DIAGRAM))
        self.assertFalse(desktop.matches_title("Demo - DC result1", desktop.WindowKind.DC_TABLE))
        self.assertTrue(desktop.matches_title("Demo - DC result1", desktop.WindowKind.DIAGRAM))


class Boundaries(unittest.TestCase):
    """Check file containment and malformed inputs."""

    def test_invalid_names(self):
        for name in ("../x.cir", r"a\b.cir", "C:x.cir", "CON.cir", "a:ads.cir", "a.exe", ".cir"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                files.workspace_file(Path.cwd(), name, files.NETLISTS)

    def test_refuse_hard_links(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "data.txt"
            path.write_bytes(b"1234")
            with self.assertRaisesRegex(ValueError, "exceeds"):
                files.read_file(path, 3)
            os.link(path, path.with_suffix(".csv"))
            with self.assertRaisesRegex(ValueError, "links"):
                files.read_file(path, 4)

    def test_invalid_decks(self):
        for body in (".Include abc", ".LiB external", ".control", ".end", "λ", "\0"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                files.netlist_bytes("title\n" + body + "\n.end")
        with self.assertRaisesRegex(ValueError, "final"):
            files.netlist_bytes(DECK.rstrip()[:-4])

    def test_delimiters_and_headers(self):
        for data in (b"0 1.5\n2 3e-3", b"Time;V\n0;1,5\n2;0,003",
                     b'\xef\xbb\xbfTime,"V(out)"\n0,1.5\n2,0.003'):
            with self.subTest(data=data):
                result = summarize(data, 0, 2)
                self.assertEqual(result["rows"], [[0, 1.5], [2, 0.003]])

    def test_reject_malformed_exports(self):
        for data in (b"", b"x y", b"0 NaN", b"1 inf", b"0 1\n2", b"x,y\n1,",
                     b"0\t1\n1\t", b"0,2\nx,y", b"x " * 33, b"1" * 4097):
            with self.subTest(data=data), self.assertRaises(ValueError):
                summarize(data, 0, 1)


@unittest.skipUnless(os.name == "nt", "Win32 only")
class AnalysisMenus(unittest.TestCase):
    """Use private in-memory menu handles, never a live editor."""

    def setUp(self):
        import win32gui as gui
        import win32con as con
        self.menu = gui.CreateMenu()
        self.addCleanup(gui.DestroyMenu, self.menu)
        self.analysis = gui.CreatePopupMenu()
        gui.AppendMenu(self.menu, con.MF_POPUP, self.analysis, "&Analysis")
        gui.AppendMenu(self.analysis, con.MF_STRING, 100, "Transient...")
        dc = gui.CreatePopupMenu()
        gui.AppendMenu(self.analysis, con.MF_POPUP, dc, "&DC Analysis")
        gui.AppendMenu(dc, con.MF_STRING, 101, "&Table of DC Results\tCtrl+D")
        gui.AppendMenu(dc, con.MF_STRING | con.MF_GRAYED, 102, "DC Transfer Characteristic...")
        ac = gui.CreatePopupMenu()
        gui.AppendMenu(self.analysis, con.MF_POPUP, ac, "AC Analysis")
        gui.AppendMenu(ac, con.MF_STRING, 103, "AC Transfer Characteristic...")

    def test_resolve_enabled_commands(self):
        for action, expected in [(desktop.Analysis.DC_TABLE, 101),
                                 (desktop.Analysis.TRANSIENT, 100),
                                 (desktop.Analysis.AC_TRANSFER, 103)]:
            self.assertEqual(desktop.command_id(self.menu, action), expected)

    def test_disabled_and_duplicate_commands(self):
        with self.assertRaisesRegex(ValueError, "disabled"):
            desktop.command_id(self.menu, desktop.Analysis.DC_SWEEP)
        desktop.win32gui.AppendMenu(self.analysis, 0, 104, "Transient...")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            desktop.command_id(self.menu, desktop.Analysis.TRANSIENT)

    def test_stale_editor_never_receives_command(self):
        with (patch.object(desktop, "editors", return_value={1: {"editor_id": "old"}}),
              patch.object(desktop.win32gui, "GetMenu", return_value=self.menu),
              patch.object(desktop, "editor_window", return_value={"editor_id": "new"}),
              patch.object(desktop.win32gui, "PostMessage") as send):
            with self.assertRaisesRegex(ValueError, "changed"):
                desktop.request(Path("TINA.EXE"), "old", desktop.Analysis.DC_TABLE)
            send.assert_not_called()

    def test_dispatch_reports_only_queued(self):
        editor = {"editor_id": "selected", "title": "Demo - Schematic Editor"}
        with (patch.object(desktop, "editors", return_value={22: editor}),
              patch.object(desktop.win32gui, "GetMenu", return_value=self.menu),
              patch.object(desktop, "editor_window", return_value=editor),
              patch.object(desktop.win32gui, "PostMessage") as send):
            result = desktop.request(Path("TINA.EXE"), "selected", desktop.Analysis.DC_TABLE)
            send.assert_called_once_with(22, desktop.win32con.WM_COMMAND, 101, 0)
            self.assertEqual(result["status"], "queued")
            self.assertEqual(result["title"], editor["title"])


if __name__ == "__main__":
    unittest.main()
