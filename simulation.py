"""Run one TINA-TI analysis against an existing editor and export its new result."""

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import secrets
import time

import pywintypes
import win32con as con
import win32gui as gui
import win32process

import batch
import desktop
import diagram_export
import files
import schematic
import settings_dialog
from desktop import Analysis, WindowKind
from parameters import Parameters, validate

# QSMANUAL.PDF pp. 51–55 show DC result1, AC Ampl2 and TR result1.
_PLOTS = {
    Analysis.DC_SWEEP: r"dc\b",
    Analysis.AC_TRANSFER: r"ac\b",
    Analysis.TRANSIENT: r"(?:tr|transient)\b",
}


@dataclass
class _BatchPlots:
    """Track only diagrams successfully exported by this batch and their previous page titles."""

    ids: set[str] = field(default_factory=set)
    titles: set[str] = field(default_factory=set)

    def reusable(self, exe: Path, before: dict[int, str]) -> set[int]:
        """Identify previously collected diagrams that still show a known page."""
        if not self.ids:
            return set()
        return {h for h, record in desktop.diagrams(exe).items()
                if record["diagram_id"] in self.ids and before.get(h) == record["title"]}


def _visible(thread: tuple[int, int]) -> dict[int, str]:
    """Snapshot all visible top-level windows, including disabled results."""
    windows = {}

    def collect(hwnd: int, _: object) -> bool:
        if gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd) == thread:
            windows[hwnd] = gui.GetWindowText(hwnd)
        return True

    gui.EnumThreadWindows(thread[0], collect, None)
    return windows


def _verify_editor(hwnd: int, exe: Path, editor_id: str) -> None:
    """Stop on a changed editor, allowing it to be disabled by a modal dialog."""
    editor = desktop.editor_window(hwnd, exe, allow_disabled=True)
    if not editor or editor["editor_id"] != editor_id:
        raise ValueError("Editor changed during analysis. Check the circuit and tina_status.")


def _ok_button(editor: int, dialog: int, expected: str) -> int:
    """Verify the expected editor-owned modal and return its unique OK button."""
    if gui.GetWindow(dialog, con.GW_OWNER) != editor or gui.IsWindowEnabled(editor):
        raise ValueError("Cannot verify the settings dialog owner. Inspect TINA manually.")
    buttons = {"ok": [], "cancel": []}

    def collect(hwnd: int, _: object) -> bool:
        if (gui.IsWindowVisible(hwnd) and gui.IsWindowEnabled(hwnd)
                and gui.GetClassName(hwnd).casefold() in {"button", "tbutton", "tbitbtn"}):
            label = diagram_export.control_text(hwnd).replace("&", "").strip().casefold()
            if label in buttons:
                buttons[label].append(hwnd)
        return True

    gui.EnumChildWindows(dialog, collect, None)
    if (any(len(items) != 1 for items in buttons.values())
            or gui.GetWindowText(dialog).strip().casefold() != expected
            or not gui.IsWindowEnabled(dialog) or gui.GetWindow(dialog, con.GW_OWNER) != editor):
        raise ValueError("Unrecognized analysis controls. Check settings manually in TINA.")
    return buttons["ok"][0]


def _candidate(windows: dict[int, str], analysis: Analysis, kind: WindowKind,
               editor_title: str) -> int | None:
    """Require exactly one compatible result. Never select by window ordering."""
    matches = []
    for hwnd, title in windows.items():
        if not desktop.matches_title(title, kind):
            continue
        circuit, _, page = title.rpartition(" - ")
        if kind == WindowKind.DIAGRAM and not re.match(_PLOTS[analysis], page.strip(), re.I):
            continue
        editor_name = editor_title.rpartition(" - ")[0].casefold().removesuffix(".tsc")
        if circuit and circuit.casefold().removesuffix(".tsc") != editor_name:
            raise ValueError("Result title belongs to a different circuit. Check tina_status.")
        matches.append(hwnd)
    if len(matches) > 1:
        raise ValueError("Multiple new results. Select the intended result manually via tina_status.")
    return matches[0] if matches else None


def _settings(windows: dict[int, str], expected: str | None, kind: WindowKind) -> int | None:
    """Reject ambiguous setup and unexpected native or Delphi message boxes."""
    selected = None
    for hwnd, title in windows.items():
        caption = title.strip().casefold()
        if caption == expected:
            if selected is not None:
                raise ValueError("Multiple settings dialogs. Inspect TINA before retrying.")
            selected = hwnd
        elif (caption in desktop.SETTINGS_TITLES.values()
              or desktop.matches_title(title, WindowKind.EDITOR)
              or (gui.GetClassName(hwnd).casefold() in {"#32770", "tmessageform"}
                  and not desktop.matches_title(title, kind))):
            raise ValueError("Unexpected TINA dialog or editor. Inspect it before retrying.")
    return selected


