"""Offline MCP tests for parameter validation, control writes and readback."""

import sys

from mcp.server.mcpserver.exceptions import ToolError

from test_simulation import SimulationFixture

if sys.platform == "win32":
    import win32con as con
    import win32gui as gui


class ParameterFixture(SimulationFixture):
    """Simulate the numeric rows, selectors and input list in TINA's settings dialogs."""

    def setUp(self):
        super().setUp()
        self.numeric = {301: "0", 302: "1"}
        self.switches = {}
        self.checked = set()
        self.combo = 400
        self.source = "VG1"
        self.input_available = False
        self.rejected = None
        self.misread = None
        self.formatted = {}
        original_class = gui.GetClassName.side_effect

        def control_class(hwnd):
            if hwnd in self.numeric:
                return "TEdit"
            if hwnd in self.switches:
                return "TCheckBox" if self.switches[hwnd] in ("Draw excitation", "Enable hysteresis run") else "Button"
            if hwnd == self.combo:
                return "TComboBox"
            return original_class(hwnd)

        gui.GetClassName.side_effect = control_class
        gui.GetParent.return_value = self.setup
        gui.GetDlgCtrlID.side_effect = lambda h: {
            self.combo: 20, self.edit: 0x480, self.button: con.IDOK,
        }[h]
        self.mock(gui, "GetWindowLong", return_value=0)
        self.rect = self.mock(gui, "GetWindowRect", side_effect=lambda h: (80, h * 24, 160, h * 24 + 20))

    def enumerate_children(self, hwnd, collect, arg):
        super().enumerate_children(hwnd, collect, arg)
        if hwnd == self.setup:
            # Windows enumeration order must not determine which endpoint is written.
            for child in [*reversed(self.numeric), *self.switches]:
                collect(child, arg)
            if self.input_available:
                collect(self.combo, arg)

    def message(self, hwnd, msg, size, buffer):
        if hwnd in self.numeric:
            if msg == con.WM_SETTEXT:
                if hwnd == self.rejected:
                    return 0
                self.numeric[hwnd] = "123" if hwnd == self.misread else buffer.value
                return 1
            self.assertEqual(msg, con.WM_GETTEXT)
            buffer.value = self.formatted.get(hwnd, self.numeric[hwnd])
            return len(buffer.value)
        if hwnd in self.switches:
            if msg == con.BM_GETCHECK:
                return int(hwnd in self.checked)
            if msg == con.BM_CLICK:
                self.checked.symmetric_difference_update({hwnd})
                return 0
            self.assertEqual(msg, con.WM_GETTEXT)
            buffer.value = self.switches[hwnd]
            return len(buffer.value)
        if hwnd == self.combo:
            if msg == con.CB_FINDSTRINGEXACT:
                return 1 if buffer.value == "VG2" else -1
            if msg == con.CB_SETCURSEL:
                self.assertEqual(size, 1)
                self.source = "VG2"
                return 1
            self.assertEqual(msg, con.WM_GETTEXT)
            buffer.value = self.source
            return len(buffer.value)
        if hwnd == self.setup:
            self.assertEqual((msg, size, buffer), (con.WM_COMMAND, con.CBN_SELCHANGE << 16 | 20, self.combo))
            return 0
        return super().message(hwnd, msg, size, buffer)


