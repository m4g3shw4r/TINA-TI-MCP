"""One bounded text export from a selected TINA diagram or DC table."""

import asyncio
import ctypes
from ctypes import wintypes
import hashlib
from pathlib import Path
import secrets
import time

import pywintypes
import win32con as con
import win32file
import win32gui as gui
import win32process
import winerror

import desktop
import files
from dc_table import parse_dc_table
from results import summarize

TIMEOUT_SECONDS = 15
POLL_SECONDS = 0.15
MESSAGE_TIMEOUT_MS = 750
# Win32 dlgs.h identifiers for classic file dialogs.
FILENAME_EDIT = 0x480
FILENAME_COMBO = 0x47C
FILE_TYPE_COMBO = 0x470
_TEXT = ("text", "as text", "text file", "as text file", "text (*.txt)", "text file (*.txt)")


def _export_command(menu: int) -> tuple[int, bool]:
    """Return File > Export command and whether it explicitly selects text."""
    file_menu = desktop.menu_item(menu, ("file",)).hSubMenu
    export = desktop.menu_item(file_menu, ("export", "exports"))
    specific = bool(export.hSubMenu)
    item = desktop.menu_item(export.hSubMenu, _TEXT) if specific else export
    if item.hSubMenu or not 0 < item.wID <= 0xFFFF:
        raise ValueError("No supported text export command. Use File > Export manually.")
    return item.wID, specific


def send_control(hwnd: int, message: int, wparam: int = 0, lparam: ctypes.Array | int = 0) -> int:
    """Send a bounded Windows control message, raising ValueError on timeout or failure."""
    send = ctypes.WinDLL("user32", use_last_error=True).SendMessageTimeoutW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p,
                     wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    send.restype = wintypes.LPARAM
    result = ctypes.c_size_t()
    if not send(hwnd, message, wparam, lparam, con.SMTO_ABORTIFHUNG | con.SMTO_BLOCK,
                MESSAGE_TIMEOUT_MS, ctypes.byref(result)):
        raise ValueError("TINA dialog did not respond. Inspect it before retrying.")
    return ctypes.c_ssize_t(result.value).value


def control_text(hwnd: int) -> str:
    """Read a short dialog field, rejecting truncation."""
    buffer = ctypes.create_unicode_buffer(512)
    if send_control(hwnd, con.WM_GETTEXT, len(buffer), buffer) >= len(buffer) - 1:
        raise ValueError("Unexpectedly long dialog field. Inspect the export manually.")
    return buffer.value


def dc_button(owner: int, *, close: bool = False) -> int:
    """Identify a unique enabled Save or Close control in a verified DC table."""
    buttons = []
    names = {"close"} if close else {"save", "save as", "save to file", "save as text", "save to text file"}

    def collect(hwnd: int, _: object) -> bool:
        if (gui.IsWindowVisible(hwnd) and gui.IsWindowEnabled(hwnd)
                and gui.GetClassName(hwnd).casefold() in {"button", "tbutton", "tbitbtn"}):
            caption = control_text(hwnd).replace("&", "").rstrip(".… ").casefold()
            if caption in names:
                buttons.append(hwnd)
        return True

    gui.EnumChildWindows(owner, collect, None)
    if len(buttons) != 1:
        if close:
            raise ValueError("Cannot verify a unique DC table Close button. Inspect TINA.")
        raise ValueError("Expected one enabled DC table Save button. Save manually and use tina_read_dc_table.")
    return buttons[0]


def owned_dialogs(owner: int) -> list[int]:
    """Find visible native dialogs owned directly by the selected TINA window."""
    thread = win32process.GetWindowThreadProcessId(owner)
    matches = []

    def collect(hwnd: int, _: object) -> bool:
        if (gui.IsWindowVisible(hwnd) and gui.GetClassName(hwnd) == "#32770"
                and win32process.GetWindowThreadProcessId(hwnd) == thread
                and gui.GetWindow(hwnd, con.GW_OWNER) == owner):
            matches.append(hwnd)
        return True

    gui.EnumWindows(collect, None)
    return matches


def _controls(dialog: int, explicit_text: bool, *, opening: bool = False) -> tuple[int, int]:
    """Require an unambiguous classic Open or Save dialog."""
    titles = {"open", "open circuit", "open schematic"} if opening else {
        "save", "save as", "export", "export as", "export to text", "export as text",
        "export text file", "save as text", "save dc results", "save to file",
    }
    action = "open" if opening else "save"
    if gui.GetWindowText(dialog).casefold() not in titles:
        raise ValueError("Unexpected TINA dialog. Inspect TINA manually.")
    edits, buttons, types = [], [], []

    def collect(hwnd: int, _: object) -> bool:
        if not gui.IsWindowVisible(hwnd) or not gui.IsWindowEnabled(hwnd):
            return True
        kind = gui.GetClassName(hwnd).casefold()
        ident = gui.GetDlgCtrlID(hwnd)
        if kind == "edit":
            parent = gui.GetParent(hwnd)
            if ident == FILENAME_EDIT or gui.GetDlgCtrlID(parent) == FILENAME_COMBO:
                edits.append(hwnd)
        elif kind == "button" and ident == con.IDOK and control_text(hwnd).replace("&", "").casefold() == action:
            buttons.append(hwnd)
        elif kind == "combobox" and ident == FILE_TYPE_COMBO:
            types.append(control_text(hwnd).casefold())
        return True

    gui.EnumChildWindows(dialog, collect, None)
    if len(edits) != 1 or len(buttons) != 1:
        raise ValueError(f"Cannot identify the filename and {action} controls. Inspect TINA.")
    if not opening and (types or not explicit_text) and (len(types) != 1 or "(*.txt)" not in types[0]):
        raise ValueError("Export format is unverified. Choose text in TINA and export manually.")
    return edits[0], buttons[0]


