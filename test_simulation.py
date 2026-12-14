"""End-to-end offline MCP runs with a simulated editor and real temporary exports."""

import asyncio
import sys
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

import desktop
from test_export import DIAGRAM, TABLE, ExportFixture

if sys.platform == "win32":
    import simulation
    import win32con as con
    import win32gui as gui

EDITOR = {"editor_id": "e" * 24, "title": "Demo - Schematic Editor"}


class SimulationFixture(ExportFixture):
    """Model a new settings window, result window, Save dialog and complete file."""

    def setUp(self):
        super().setUp()
        self.editor, self.setup, self.ok, self.cancel = 101, 102, 103, 104
        self.windows = {self.editor: EDITOR["title"]}
        self.titles = {self.dialog: "Save As", self.owner: DIAGRAM["title"]}
        self.inputs = {"editor_id": EDITOR["editor_id"], "analysis": "transient"}
        self.command = 201
        self.settings = "Transient Analysis"
        self.issue = None
        self.mock(desktop, "editor_window", return_value=EDITOR)
        desktop.editors.return_value = {self.editor: EDITOR}
        self.mock(simulation, "time").monotonic.side_effect = range(100)
        self.mock(gui, "EnumThreadWindows", side_effect=self.enumerate_thread)
        gui.GetWindowText.side_effect = lambda h: self.windows.get(h, self.titles.get(h, ""))
        gui.GetWindow.side_effect = lambda h, _: self.editor if h == self.setup else self.owner
        gui.IsWindowEnabled.side_effect = lambda h: h != self.editor or self.setup not in self.windows
        gui.GetClassName.side_effect = lambda h: {
            self.ok: "TBitBtn", self.cancel: "TButton", self.dialog: "#32770",
            self.button: "Button", self.dc_save: "TButton", self.edit: "Edit",
        }.get(h, "TForm")
        gui.EnumChildWindows.side_effect = self.enumerate_children
        analysis, dc, ac = gui.CreatePopupMenu(), gui.CreatePopupMenu(), gui.CreatePopupMenu()
        gui.AppendMenu(self.menu, con.MF_POPUP, analysis, "Analysis")
        gui.AppendMenu(analysis, con.MF_POPUP, dc, "DC Analysis")
        gui.AppendMenu(analysis, con.MF_POPUP, ac, "AC Analysis")
        gui.AppendMenu(analysis, con.MF_STRING, 201, "Transient...")
        gui.AppendMenu(dc, con.MF_STRING, 202, "Table of DC results")
        gui.AppendMenu(dc, con.MF_STRING, 203, "DC Transfer Characteristic...")
        gui.AppendMenu(ac, con.MF_STRING, 204, "AC Transfer Characteristic...")

    def enumerate_thread(self, thread, collect, arg):
        """Present only synthetic windows, never the local desktop."""
        self.assertEqual(thread, 111)
        for hwnd in list(self.windows):
            collect(hwnd, arg)

    def enumerate_children(self, hwnd, collect, arg):
        """Present the controls belonging to the requested synthetic window."""
        controls = {self.setup: [self.ok, self.cancel], self.owner: [self.dc_save],
                    self.dialog: [self.edit, self.button]}
        for child in controls[hwnd]:
            collect(child, arg)

    def message(self, hwnd, msg, size, buffer):
        if hwnd in (self.ok, self.cancel):
            self.assertEqual(msg, con.WM_GETTEXT)
            buffer.value = "&OK" if hwnd == self.ok else "Cancel"
            return len(buffer.value)
        return super().message(hwnd, msg, size, buffer)

    def dispatch(self, hwnd, message, command, unused):
        """Advance the simulated application only in response to the intended command."""
        if hwnd == self.editor:
            self.assertEqual((message, command), (con.WM_COMMAND, self.command))
            if self.issue:
                self.issue()
            elif self.settings:
                self.windows[self.setup] = self.settings
            else:
                self.windows[self.owner] = self.titles[self.owner]
        elif hwnd == self.ok:
            self.assertEqual(message, con.BM_CLICK)
            del self.windows[self.setup]
            self.windows[self.owner] = self.titles[self.owner]
        else:
            super().dispatch(hwnd, message, command, unused)

    async def call(self):
        result = await self.server.call_tool("tina_run_analysis", self.inputs)
        return result.structured_content

    async def check_plot(self, analysis, command, settings, title):
        self.inputs.update(analysis=analysis, offset=1, limit=1)
        self.command, self.settings = command, settings
        self.titles[self.owner] = title
        self.identity.return_value = {**DIAGRAM, "title": title}
        desktop.diagrams.return_value = {self.owner: self.identity.return_value}
        data = await self.call()
        self.assertEqual(data["status"], "extracted")
        self.assertEqual(data["analysis"], analysis)
        self.assertEqual(data["editor_title"], EDITOR["title"])
        self.assertEqual(data["title"], title)
        self.assertTrue(data["settings_confirmed"])
        self.assertEqual(data["rows"], [[0.001, 3.0]])
        self.assertEqual(data["row_count"], 3)
        self.assertEqual(data["extrema"][1]["min"], -1)
        self.assertEqual((self.root / data["filename"]).read_bytes(), self.samples)
        self.assertEqual([call.args[0] for call in self.post.call_args_list],
                         [self.editor, self.ok, self.owner, self.button])
        self.assertEqual(data["applied_parameters"], self.inputs.get("parameters"))