async def _wait(exe: Path, editor: int, request: dict[str, str], analysis: Analysis,
                thread: tuple[int, int], before: dict[int, str], deadline: float,
                parameters: Parameters | None, reusable: set[int], plots: _BatchPlots | None
                ) -> tuple[WindowKind, str, bool]:
    """Wait for two matching observations of a fresh enabled result within the deadline."""
    kind = WindowKind.DC_TABLE if analysis == Analysis.DC_TABLE else WindowKind.DIAGRAM
    identify = desktop.dc_window if kind == WindowKind.DC_TABLE else desktop.diagram_window
    expected = desktop.SETTINGS_TITLES.get(analysis)
    confirmed = None
    previous = None
    while True:
        await asyncio.sleep(diagram_export.POLL_SECONDS)
        if time.monotonic() >= deadline:
            raise ValueError("Analysis timed out. Check TINA for a dialog or reused result before retrying.")
        _verify_editor(editor, exe, request["editor_id"])
        visible = _visible(thread)
        fresh = {h: t for h, t in visible.items() if h not in before}
        if plots and confirmed and kind == WindowKind.DIAGRAM:
            # TINA may add a numbered page to a diagram created earlier in this batch.
            for hwnd in reusable:
                title = visible.get(hwnd, "")
                if (title not in plots.titles and title not in before.values()
                        and desktop.matches_title(title, kind) and re.search(r"\d+$", title)):
                    fresh[hwnd] = title
        settings = _settings(fresh, expected, kind)
        candidate = _candidate(fresh, analysis, kind, request["title"])
        if settings is not None and expected is not None:
            if candidate or (confirmed is not None and confirmed != settings):
                raise ValueError("Result or extra dialog appeared during setup. Check the active circuit.")
            if confirmed is None and gui.IsWindowEnabled(settings):
                button = _ok_button(editor, settings, expected)
                if parameters is not None:
                    settings_dialog.apply(settings, parameters)
                    _verify_editor(editor, exe, request["editor_id"])
                    if time.monotonic() >= deadline or _ok_button(editor, settings, expected) != button:
                        raise ValueError("Settings expired or changed. Check TINA before retrying.")
                gui.PostMessage(button, con.BM_CLICK, 0, 0)
                confirmed = settings
            previous = None
            continue
        if candidate and parameters is not None and confirmed is None:
            raise ValueError("No settings dialog appeared. Requested parameters were not applied.")
        result = identify(candidate, exe) if candidate else None
        if result and result["title"] != fresh[candidate]:
            raise ValueError("Result title changed during discovery. Check tina_status.")
        if result and result == previous and (kind == WindowKind.DC_TABLE or gui.IsWindowEnabled(editor)):
            return kind, result[kind.value], confirmed is not None
        previous = result


async def run(exe: Path, root: Path, editor_id: str, analysis: Analysis, timeout_seconds: int,
              offset: int, limit: int, *, parameters: Parameters | None = None,
              plots: _BatchPlots | None = None) -> dict[str, object]:
    """Validate options before dispatch, then return one parsed page or fail without retrying."""
    applied = validate(analysis, parameters) if parameters is not None else None
    try:
        editor = desktop.selected_editor(exe, editor_id)
        thread = win32process.GetWindowThreadProcessId(editor)
        before = _visible(thread)
        if editor not in before or any(desktop.matches_title(t, WindowKind.EDITOR)
                                       for h, t in before.items() if h != editor):
            raise ValueError("Cannot isolate the editor. Use one editor per TINA UI thread.")
        reusable = plots.reusable(exe, before) if plots else set()
        request = desktop.request(exe, editor_id, analysis)
        kind, result_id, confirmed = await _wait(
            exe, editor, request, analysis, thread, before, time.monotonic() + timeout_seconds,
            parameters, reusable, plots,
        )
        _verify_editor(editor, exe, editor_id)
        result = await diagram_export.extract(exe, root, result_id, offset, limit, kind=kind)
        if plots and kind == WindowKind.DIAGRAM:
            plots.ids.add(result_id)
            plots.titles.add(result["title"])
    except pywintypes.error as exc:
        raise ValueError("Windows could not verify the analysis windows. Inspect TINA before retrying.") from exc
    return {**result, "editor_id": editor_id, "editor_title": request["title"],
            "analysis": analysis.value, "status": "extracted", "settings_confirmed": confirmed,
            "applied_parameters": applied}


