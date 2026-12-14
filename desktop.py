"""Optional Windows adapter for the English TINA-TI 9 schematic editor."""

import hashlib
import os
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


def _item(menu: int, names: tuple[str, ...]):
    """Require exactly one enabled native item matching a full menu caption."""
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
        if not menu:
            raise ValueError("Expected a native English TINA analysis menu.")
        item = _item(menu, names)
        menu = item.hSubMenu
    if menu or not 0 < item.wID <= 0xFFFF:
        raise ValueError("No valid analysis command. Use the TINA menu manually.")
    return item.wID


def _editor(hwnd: int, exe: Path) -> dict[str, str] | None:
    """Identify a visible editor by executable, process, window and document caption."""
    if not win32gui.IsWindowVisible(hwnd) or not win32gui.IsWindowEnabled(hwnd):
        return None
    title = win32gui.GetWindowText(hwnd)
    if "schematic editor" not in title.casefold():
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
    return {"editor_id": token, "title": title}


def editors(exe: Path) -> dict[int, dict[str, str]]:
    """Return matching editors by handle. Omit inaccessible or closing windows."""
    found = {}

    def collect(hwnd: int, _: object) -> bool:
        try:
            record = _editor(hwnd, exe)
        except pywintypes.error:
            # Inaccessible and disappearing windows cannot be eligible targets.
            return True
        if record:
            found[hwnd] = record
        return True

    win32gui.EnumWindows(collect, None)
    return found


def request(exe: Path, editor_id: str, analysis: Analysis) -> dict[str, str]:
    """Queue one allowed command for a matching editor. Never infer completion."""
    try:
        matches = [hwnd for hwnd, record in editors(exe).items()
                   if record["editor_id"] == editor_id]
        if len(matches) != 1:
            raise ValueError("Editor unavailable or changed. Check tina_status and the circuit.")
        hwnd = matches[0]
        command = command_id(win32gui.GetMenu(hwnd), analysis)
        current = _editor(hwnd, exe)
        if not current or current["editor_id"] != editor_id:
            raise ValueError("The selected schematic changed. Check tina_status again.")
        win32gui.PostMessage(hwnd, win32con.WM_COMMAND, command, 0)
    except pywintypes.error as exc:
        raise ValueError("Windows denied the TINA request. Check editor state and privileges.") from exc
    return {**current, "analysis": analysis.value, "status": "queued",
            "next": "Check TINA for a dialog or error. Confirm settings and export results manually."}
