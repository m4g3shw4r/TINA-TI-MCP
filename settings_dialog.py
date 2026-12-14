"""Apply typed parameters to a verified English TINA 9 analysis dialog."""

import ctypes
from decimal import Decimal, InvalidOperation
import re

import win32con as con
import win32gui as gui

import diagram_export as controls
from dc_table import PREFIX_EXPONENTS
from parameters import ACTransfer, DCSweep, Parameters, Transient

# QSMANUAL.PDF pp. 51, 52 and 55. Delphi labels may have no separate HWND.
_EDITS = {"edit", "tedit", "tmaskedit", "tnumedit", "tfloatedit", "trealedit", "tnumberedit", "tspinedit"}
_COMBOS = {"combobox", "tcombobox"}
_DIAGRAMS = {
    "amplitude": "amplitude", "phase": "phase", "amplitude_phase": "amplitude phase",
    "nyquist": "nyquist", "group_delay": "group delay",
}
_INITIAL = {
    "operating_point": "calculate operating point",
    "use_initial_conditions": "use initial conditions",
    "zero": "zero initial values",
}


def _fields(parameters: Parameters) -> tuple[dict[str, float], dict[str, bool]]:
    """Return numeric rows in documented order and requested switch states."""
    switches = {}
    if isinstance(parameters, DCSweep):
        rows = {"start_value": parameters.start_value, "end_value": parameters.end_value,
                "points": parameters.points}
        if parameters.hysteresis is not None:
            switches["enable hysteresis run"] = parameters.hysteresis
    elif isinstance(parameters, ACTransfer):
        rows = {"start_hz": parameters.start_hz, "end_hz": parameters.end_hz, "points": parameters.points}
        if parameters.spacing:
            switches[parameters.spacing] = True
        if parameters.diagram:
            switches.update({caption: key == parameters.diagram for key, caption in _DIAGRAMS.items()})
    else:
        rows = {"start_seconds": parameters.start_seconds, "end_seconds": parameters.end_seconds}
        if parameters.initial_conditions:
            switches[_INITIAL[parameters.initial_conditions]] = True
        if parameters.draw_excitation is not None:
            switches["draw excitation"] = parameters.draw_excitation
        if parameters.integration_method:
            switches[parameters.integration_method] = True
    return rows, switches


def _locate(dialog: int, count: int, labels: dict[str, bool], wants_input: bool
            ) -> tuple[list[int], dict[str, int], int | None]:
    """Require one aligned column of distinct numeric rows and unique requested controls."""
    edits, combos, switches = [], [], {}

    def collect(hwnd: int, _: object) -> bool:
        if not gui.IsWindowVisible(hwnd):
            return True
        kind = gui.GetClassName(hwnd).casefold()
        if kind in _EDITS and gui.GetClassName(gui.GetParent(hwnd)).casefold() not in _COMBOS:
            edits.append(hwnd)
        elif kind in _COMBOS:
            combos.append(hwnd)
        elif kind in {"button", "tradiobutton", "tcheckbox"}:
            text = controls.control_text(hwnd).replace("&", "").casefold()
            label = " ".join(text.split())
            if label in labels:
                if label in switches:
                    raise ValueError(f"Duplicate setting '{label}'. Check TINA manually.")
                switches[label] = hwnd
        return True

    gui.EnumChildWindows(dialog, collect, None)
    if len(edits) != count or (wants_input and len(combos) != 1) or switches.keys() != labels.keys():
        raise ValueError("Missing or ambiguous analysis controls. Inspect TINA before retrying.")
    combo = combos[0] if wants_input else None
    requested = edits + list(switches.values()) + ([combo] if combo else [])
    if any(not gui.IsWindowEnabled(h) for h in requested):
        raise ValueError("A requested analysis setting is disabled.")
    if any(gui.GetWindowLong(h, con.GWL_STYLE) & con.ES_READONLY for h in edits):
        raise ValueError("A numeric analysis setting is read-only.")
    rects = {h: gui.GetWindowRect(h) for h in edits}
    edits.sort(key=lambda h: rects[h][1])
    if (any(rects[a][3] > rects[b][1] for a, b in zip(edits, edits[1:]))
            or max(r[0] for r in rects.values()) >= min(r[2] for r in rects.values())):
        raise ValueError("Unexpected TINA numeric field layout. Inspect the dialog manually.")
    return edits, switches, combo