async def _release_table(exe: Path, editor_id: str, table_id: str) -> None:
    """Dismiss only this run's newly exported table before the next dispatch."""
    matches = [h for h, record in desktop.dc_tables(exe).items() if record["table_id"] == table_id]
    if len(matches) != 1:
        raise ValueError("Exported DC table changed. Check TINA before continuing.")
    owner = matches[0]
    close = diagram_export.dc_button(owner, close=True)
    current = desktop.dc_window(owner, exe)
    if not current or current["table_id"] != table_id:
        raise ValueError("DC table identity changed. Check TINA before continuing.")
    gui.PostMessage(close, con.BM_CLICK, 0, 0)
    deadline = time.monotonic() + diagram_export.TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(diagram_export.POLL_SECONDS)
        if owner not in desktop.dc_tables(exe) and any(
                item["editor_id"] == editor_id for item in desktop.editors(exe).values()):
            return
    raise ValueError("Editor did not return after DC export. Check TINA for a dialog.")


async def _open_variant(exe: Path, editor_id: str, path: Path, digest: str) -> str:
    """Open a generated copy in the selected editor. Return its ID only after title verification."""
    owner = desktop.selected_editor(exe, editor_id)
    menu = desktop.menu_item(gui.GetMenu(owner), ("file",)).hSubMenu
    command = desktop.menu_item(menu, ("open",))
    if command.hSubMenu or not 0 < command.wID <= 0xffff or len(str(path)) >= 260:
        raise ValueError("Unsupported Open command or schematic path. Inspect TINA.")
    if diagram_export.owned_dialogs(owner):
        raise ValueError("Editor is busy. Close existing dialogs before opening a copy.")
    _verify_editor(owner, exe, editor_id)
    gui.PostMessage(owner, con.WM_COMMAND, command.wID, 0)
    deadline = time.monotonic() + diagram_export.TIMEOUT_SECONDS
    submitted = None
    expected = {path.stem.casefold(), path.name.casefold()}
    while time.monotonic() < deadline:
        await asyncio.sleep(diagram_export.POLL_SECONDS)
        dialogs = diagram_export.owned_dialogs(owner)
        if len(dialogs) > 1 or (submitted and dialogs and dialogs != [submitted]):
            raise ValueError("Unexpected dialog while opening schematic. Inspect TINA.")
        if not submitted and dialogs:
            _verify_editor(owner, exe, editor_id)
            submitted = dialogs[0]
            diagram_export.submit_file(owner, submitted, path, expected_sha256=digest)
        elif submitted and not dialogs:
            active = desktop.editor_window(owner, exe)
            if active and active["title"].casefold().removesuffix(" - schematic editor") in expected:
                return active["editor_id"]
            if active and active["editor_id"] != editor_id:
                raise ValueError("Unexpected active schematic. No analysis was requested.")
    raise ValueError("Could not verify the generated schematic in the selected editor.")


async def run_batch(exe: Path, root: Path, editor_id: str, cases: list[batch.Case],
                    timeout_seconds: int, offset: int, limit: int, *,
                    source: schematic.Snapshot | None = None) -> dict[str, object]:
    """Run prevalidated cases under one desktop lock. Keep completed exports on failure."""
    plots = _BatchPlots()
    collection = batch.Collection(offset, limit)
    report = {"version": 1, "editor_id": editor_id, "plan": batch.preview(cases, source),
              "status": "completed", "runs": collection.runs}
    for index, case in enumerate(cases):
        stage = "analysis"
        try:
            await asyncio.sleep(0)
            variant = None
            if isinstance(case, batch.Variant):
                stage = "prepare_schematic"
                if source is None:
                    raise ValueError("Component sweep is missing its source snapshot.")
                desktop.selected_editor(exe, editor_id)
                variant = batch.write_variant(root, source, case)
                report["plan"]["runs"][index]["schematic"] = variant
                stage = "open_schematic"
                editor_id = await _open_variant(exe, editor_id, Path(variant["path"]), variant["sha256"])
                report["active_editor_id"] = editor_id
                stage = "analysis"
            page_size = batch.MAX_DC_ROWS if case.analysis == Analysis.DC_TABLE else 0
            data = await run(exe, root, editor_id, case.analysis, timeout_seconds, 0, page_size,
                             parameters=case.parameters, plots=plots)
            collection.add(case.name, case.analysis, data)
            if variant:
                collection.runs[-1]["schematic"] = variant
            if case.analysis == Analysis.DC_TABLE and index + 1 < len(cases):
                stage = "close_dc_table"
                await _release_table(exe, editor_id, data["table_id"])
        except (ValueError, OSError, pywintypes.error) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "Check Windows permissions and TINA."
            report.update(status="stopped", failure={"run": case.name, "stage": stage, "reason": reason})
            break
    report["collected"] = len(collection.runs)
    report["skipped"] = [case.name for case in cases[index + 1:]]
    filename = f"tina-batch-{secrets.token_hex(12)}.json"
    try:
        path = files.workspace_file(root, filename, {".json"})
        payload = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        files.create_file(path, payload.encode("utf-8"))
        report["report_filename"] = filename
    except (OSError, ValueError):
        report["report_error"] = "Could not save the batch report. Keep this response and check the workspace."
    return report
