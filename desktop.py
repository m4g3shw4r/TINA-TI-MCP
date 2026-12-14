"""Optional Windows adapter for the English TINA-TI 9 schematic editor."""

import hashlib
import os
import re
from enum import StrEnum
from pathlib import Path

if os.name == "nt":
    import pywintypes
    import win32api
    import win32con
    import win32gui
    import win32gui_struct
    import win32process


class Analysis(StrEnum):
    """Only these analysis requests can cross the desktop boundary."""

    DC_TABLE = "dc_table"
    DC_SWEEP = "dc_sweep"
    AC_TRANSFER = "ac_transfer"
    TRANSIENT = "transient"


class WindowKind(StrEnum):
    """Window roles with distinct identity fields in tina_status."""

    EDITOR = "editor_id"
    DIAGRAM = "diagram_id"
    DC_TABLE = "table_id"


# English settings captions in QSMANUAL.PDF, pp. 51, 52 and 55.
SETTINGS_TITLES = {
    Analysis.DC_SWEEP: "dc transfer characteristic",
    Analysis.AC_TRANSFER: "ac transfer characteristic",
    Analysis.TRANSIENT: "transient analysis",
}


# TI SBOU052A, section 4. Captions vary slightly between releases.
_PATHS = {
    Analysis.DC_TABLE: (("dc analysis",), ("table of dc results",)),
    Analysis.DC_SWEEP: (("dc analysis",), ("dc transfer characteristic",)),
    Analysis.AC_TRANSFER: (("ac analysis",), ("ac transfer characteristic",)),
    Analysis.TRANSIENT: (("transient", "transient analysis"),),
}


def version(exe: Path) -> str | None:
    """Read installed version metadata without running TINA or loading a device."""
    if os.name != "nt" or not exe.is_file():
        return None
    try:
        info = win32api.GetFileVersionInfo(str(exe), "\\")
    except pywintypes.error as exc:
        raise ValueError("Cannot read TINA.EXE version information.") from exc
    return ".".join(str(part) for key in ("FileVersionMS", "FileVersionLS")
                    for part in (info[key] >> 16, info[key] & 0xFFFF))


def menu_item(menu: int, names: tuple[str, ...]):
    """Require exactly one enabled native item matching a full menu caption."""
    if not menu:
        raise ValueError("Expected a native English TINA menu.")
    matches = []
    for position in range(win32gui.GetMenuItemCount(menu)):
        buffer, keep_alive = win32gui_struct.EmptyMENUITEMINFO()
        win32gui.GetMenuItemInfo(menu, position, True, buffer)
        item = win32gui_struct.UnpackMENUITEMINFO(buffer)
        label = (item.text or "").split("\t")[0].replace("&", "").rstrip(".… ").casefold()
        if label in names:
            matches.append(item)
    if len(matches) != 1 or matches[0].fState & win32con.MFS_DISABLED:
        raise ValueError(f"Missing, ambiguous or disabled TINA menu item '{names[0]}'.")
    return matches[0]


def command_id(menu: int, analysis: Analysis) -> int:
    """Resolve an allowed analysis by menu path. Fail closed on custom menus."""
    for names in (("analysis",), *_PATHS[analysis]):
        item = menu_item(menu, names)
        menu = item.hSubMenu
    if menu or not 0 < item.wID <= 0xFFFF:
        raise ValueError("No valid analysis command. Use the TINA menu manually.")
    return item.wID


def matches_title(title: str, kind: WindowKind) -> bool:
    """Distinguish DC tables from plots, including captions prefixed by a circuit."""
    name = title.rsplit(" - ", 1)[-1].strip().casefold()
    if kind == WindowKind.EDITOR:
        return "schematic editor" in title.casefold()
    if name in SETTINGS_TITLES.values():
        return False
    if name in {"voltages/currents", "voltages / currents", "dc voltages/currents",
                "table of dc results", "dc results"}:
        return kind == WindowKind.DC_TABLE
    # QSMANUAL.PDF pages 52, 53 and 56 show DC result1, AC Ampl2 and TR result1.
    return kind == WindowKind.DIAGRAM and bool(re.match(r"(?:dc|ac|tr|transient|diagram)\b", name))