def _choose_input(combo: int, name: str) -> None:
    """Select an existing source by exact name and notify the dialog of the selection."""
    text = ctypes.create_unicode_buffer(name)
    index = controls.send_control(combo, con.CB_FINDSTRINGEXACT, -1, text)
    if not 0 <= index < 0x7fffffff or controls.send_control(combo, con.CB_FINDSTRINGEXACT, index, text) != index:
        raise ValueError("DC sweep input is missing or ambiguous. Check the source label in TINA.")
    if controls.control_text(combo) == name:
        return
    if controls.send_control(combo, con.CB_SETCURSEL, index, 0) != index:
        raise ValueError("TINA rejected the requested DC input.")
    selection = (con.CBN_SELCHANGE << 16) | (gui.GetDlgCtrlID(combo) & 0xffff)
    controls.send_control(gui.GetParent(combo), con.WM_COMMAND, selection, combo)
    if controls.control_text(combo) != name:
        raise ValueError("DC input readback differs from the requested name. Inspect TINA.")


def _checked(hwnd: int) -> bool:
    """Read a two-state control, refusing mixed or unknown states."""
    state = controls.send_control(hwnd, con.BM_GETCHECK, 0, 0)
    if state not in (con.BST_CHECKED, con.BST_UNCHECKED):
        raise ValueError("Ambiguous checkbox or radio button state.")
    return state == con.BST_CHECKED


def _matches_number(hwnd: int, value: float) -> bool:
    """Compare exact decimal values, including TINA engineering suffixes such as 1M and 1u."""
    text = controls.control_text(hwnd).strip().replace(",", ".")
    match = re.fullmatch(r"([+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+))(?:[eE]([+-]?[0-9]+)|\s*([A-Za-zµμ]+))?", text)
    if not match or (match[3] or "") not in PREFIX_EXPONENTS:
        return False
    exponent = match[2] or PREFIX_EXPONENTS[match[3] or ""]
    try:
        return Decimal(f"{match[1]}e{exponent}") == Decimal(str(value))
    except InvalidOperation:
        return False


def apply(dialog: int, parameters: Parameters) -> None:
    """Set the requested fields and verify all of them. Raise ValueError without pressing OK on mismatch."""
    rows, labels = _fields(parameters)
    source = parameters.input_name if isinstance(parameters, DCSweep) else None
    edits, switches, combo = _locate(dialog, len(rows), labels, source is not None)
    if combo and source:
        _choose_input(combo, source)
    # Enable the selected plot before clearing others, keeping at least one selected.
    for label in sorted(labels, key=labels.__getitem__, reverse=True):
        if _checked(switches[label]) != labels[label]:
            controls.send_control(switches[label], con.BM_CLICK, 0, 0)
    for hwnd, (field, value) in zip(edits, rows.items(), strict=True):
        text = ctypes.create_unicode_buffer(str(value))
        if not controls.send_control(hwnd, con.WM_SETTEXT, 0, text):
            raise ValueError(f"TINA rejected {field}. Check the dialog before retrying.")
    if _locate(dialog, len(rows), labels, source is not None) != (edits, switches, combo):
        raise ValueError("Analysis controls changed. Inspect TINA before retrying.")
    for hwnd, (field, value) in zip(edits, rows.items(), strict=True):
        if not _matches_number(hwnd, value):
            raise ValueError(f"Readback mismatch for {field}. Inspect the dialog before retrying.")
    if combo and controls.control_text(combo) != source:
        raise ValueError("DC input changed during configuration.")
    for label, desired in labels.items():
        if _checked(switches[label]) != desired:
            raise ValueError(f"Readback mismatch for '{label}'. Inspect the dialog before retrying.")
