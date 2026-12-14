"""Typed settings shared by offline validation and the Windows simulation workflow."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from desktop import Analysis

# Bound sweep work per call. This is a server policy, not a TINA solver limit.
Points = Annotated[int, Field(ge=2, le=100_000, description="Total points including both endpoints")]
_STRICT = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, frozen=True)


class DCSweep(BaseModel):
    """Endpoints use the selected input's base unit (V, A or ohms). Descending sweeps are valid."""

    model_config = _STRICT
    start_value: float
    end_value: float
    points: Points
    input_name: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$")] | None = None
    hysteresis: bool | None = None


class ACTransfer(BaseModel):
    """Increasing frequency range in Hz. Selecting a diagram clears the other plot choices."""

    model_config = _STRICT
    start_hz: float = Field(gt=0)
    end_hz: float = Field(gt=0)
    points: Points
    spacing: Literal["linear", "logarithmic"] | None = None
    diagram: Literal["amplitude", "phase", "amplitude_phase", "nyquist", "group_delay"] | None = None


class Transient(BaseModel):
    """Start display and end time in seconds. TINA always starts the simulation at zero."""

    model_config = _STRICT
    start_seconds: float = Field(default=0, ge=0)
    end_seconds: float = Field(gt=0)
    initial_conditions: Literal["operating_point", "use_initial_conditions", "zero"] | None = None
    draw_excitation: bool | None = None
    integration_method: Literal["euler", "gear"] | None = None


Parameters = DCSweep | ACTransfer | Transient


def validate(analysis: Analysis, parameters: Parameters) -> dict[str, object]:
    """Return normalized settings for one analysis, raising ValueError before dispatch on mismatch."""
    if analysis == Analysis.DC_SWEEP and isinstance(parameters, DCSweep):
        if parameters.start_value == parameters.end_value:
            raise ValueError("DC sweep endpoints must differ.")
        if parameters.input_name is not None and parameters.input_name.strip() != parameters.input_name:
            raise ValueError("Supply the exact DC input name without surrounding spaces.")
    elif analysis == Analysis.AC_TRANSFER and isinstance(parameters, ACTransfer):
        if parameters.start_hz >= parameters.end_hz:
            raise ValueError("AC end_hz must exceed start_hz.")
    elif analysis == Analysis.TRANSIENT and isinstance(parameters, Transient):
        if parameters.start_seconds >= parameters.end_seconds:
            raise ValueError("Transient end_seconds must exceed start_seconds.")
    else:
        raise ValueError(f"Parameters do not match {analysis.value}. DC tables take no parameters.")
    return parameters.model_dump(exclude_none=True)
