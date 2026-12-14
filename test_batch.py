"""Offline sweep planning, exported file comparison and full synthetic desktop batches."""

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from server import build_server
from test_export import TABLE
from test_parameters import ParameterFixture
from test_simulation import EDITOR

if sys.platform == "win32":
    import desktop
    import win32con as con
    import win32gui as gui

SWEEP = {"analysis": "transient", "axes": {"end_seconds": [0.002, 0.004, 0.008]}}


class OfflineBatch(unittest.IsolatedAsyncioTestCase):
    """Exercise the public tools without a Windows adapter."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.server = build_server(self.root, None, False)

    async def plan(self, plan):
        return (await self.server.call_tool("tina_plan_batch", {"plan": plan})).structured_content

    async def compare(self, analysis, texts, **page):
        filenames = []
        for index, text in enumerate(texts):
            path = self.root / f"file-{index}.txt"
            path.write_bytes(text.encode())
            filenames.append(path.name)
        args = {"analysis": analysis, "filenames": filenames, **page}
        return (await self.server.call_tool("tina_compare_results", args)).structured_content["runs"]

    async def test_cartesian_order_and_typed_values(self):
        plan = {"analysis": "ac_transfer", "base": {"start_hz": 10, "end_hz": 1000},
                "axes": {"spacing": ["linear", "logarithmic"], "points": [11, 21]}}
        result = await self.plan(plan)
        self.assertEqual(result["run_count"], 4)
        self.assertEqual([(r["parameters"]["points"], r["parameters"]["spacing"]) for r in result["runs"]],
                         [(11, "linear"), (11, "logarithmic"), (21, "linear"), (21, "logarithmic")])

    async def test_first_per_analysis_is_the_baseline(self):
        plan = {"runs": [{"name": "DC", "analysis": "dc_table"},
                         {"name": "AC", "analysis": "ac_transfer"},
                         {"name": "repeat", "analysis": "dc_table"}]}
        self.assertEqual([run["baseline"] for run in (await self.plan(plan))["runs"]], ["DC", "AC", "DC"])

    async def test_invalid_or_oversized_plan_is_rejected(self):
        for plan in [
            {"runs": [{"name": "A", "analysis": "dc_table"}, {"name": "a", "analysis": "dc_table"}]},
            {**SWEEP, "base": {"end_seconds": 10}},
            {**SWEEP, "axes": {"end_seconds": [1, 2], "bad": [1]}},
            {**SWEEP, "axes": {"end_seconds": list(range(1, 10)), "draw_excitation": [True, False]}},
            {**SWEEP, "analysis": "dc_table"},
            {**SWEEP, "axes": {"end_seconds": [1, "2"]}},
        ]:
            with self.subTest(plan=plan), self.assertRaises(ToolError):
                await self.plan(plan)

    async def test_plot_comparison_matches_names_and_flags_changed_domain(self):
        first, second = await self.compare("ac_transfer", [
            "Hz\tGain (dB)\tPhase\n1\t-1\t90\n2\t3\t50",
            "Hz\tPhase\tGain (dB)\n1\t92\t-3\n4\t46\t7",
        ], offset=1, limit=1)
        self.assertEqual(first["metric_count"], 2)
        self.assertTrue(second["range_changed"])
        self.assertEqual(second["metrics"][0]["column"], "Phase")
        self.assertEqual(second["metrics"][0]["delta_min"], -4)
        self.assertEqual(second["metrics"][0]["delta_max"], 2)

    async def test_dc_deltas_are_signed_and_in_base_units(self):
        _, second = await self.compare("dc_table", [
            "VP_1 1000 mV\nI_VG1 -2 mA", "I_VG1 -3000 uA\nVP_1 1.5 V",
        ])
        self.assertEqual([item["delta_value"] for item in second["metrics"]], [0.5, -0.001])

    async def test_generated_positions_are_distinct_from_header_names(self):
        runs = await self.compare("dc_sweep", ["0 1", "0 3", "x trace_1\n0 3"])
        self.assertEqual(runs[1]["labels"], "position")
        self.assertEqual(runs[1]["metrics"][0]["delta_max"], 2)
        self.assertEqual(runs[2]["comparison"], "incompatible")

    async def test_changed_dc_unit_is_rejected_even_off_page(self):
        _, second = await self.compare("dc_table", ["VP_1 3V\nOut 1V", "VP_1 4V\nOut 2A"], limit=1)
        self.assertEqual(second["comparison"], "incompatible")
        self.assertNotIn("metrics", second)

    async def test_incompatible_labels_never_produce_deltas(self):
        runs = await self.compare("transient", [
            "s V\n0 1", "ms V\n0 2", "s A\n0 2", "s V V\n0 2 3", "s V\n0 3",
        ])
        self.assertEqual([case["comparison"] for case in runs],
                         ["baseline", "incompatible", "incompatible", "incompatible", "compared"])
        for case in runs[1:4]:
            self.assertNotIn("metrics", case)
        self.assertEqual(runs[-1]["metrics"][0]["delta_max"], 2)


class BatchFixture(ParameterFixture):
    """Reuse the simulated editor, settings controls, menu, and real temporary exports."""

    def setUp(self):
        super().setUp()
        self.count = 0
        self.stale = False
        self.fail_at = None
        self.close_button = 601
        self.dismissed = False

    def dispatch(self, hwnd, message, command, unused):
        if hwnd == self.close_button:
            self.assertEqual(message, con.BM_CLICK)
            self.dismissed = True
            self.windows.pop(self.owner)
            desktop.dc_tables.return_value = {}
            self.settings, self.command = "Transient Analysis", 201
            return
        if hwnd == self.editor:
            self.count += 1
            if self.count == self.fail_at:
                self.windows[self.dialog] = "Warning"
                return
        if hwnd == self.ok:
            page = 1 if self.stale else self.count
            circuit = self.windows[self.editor].removesuffix(" - Schematic Editor")
            title = f"{circuit} - TR result{page}"
            self.titles[self.owner] = title
            data = {"diagram_id": f"{page:024x}", "title": title}
            desktop.diagrams.return_value = {self.owner: data}
            self.identity.return_value = data
            self.samples = f"Time\tV\n0\t0\n{self.numeric[302]}\t{page}\n".encode()
        super().dispatch(hwnd, message, command, unused)

    async def execute(self, plan=SWEEP):
        args = {"editor_id": EDITOR["editor_id"], "plan": plan}
        return (await self.server.call_tool("tina_run_batch", args)).structured_content


class DesktopBatch(BatchFixture):
    """Exercise batch success, interruption and result association."""

    async def test_sweep_reuses_only_verified_diagram_and_collects_every_export(self):
        report = await self.execute()
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["collected"], 3)
        runs = report["runs"]
        self.assertEqual(len({item["filename"] for item in runs}), 3)
        self.assertEqual([r["metrics"][0]["delta_max"] for r in runs], [0, 1, 2])
        self.assertEqual([r["metrics"][0]["max_at_x"] for r in runs], SWEEP["axes"]["end_seconds"])
        for item in runs:
            digest = hashlib.sha256((self.root / item["filename"]).read_bytes()).hexdigest()
            self.assertEqual(digest, item["sha256"])
        saved = json.loads((self.root / report["report_filename"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["runs"], runs)

    async def test_invalid_last_case_stops_before_dispatch(self):
        with self.assertRaisesRegex(ToolError, "run 3"):
            await self.execute({**SWEEP, "axes": {"end_seconds": [1, 2, -1]}})
        self.post.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_stale_page_stops_without_second_export(self):
        self.stale = True
        report = await self.execute()
        self.assertEqual(report["status"], "stopped")
        self.assertIn("timed out", report["failure"]["reason"])
        self.assertEqual(report["collected"], 1)
        self.assertEqual(self.count, 2)

    async def test_failure_preserves_partial_results_and_skips_remaining_runs(self):
        self.fail_at = 2
        report = await self.execute()
        self.assertEqual(report["failure"]["run"], "run-02")
        self.assertEqual(report["skipped"], ["run-03"])
        self.assertEqual(self.count, 2)
        self.assertTrue((self.root / report["runs"][0]["filename"]).is_file())

    async def test_report_write_failure_keeps_results(self):
        with patch("files.create_file", side_effect=PermissionError):
            report = await self.execute()
        self.assertIn("report_error", report)
        self.assertEqual(report["collected"], 3)

    async def test_cancelled_batch_does_not_dispatch_next_run(self):
        with patch("simulation._wait", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.execute()
        self.assertEqual(self.count, 1)

    async def test_mixed_batch_closes_only_its_exported_dc_table(self):
        self.settings, self.command = None, 202
        self.titles[self.owner] = TABLE["title"]
        self.select_dc_table([self.dc_save, self.close_button])
        original = gui.GetClassName.side_effect
        gui.GetClassName.side_effect = lambda h: "TButton" if h == self.close_button else original(h)
        gui.EnumChildWindows.side_effect = self.enumerate_children
        report = await self.execute({"runs": [{"name": "bias", "analysis": "dc_table"},
                                              {"name": "pulse", "analysis": "transient"}]})
        self.assertEqual(report["collected"], 2)
        self.assertTrue(self.dismissed)
        self.assertEqual([entry["baseline"] for entry in report["runs"]], ["bias", "pulse"])

    def enumerate_children(self, hwnd, collect, arg):
        if hwnd == self.owner and not self.dismissed:
            collect(self.close_button, arg)
        super().enumerate_children(hwnd, collect, arg)

    def message(self, hwnd, msg, size, buffer):
        if hwnd == self.close_button:
            self.assertEqual(msg, con.WM_GETTEXT)
            buffer.value = "Close"
            return len(buffer.value)
        return super().message(hwnd, msg, size, buffer)
