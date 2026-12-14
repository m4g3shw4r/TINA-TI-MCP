"""Offline integration checks using synthetic TINA windows and real temporary files."""

import asyncio
from contextlib import ExitStack
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import desktop
from server import build_server

if sys.platform == "win32":
    import diagram_export as export
    import win32con as con
    import win32gui as gui

DIAGRAM = {"diagram_id": "a" * 24, "title": "Demo - TR result1"}
TABLE = {"table_id": "b" * 24, "title": "Voltages/Currents"}
SAMPLES = b"Time (s)\tOutput (V)\r\n0\t1\r\n1e-3\t3\r\n2e-3\t-1\r\n"
POINT = b"VP_1 5 V\r\nVP_2 2.5 V\r\nV_R1[1,2] 2.5V\r\nI_VG1[1,0] -2.5mA\r\n"


@unittest.skipUnless(sys.platform == "win32", "Win32 only")
class ExportFixture(unittest.IsolatedAsyncioTestCase):
    """Model one File > Export > Text menu and its owned Save dialog."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.exe = self.root / "TINA.EXE"
        self.menu = gui.CreateMenu()
        self.addCleanup(gui.DestroyMenu, self.menu)
        file_menu, formats = gui.CreatePopupMenu(), gui.CreatePopupMenu()
        gui.AppendMenu(self.menu, con.MF_POPUP, file_menu, "&File")
        gui.AppendMenu(file_menu, con.MF_POPUP, formats, "&Export")
        gui.AppendMenu(formats, con.MF_STRING, 81, "Windows Bitmap")
        gui.AppendMenu(formats, con.MF_STRING, 82, "As &Text...")
        self.owner, self.dialog, self.edit, self.button = 10, 20, 30, 40
        self.visible = False
        self.destination = ""
        self.mock(desktop, "version", return_value="9.3.200.277")
        self.mock(desktop, "editors", return_value={})
        self.mock(desktop, "diagrams", return_value={self.owner: DIAGRAM})
        self.mock(desktop, "dc_tables", return_value={})
        self.dc_identity = self.mock(desktop, "dc_window", return_value=TABLE)
        self.dc_save = 50
        self.samples = SAMPLES
        self.identity = self.mock(desktop, "diagram_window", return_value=DIAGRAM)
        self.mock(gui, "GetMenu", return_value=self.menu)
        self.mock(gui, "GetClassName", side_effect={
            self.dialog: "#32770", self.edit: "Edit", self.button: "Button", self.dc_save: "TButton",
        }.__getitem__)
        self.mock(gui, "GetWindowText", return_value="Save As")
        self.mock(gui, "GetParent", return_value=self.dialog)
        self.mock(gui, "GetWindow", return_value=self.owner)
        self.mock(gui, "GetDlgCtrlID", side_effect={
            self.edit: export.FILENAME_EDIT, self.button: con.IDOK,
        }.__getitem__)
        self.mock(gui, "IsWindowEnabled", return_value=True)
        self.mock(gui, "IsWindowVisible", return_value=True)
        self.mock(gui, "EnumWindows", side_effect=lambda cb, arg: cb(self.dialog, arg) if self.visible else None)
        self.mock(gui, "EnumChildWindows",
                  side_effect=lambda h, cb, arg: [cb(child, arg) for child in (self.edit, self.button)])
        self.mock(export.win32process, "GetWindowThreadProcessId", return_value=(111, 222))
        self.post = self.mock(gui, "PostMessage", side_effect=self.dispatch)
        self.mock(export, "send_control", side_effect=self.message)
        self.mock(export, "POLL_SECONDS", new=0)
        self.server = build_server(self.root, self.root, True)

    def mock(self, obj, name, **kwargs):
        """Restore every boundary patch even if an assertion fails."""
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def message(self, hwnd, msg, size, buffer):
        """Emulate a Unicode filename edit and Save button."""
        if msg == con.WM_SETTEXT:
            self.assertEqual(hwnd, self.edit)
            self.destination = buffer.value
            return 1
        self.assertEqual(msg, con.WM_GETTEXT)
        buffer.value = {self.button: "&Save", self.dc_save: "&Save As..."}.get(hwnd, self.destination)
        return len(buffer.value)

    def dispatch(self, hwnd, message, command, unused):
        """Write a fixture only after the correct menu and Save commands."""
        if hwnd == self.owner:
            self.assertEqual((message, command), (con.WM_COMMAND, 82))
            self.visible = True
        elif hwnd == self.dc_save:
            self.assertEqual((message, command), (con.BM_CLICK, 0))
            self.visible = True
        else:
            self.assertEqual((hwnd, message), (self.button, con.BM_CLICK))
            path = Path(self.destination)
            self.assertEqual(path.parent, self.root)
            with path.open("xb") as stream:
                stream.write(self.samples)
            self.visible = False

    async def extract(self):
        return await export.extract(self.exe, self.root, DIAGRAM["diagram_id"], 0, 1)

    def select_dc_table(self, buttons):
        """Expose a synthetic TINA DC result dialog with the supplied children."""
        desktop.dc_tables.return_value = {self.owner: TABLE}
        self.samples = POINT
        gui.EnumChildWindows.side_effect = lambda h, cb, arg: [
            cb(child, arg) for child in (buttons if h == self.owner else (self.edit, self.button))
        ]


class DiagramExport(ExportFixture):
    """Check the independently callable export tools."""

    async def test_dc_extraction_matches_reopening_saved_file(self):
        self.select_dc_table([self.dc_save])
        status = await self.server.call_tool("tina_status", {})
        self.assertEqual(status.structured_content["dc_tables"], [TABLE])
        result = await self.server.call_tool("tina_extract_dc_table", {"table_id": TABLE["table_id"]})
        data = result.structured_content
        self.assertEqual(data["table_id"], TABLE["table_id"])
        self.assertEqual(data["row_count"], 4)
        self.assertEqual(data["rows"][-1]["value"], -0.0025)
        self.assertEqual(data["counts"]["node_voltage"], 2)
        self.assertEqual((self.root / data["filename"]).read_bytes(), POINT)
        reopened = await self.server.call_tool("tina_read_dc_table", {"filename": data["filename"]})
        self.assertEqual(reopened.structured_content["rows"], data["rows"])
        self.assertEqual(self.post.call_count, 2)
        gui.GetMenu.assert_not_called()

    async def test_dc_missing_or_ambiguous_save_blocks_dispatch(self):
        for buttons in ([], [self.dc_save, self.button]):
            with self.subTest(buttons=buttons), self.assertRaisesRegex(ValueError, "one enabled"):
                self.select_dc_table(buttons)
                await export.extract(self.exe, self.root, TABLE["table_id"], 0, 1,
                                     kind=desktop.WindowKind.DC_TABLE)
        self.post.assert_not_called()

    async def test_changed_dc_table_blocks_dispatch(self):
        self.select_dc_table([self.dc_save])
        self.dc_identity.return_value = None
        with self.assertRaisesRegex(ValueError, "changed"):
            await export.extract(self.exe, self.root, TABLE["table_id"], 0, 1,
                                 kind=desktop.WindowKind.DC_TABLE)
        self.post.assert_not_called()

    async def test_mcp_extracts_current_page_and_retains_complete_export(self):
        status = await self.server.call_tool("tina_status", {})
        self.assertEqual(status.structured_content["diagrams"], [DIAGRAM])
        result = await self.server.call_tool("tina_extract_results", {
            "diagram_id": DIAGRAM["diagram_id"], "offset": 1, "limit": 1,
        })
        data = result.structured_content
        self.assertEqual(data["rows"], [[0.001, 3.0]])
        self.assertEqual(data["row_count"], 3)
        self.assertEqual(data["extrema"][1]["min_at_x"], 0.002)
        self.assertEqual(data["diagram_id"], DIAGRAM["diagram_id"])
        self.assertEqual((self.root / data["filename"]).read_bytes(), SAMPLES)
        self.assertEqual(self.post.call_count, 2)

    async def test_writer_busy_or_changing_resets_stability(self):
        reads = self.mock(export, "_closed_file", side_effect=[b"0 0", None, b"0 9", SAMPLES, SAMPLES])
        self.assertEqual((await self.extract())["row_count"], 3)
        self.assertEqual(reads.call_count, 5)

    async def test_page_change_prevents_save(self):
        self.identity.side_effect = [DIAGRAM, None]
        with self.assertRaisesRegex(ValueError, "changed"):
            await self.extract()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.destination, "")

    async def test_unknown_dialog_is_never_confirmed(self):
        gui.GetWindowText.return_value = "Confirm Save As"
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            await self.extract()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.destination, "")

    async def test_wrong_owner_times_out_without_saving(self):
        gui.GetWindow.return_value = 99
        clock = self.mock(export, "time")
        clock.monotonic.side_effect = [0, 1, export.TIMEOUT_SECONDS + 1]
        with self.assertRaisesRegex(ValueError, "timed out"):
            await self.extract()
        self.assertEqual(self.post.call_count, 1)

    async def test_collision_prevents_dispatch(self):
        self.mock(export.secrets, "token_hex", return_value="existing")
        target = self.root / "tina-existing.txt"
        target.write_bytes(b"old")
        with self.assertRaisesRegex(ValueError, "filename"):
            await self.extract()
        self.post.assert_not_called()
        self.assertEqual(target.read_bytes(), b"old")

    async def test_cancel_releases_lock_without_another_click(self):
        args = {"diagram_id": DIAGRAM["diagram_id"]}
        with patch.object(export, "_export", new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.server.call_tool("tina_extract_results", args)
        self.post.assert_not_called()
        result = await self.server.call_tool("tina_extract_results", args)
        self.assertEqual(result.structured_content["row_count"], 3)

    async def test_unverified_format_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "format"):
            export._controls(self.dialog, False)

    async def test_conflicting_format_blocks_save_even_after_text_command(self):
        combo = 50
        gui.EnumChildWindows.side_effect = lambda h, cb, arg: [cb(c, arg) for c in (self.edit, self.button, combo)]
        gui.GetClassName.side_effect = {
            self.dialog: "#32770", self.edit: "Edit", self.button: "Button", combo: "ComboBox",
        }.__getitem__
        gui.GetDlgCtrlID.side_effect = {
            self.edit: export.FILENAME_EDIT, self.button: con.IDOK, combo: export.FILE_TYPE_COMBO,
        }.__getitem__
        self.mock(export, "control_text", side_effect={self.button: "Save", combo: "Bitmap (*.bmp)"}.__getitem__)
        with self.assertRaisesRegex(ValueError, "format"):
            await self.extract()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.destination, "")

    async def test_malformed_results_do_not_return_samples(self):
        self.mock(export, "_closed_file", return_value=b"Time\tVout\n0\t2\n1\tNaN\n")
        with self.assertRaisesRegex(ValueError, r"tina-[0-9a-f]+\.txt.*Non-finite"):
            await self.extract()

    async def test_hard_link_is_rejected(self):
        path = self.root / "trace.txt"
        path.write_bytes(SAMPLES)
        os.link(path, self.root / "other.txt")
        with self.assertRaisesRegex(ValueError, "linked"):
            export._closed_file(path)

    async def test_exclusive_read_waits_for_real_writer(self):
        path = self.root / "trace.txt"
        with path.open("wb") as stream:
            stream.write(SAMPLES)
            stream.flush()
            self.assertIsNone(export._closed_file(path))
        self.assertEqual(export._closed_file(path), SAMPLES)