class Simulation(SimulationFixture):
    """Exercise unconfigured runs and result identification."""

    async def test_transient(self):
        await self.check_plot("transient", 201, "Transient Analysis", "Demo - TR result1")

    async def test_dc_sweep(self):
        self.samples = b"Input (V)\tOutput (V)\n0\t1\n0.001\t3\n0.002\t-1\n"
        await self.check_plot("dc_sweep", 203, "DC Transfer Characteristic", "Demo - DC result1")

    async def test_ac_transfer(self):
        self.samples = b"Frequency (Hz)\tGain (dB)\n0.0001\t1\n0.001\t3\n0.01\t-1\n"
        await self.check_plot("ac_transfer", 204, "AC Transfer Characteristic", "Demo - AC Ampl2")

    async def test_operating_point(self):
        self.inputs.update(analysis="dc_table")
        self.command, self.settings = 202, None
        self.titles[self.owner] = TABLE["title"]
        self.select_dc_table([self.dc_save])
        data = await self.call()
        self.assertFalse(data["settings_confirmed"])
        self.assertEqual(data["status"], "extracted")
        self.assertEqual(data["table_id"], TABLE["table_id"])
        self.assertEqual(data["rows"][-1]["value"], -0.0025)
        self.assertEqual(data["counts"]["node_voltage"], 2)
        self.assertEqual([call.args[0] for call in self.post.call_args_list],
                         [self.editor, self.dc_save, self.button])

    async def test_preexisting_result_is_ignored_even_if_renamed(self):
        self.windows[self.owner] = "Demo - TR result0"
        self.settings = None
        with self.assertRaisesRegex(ToolError, "timed out"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_wrong_analysis_result_cannot_complete_run(self):
        self.issue = lambda: self.windows.update({self.owner: "Demo - DC result1"})
        with self.assertRaisesRegex(ToolError, "timed out"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_foreign_process_is_ignored(self):
        simulation.win32process.GetWindowThreadProcessId.side_effect = (
            lambda hwnd: (111, 999 if hwnd == self.owner else 222)
        )
        self.settings = None
        with self.assertRaisesRegex(ToolError, "timed out"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_warning_blocks_export_even_if_plot_appears(self):
        self.issue = lambda: self.windows.update({self.owner: DIAGRAM["title"], self.dialog: "Warning"})
        with self.assertRaisesRegex(ToolError, "Unexpected"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_wrong_circuit_result_is_rejected(self):
        self.issue = lambda: self.windows.update({self.owner: "Other - TR result1"})
        with self.assertRaisesRegex(ToolError, "different circuit"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_unrelated_setup_owner_blocks_confirmation(self):
        gui.GetWindow.side_effect = lambda hwnd, _: 999
        with self.assertRaisesRegex(ToolError, "dialog owner"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_invalid_export_is_never_successful(self):
        self.samples = b"Time\tV\n0\tNaN\n"
        with self.assertRaisesRegex(ToolError, "Non-finite"):
            await self.call()
        self.assertEqual(self.post.call_count, 4)

    async def test_circuit_change_stops_setup(self):
        self.issue = lambda: setattr(desktop.editor_window, "return_value", None)
        with self.assertRaisesRegex(ToolError, "Editor changed"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_wrong_settings_dialog_is_never_confirmed(self):
        self.settings = "AC Transfer Characteristic"
        with self.assertRaisesRegex(ToolError, "Unexpected"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_ambiguous_results_are_never_exported(self):
        self.issue = lambda: self.windows.update({self.owner: DIAGRAM["title"], 77: "Demo - TR result2"})
        with self.assertRaisesRegex(ToolError, "Multiple"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_wait_cancellation_releases_desktop_for_next_call(self):
        pending = asyncio.Event()
        release = asyncio.Event()

        async def wait(_):
            pending.set()
            await release.wait()

        with patch.object(simulation.asyncio, "sleep", wait):
            task = asyncio.create_task(self.call())
            try:
                await asyncio.wait_for(pending.wait(), timeout=3)
                with self.assertRaisesRegex(ToolError, "busy"):
                    await self.server.call_tool("tina_extract_results", {"diagram_id": DIAGRAM["diagram_id"]})
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(self.post.call_count, 1)
        self.windows.pop(self.setup)
        self.assertEqual((await self.call())["status"], "extracted")