class ConfiguredRuns(ParameterFixture):
    """Verify the parameter writes and failure behavior of one analysis."""

    async def test_dc_source_and_descending_hysteresis_sweep(self):
        self.numeric[303] = "20"
        self.input_available = True
        self.switches = {401: "Enable hysteresis run"}
        self.inputs["parameters"] = dict(start_value=7.5, end_value=-7.5, points=201,
                                         input_name="VG2", hysteresis=True)
        await self.check_plot("dc_sweep", 203, "DC Transfer Characteristic", "Demo - DC result1")
        self.assertEqual(self.numeric, {301: "7.5", 302: "-7.5", 303: "201"})
        self.assertEqual(self.source, "VG2")
        self.assertEqual(self.checked, {401})

    async def test_ac_frequency_range_spacing_and_diagram(self):
        self.numeric[303] = "20"
        self.formatted = {302: "1M"}
        self.switches = {401: "Logarithmic", 402: "Amplitude", 403: "Phase", 404: "Amplitude && Phase",
                         405: "Nyquist", 406: "Group Delay"}
        self.checked = {402, 403}
        self.inputs["parameters"] = dict(start_hz=10, end_hz=1e6, points=501,
                                         spacing="logarithmic", diagram="amplitude_phase")
        await self.check_plot("ac_transfer", 204, "AC Transfer Characteristic", "Demo - AC Ampl2")
        self.assertEqual(self.numeric, {301: "10.0", 302: "1000000.0", 303: "501"})
        self.assertEqual(self.checked, {401, 404})

    async def test_transient_times_and_solver_controls(self):
        self.formatted = {301: "1u", 302: "2,0m"}
        self.switches = {401: "Zero initial values", 402: "Draw excitation", 403: "Gear"}
        self.checked = {402}
        self.inputs["parameters"] = dict(start_seconds=1e-6, end_seconds=0.002, draw_excitation=False,
                                         initial_conditions="zero", integration_method="gear")
        await self.check_plot("transient", 201, "Transient Analysis", "Demo - TR result1")
        self.assertEqual(self.numeric, {301: "1e-06", 302: "0.002"})
        self.assertEqual(self.checked, {401, 403})

    async def test_invalid_parameters_never_dispatch(self):
        for analysis, parameters in [
            ("dc_table", {"end_seconds": 1}),
            ("dc_sweep", {"start_value": 1, "end_value": 1, "points": 2}),
            ("dc_sweep", {"start_value": 1, "end_value": 2, "points": True}),
            ("dc_sweep", {"start_value": 1, "end_value": 2, "points": 1}),
            ("dc_sweep", {"start_value": 1, "end_value": 2, "points": 100001}),
            ("ac_transfer", {"start_hz": 0, "end_hz": 3, "points": 10}),
            ("ac_transfer", {"start_hz": 10, "end_hz": 3, "points": 10}),
            ("ac_transfer", {"end_seconds": 1}),
            ("transient", {"start_seconds": 2, "end_seconds": 1}),
            ("transient", {"end_seconds": "1ms"}),
            ("transient", {"end_seconds": float("inf")}),
            ("transient", {"end_seconds": 1, "wrong_key": True}),
        ]:
            with self.subTest(parameters=parameters), self.assertRaises(ToolError):
                self.inputs.update(analysis=analysis, parameters=parameters)
                await self.call()
        self.post.assert_not_called()

    async def test_missing_input_blocks_submission(self):
        self.inputs.update(analysis="dc_sweep", parameters=dict(start_value=1, end_value=2, points=5,
                                                                input_name="Unknown"))
        self.command, self.settings = 203, "DC Transfer Characteristic"
        self.numeric[303] = "20"
        self.input_available = True
        with self.assertRaisesRegex(ToolError, "missing or ambiguous"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.source, "VG1")

    async def test_overlapping_rows_block_writes(self):
        self.inputs["parameters"] = {"end_seconds": 2}
        self.rect.side_effect = lambda h: (0, 0, 100, 20)
        with self.assertRaisesRegex(ToolError, "layout"):
            await self.call()
        self.assertEqual(self.numeric, {301: "0", 302: "1"})
        self.assertEqual(self.post.call_count, 1)

    async def test_rejected_write_leaves_dialog_open(self):
        self.inputs["parameters"] = {"end_seconds": 2}
        self.rejected = 302
        with self.assertRaisesRegex(ToolError, "rejected end_seconds"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_modified_value_blocks_submission(self):
        self.inputs["parameters"] = {"end_seconds": 2}
        self.misread = 302
        with self.assertRaisesRegex(ToolError, "Readback mismatch"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_disabled_setting_blocks_submission_before_writing(self):
        self.inputs["parameters"] = {"end_seconds": 2, "draw_excitation": False}
        self.switches = {401: "Draw excitation"}
        gui.IsWindowEnabled.side_effect = lambda h: h not in (401, self.editor)
        with self.assertRaisesRegex(ToolError, "disabled"):
            await self.call()
        self.assertEqual(self.numeric, {301: "0", 302: "1"})
        self.assertEqual(self.post.call_count, 1)

    async def test_dialog_change_after_writes_blocks_confirmation(self):
        self.inputs["parameters"] = {"end_seconds": 2}
        original = gui.GetWindowText.side_effect
        gui.GetWindowText.side_effect = lambda h: (
            "Warning" if h == self.setup and self.numeric[302] == "2.0" else original(h)
        )
        with self.assertRaisesRegex(ToolError, "Unrecognized"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)

    async def test_dialog_bypass_does_not_export_with_wrong_settings(self):
        self.inputs["parameters"] = {"end_seconds": 2}
        self.settings = None
        with self.assertRaisesRegex(ToolError, "not applied"):
            await self.call()
        self.assertEqual(self.post.call_count, 1)