def _window(hwnd: int, exe: Path, *, kind: WindowKind, allow_disabled: bool = False) -> dict[str, str] | None:
    """Match a visible TINA window. Its own modal save dialog can disable it."""
    if not win32gui.IsWindowVisible(hwnd) or (not allow_disabled and not win32gui.IsWindowEnabled(hwnd)):
        return None
    title = win32gui.GetWindowText(hwnd)
    if not matches_title(title, kind):
        return None
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    try:
        image = Path(win32process.GetModuleFileNameEx(handle, 0))
    finally:
        handle.Close()
    if image != exe:
        return None
    token = hashlib.sha256(f"{pid}/{hwnd}/{title}".encode()).hexdigest()[:24]
    return {kind.value: token, "title": title}


def editor_window(hwnd: int, exe: Path, *, allow_disabled: bool = False) -> dict[str, str] | None:
    """Check the editor identity, including during its modal settings dialog if requested."""
    return _window(hwnd, exe, kind=WindowKind.EDITOR, allow_disabled=allow_disabled)


def diagram_window(hwnd: int, exe: Path, *, allow_disabled: bool = False) -> dict[str, str] | None:
    """Return the matching diagram identity or None for a different window."""
    return _window(hwnd, exe, kind=WindowKind.DIAGRAM, allow_disabled=allow_disabled)


def dc_window(hwnd: int, exe: Path, *, allow_disabled: bool = False) -> dict[str, str] | None:
    """Return the matching DC table identity or None for a different window."""
    return _window(hwnd, exe, kind=WindowKind.DC_TABLE, allow_disabled=allow_disabled)


def _windows(exe: Path, kind: WindowKind) -> dict[int, dict[str, str]]:
    """Return eligible windows by handle. Omit inaccessible or closing windows."""
    found = {}

    def collect(hwnd: int, _: object) -> bool:
        try:
            record = _window(hwnd, exe, kind=kind)
        except pywintypes.error:
            # Inaccessible and disappearing windows cannot be eligible targets.
            return True
        if record:
            found[hwnd] = record
        return True

    win32gui.EnumWindows(collect, None)
    return found


def editors(exe: Path) -> dict[int, dict[str, str]]:
    """List active schematic editors belonging to the configured executable."""
    return _windows(exe, WindowKind.EDITOR)


def diagrams(exe: Path) -> dict[int, dict[str, str]]:
    """List active result diagrams belonging to the configured executable."""
    return _windows(exe, WindowKind.DIAGRAM)


def dc_tables(exe: Path) -> dict[int, dict[str, str]]:
    """List active operating-point tables for the configured TINA installation."""
    return _windows(exe, WindowKind.DC_TABLE)


def selected_editor(exe: Path, editor_id: str) -> int:
    """Find one current editor by ID or raise ValueError before dispatch."""
    matches = [hwnd for hwnd, record in editors(exe).items() if record["editor_id"] == editor_id]
    if len(matches) != 1:
        raise ValueError("Editor unavailable or changed. Check tina_status and the circuit.")
    return matches[0]


def request(exe: Path, editor_id: str, analysis: Analysis) -> dict[str, str]:
    """Queue one allowed command for a matching editor. Never infer completion."""
    try:
        hwnd = selected_editor(exe, editor_id)
        command = command_id(win32gui.GetMenu(hwnd), analysis)
        current = editor_window(hwnd, exe)
        if not current or current["editor_id"] != editor_id:
            raise ValueError("The selected schematic changed. Check tina_status again.")
        win32gui.PostMessage(hwnd, win32con.WM_COMMAND, command, 0)
    except pywintypes.error as exc:
        raise ValueError("Windows denied the TINA request. Check editor state and privileges.") from exc
    tool = "tina_extract_dc_table" if analysis == Analysis.DC_TABLE else "tina_extract_results"
    return {**current, "analysis": analysis.value, "status": "queued",
            "next": f"Check TINA for settings or errors. Verify the result in tina_status and call {tool}."}
