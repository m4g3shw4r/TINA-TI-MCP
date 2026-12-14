"""Run one TINA-TI analysis against an existing editor and export its new result."""

import asyncio
from pathlib import Path
import re
import time

import pywintypes
import win32con as con
import win32gui as gui
import win32process

import desktop
import diagram_export
import settings_dialog
from desktop import Analysis, WindowKind
from parameters import Parameters, validate

# QSMANUAL.PDF pp. 51–55 show DC result1, AC Ampl2 and TR result1.
_PLOTS = {
    Analysis.DC_SWEEP: r"dc\b",
    Analysis.AC_TRANSFER: r"ac\b",
    Analysis.TRANSIENT: r"(?:tr|transient)\b",
}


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
        if circuit and circuit.casefold() != editor_title.rpartition(" - ")[0].casefold():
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
                parameters: Parameters | None) -> tuple[WindowKind, str, bool]:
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
        fresh = {h: t for h, t in _visible(thread).items() if h not in before}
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
              offset: int, limit: int, *, parameters: Parameters | None = None) -> dict[str, object]:
    """Validate options before dispatch, then return one parsed page or fail without retrying."""
    applied = validate(analysis, parameters) if parameters is not None else None
    try:
        editor = desktop.selected_editor(exe, editor_id)
        thread = win32process.GetWindowThreadProcessId(editor)
        before = _visible(thread)
        if editor not in before or any(desktop.matches_title(t, WindowKind.EDITOR)
                                       for h, t in before.items() if h != editor):
            raise ValueError("Cannot isolate the editor. Use one editor per TINA UI thread.")
        request = desktop.request(exe, editor_id, analysis)
        kind, result_id, confirmed = await _wait(
            exe, editor, request, analysis, thread, before, time.monotonic() + timeout_seconds, parameters,
        )
        _verify_editor(editor, exe, editor_id)
        result = await diagram_export.extract(exe, root, result_id, offset, limit, kind=kind)
    except pywintypes.error as exc:
        raise ValueError("Windows could not verify the analysis windows. Inspect TINA before retrying.") from exc
    return {**result, "editor_id": editor_id, "editor_title": request["title"],
            "analysis": analysis.value, "status": "extracted", "settings_confirmed": confirmed,
            "applied_parameters": applied}