def submit_file(owner: int, dialog: int, path: Path, *, explicit_text: bool = False,
                expected_sha256: str | None = None) -> None:
    """Verify a fresh save path or a generated schematic's hash before submitting."""
    opening = expected_sha256 is not None
    edit, button = _controls(dialog, explicit_text, opening=opening)
    if not send_control(edit, con.WM_SETTEXT, 0, ctypes.create_unicode_buffer(str(path))):
        raise ValueError("TINA refused the generated filename.")
    if opening:
        data = files.read_file(path, files.SCHEMATIC_BYTES)
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError("Schematic copy changed before opening. Inspect the workspace.")
    elif path.exists() or path.is_symlink() or path.is_junction():
        raise ValueError("Export target changed. Inspect the dialog before retrying.")
    if (owned_dialogs(owner) != [dialog] or _controls(dialog, explicit_text, opening=opening) != (edit, button)
            or control_text(edit) != str(path)):
        raise ValueError("File dialog changed. Inspect TINA before retrying.")
    gui.PostMessage(button, con.BM_CLICK, 0, 0)


def _closed_file(path: Path) -> bytes | None:
    """Read the new file exclusively once its writer closes. Reject links and devices."""
    try:
        handle = win32file.CreateFile(str(path), con.GENERIC_READ, 0, None,
                                     con.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
    except pywintypes.error as exc:
        if exc.winerror in (winerror.ERROR_FILE_NOT_FOUND, winerror.ERROR_SHARING_VIOLATION):
            return None
        raise
    try:
        info = win32file.GetFileInformationByHandle(handle)
        attributes, links = info[0], info[7]
        if links != 1 or attributes & (con.FILE_ATTRIBUTE_REPARSE_POINT | con.FILE_ATTRIBUTE_DIRECTORY):
            raise ValueError("Refusing a linked or non-regular result file.")
        size = win32file.GetFileSize(handle)
        if size > files.EXPORT_BYTES:
            raise ValueError("Result exceeds 8 MiB. Export a smaller table.")
        if not size:
            return None
        _, data = win32file.ReadFile(handle, size)
        if len(data) != size:
            raise ValueError("Incomplete result export. Inspect the file before retrying.")
        return data
    finally:
        handle.Close()


async def _export(exe: Path, owner: int, selected: dict[str, str], path: Path,
                  kind: desktop.WindowKind) -> bytes:
    """Advance one export through dialog and file completion with a shared deadline."""
    if kind == desktop.WindowKind.DC_TABLE:
        identity = desktop.dc_window
        target, message, command = dc_button(owner), con.BM_CLICK, 0
        # TINA.CHM > Table of DC Results describes a text-only Save action.
        explicit_text = True
    else:
        identity = desktop.diagram_window
        target, message = owner, con.WM_COMMAND
        command, explicit_text = _export_command(gui.GetMenu(owner))
    if owned_dialogs(owner) or identity(owner, exe) != selected:
        raise ValueError("Result window changed or busy. Check tina_status again.")
    deadline = time.monotonic() + TIMEOUT_SECONDS
    gui.PostMessage(target, message, command, 0)
    dialog = None
    previous = None
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_SECONDS)
        if identity(owner, exe, allow_disabled=True) != selected:
            raise ValueError("Result window changed during export. Check tina_status.")
        opened = owned_dialogs(owner)
        if len(opened) > 1 or (dialog and opened and opened != [dialog]):
            raise ValueError("Unexpected TINA dialog. Check the export manually.")
        if dialog is None and opened:
            dialog = opened[0]
            submit_file(owner, dialog, path, explicit_text=explicit_text)
        elif dialog and not opened and gui.IsWindowEnabled(owner):
            data = _closed_file(path)
            if data is not None and data == previous:
                return data
            previous = data
    raise ValueError(f"Export timed out. Check TINA and {path.name} before retrying.")


async def extract(exe: Path, root: Path, result_id: str, offset: int, limit: int, *,
                  kind: desktop.WindowKind = desktop.WindowKind.DIAGRAM) -> dict[str, object]:
    """Export a selected TINA result to root and parse a page or raise ValueError."""
    if kind == desktop.WindowKind.DC_TABLE:
        discover, parse, prefix = desktop.dc_tables, parse_dc_table, "tina-dc"
    elif kind == desktop.WindowKind.DIAGRAM:
        discover, parse, prefix = desktop.diagrams, summarize, "tina"
    else:
        raise ValueError("Only plots and DC tables can be exported.")
    try:
        matches = [(h, d) for h, d in discover(exe).items() if d[kind.value] == result_id]
        if len(matches) != 1:
            raise ValueError("Result unavailable or changed. Check tina_status.")
        owner, selected = matches[0]
        path = files.workspace_file(root, f"{prefix}-{secrets.token_hex(12)}.txt", files.EXPORTS)
        if path.exists() or path.is_symlink() or path.is_junction() or len(str(path)) >= 260:
            raise ValueError("Choose a shorter workspace path with a free export filename.")
        data = await _export(exe, owner, selected, path, kind)
        try:
            summary = await asyncio.to_thread(parse, data, offset, limit)
        except ValueError as exc:
            raise ValueError(f"Check the exported table {path.name}. {exc}") from exc
        return {**selected, "filename": path.name, "sha256": hashlib.sha256(data).hexdigest(), **summary}
    except pywintypes.error as exc:
        raise ValueError("Windows export failed. Check TINA, permissions and the workspace.") from exc
