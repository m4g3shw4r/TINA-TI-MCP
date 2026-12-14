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
            params = StdioServerParameters(
                command=sys.executable,
                args=["-B", str(Path(__file__).with_name("server.py")),
                      "--workspace", str(root), "--tina-home", str(root)],
            )
            async with asyncio.timeout(30), stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                tools = {tool.name for tool in (await client.list_tools()).tools}
                self.assertEqual(tools, {"tina_status", "tina_list_files", "tina_copy_example",
                                         "tina_create_netlist", "tina_read_netlist", "tina_read_results"})

                async def call(tool, **arguments):
                    result = await client.call_tool(tool, arguments)
                    self.assertFalse(result.is_error, result.content)
                    self.assertIsInstance(result.structured_content, dict)
                    return result.structured_content

                self.assertFalse((await call("tina_status"))["desktop_enabled"])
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
                    ("tina_create_netlist", {"filename": "new.cir", "text": DECK + "\n"}, "already exists"),
                    ("tina_read_results", {"filename": "../trace.txt"}, "plain filename"),
                    ("tina_copy_example", {"example": "../demo.tsc", "filename": "a.tsc"}, "exact example"),
                    ("tina_read_netlist", {"filename": "missing.cir"}, "missing"),
                    ("tina_list_files", {"limit": 101}, "limit"),
                ]:
                    with self.subTest(tool=tool):
                        error = await client.call_tool(tool, args)
                        self.assertTrue(error.is_error)
                        self.assertIn(reason, error.content[0].text)
                self.assertEqual((root / "new.cir").read_text(), DECK)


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
              patch.object(desktop, "_editor", return_value={"editor_id": "new"}),
              patch.object(desktop.win32gui, "PostMessage") as send):
            with self.assertRaisesRegex(ValueError, "changed"):
                desktop.request(Path("TINA.EXE"), "old", desktop.Analysis.DC_TABLE)
            send.assert_not_called()

    def test_dispatch_reports_only_queued(self):
        editor = {"editor_id": "selected", "title": "Demo - Schematic Editor"}
        with (patch.object(desktop, "editors", return_value={22: editor}),
              patch.object(desktop.win32gui, "GetMenu", return_value=self.menu),
              patch.object(desktop, "_editor", return_value=editor),
              patch.object(desktop.win32gui, "PostMessage") as send):
            result = desktop.request(Path("TINA.EXE"), "selected", desktop.Analysis.DC_TABLE)
            send.assert_called_once_with(22, desktop.win32con.WM_COMMAND, 101, 0)
            self.assertEqual(result["status"], "queued")
            self.assertEqual(result["title"], editor["title"])


if __name__ == "__main__":
    unittest.main()
