# TINA-TI MCP

This local [MCP](https://py.sdk.modelcontextprotocol.io/) server helps prepare circuits and read numeric simulation exports. It uses stdio. The client starts it on demand and closes it on disconnect. It never launches TINA, contacts hardware, opens network ports, or edits an existing circuit.

**Default mode is offline.** It can inspect and edit passives, sources, selected device models, nested vendor macros and standalone SPICE files in new copies. It can also prepare sweeps and validate analysis parameters. Experimental desktop mode can open generated variants in an existing TINA-TI 9 editor, run analyses and compare their exports. Live TINA compatibility remains unverified.

## Connect

Open `D:\Mageshwar\Calton\tina-ti-mcp` as the project in Codex. The [project configuration](.codex/config.toml) points to the local virtual environment and script. The paths are specific to this checkout. If you move it, recreate the virtual environment and update both paths. Other [stdio clients](https://developers.openai.com/codex/mcp/) can use the same command and argument list.

For a fresh Windows install, use 64-bit CPython 3.12 with pip. From the project root in PowerShell run

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt
.\.venv\Scripts\python.exe -B -m unittest -v
.\.venv\Scripts\python.exe -B -m pip check
```

The official SDK handles MCP transport, schema validation and client tests. The Windows adapter uses pywin32, also required by the SDK on Windows. The file tools work without a TINA installation. On Linux use `.venv/bin/python` and omit desktop mode.

The client command is `.\.venv\Scripts\python.exe -B server.py`. Running it directly waits for MCP input. It has no interactive prompt. Use `--help` for startup options. The default workspace is [workspace](workspace/) beside the script. Override it with `--workspace` and an existing absolute directory. The Windows installation defaults to `C:\Program Files (x86)\DesignSoft\Tina 9 - TI`. Use `--tina-home` to supply another absolute installation directory.

## Try the offline workflow

Ask your MCP client:

> Check tina_status. Search installed examples for “Precise Active Voltage Divider”. Copy the matching example to divider.tsc in the workspace. Tell me the full path and leave TINA closed.

Open the copy yourself in TINA-TI. Select an analysis and export a numeric trace table to `workspace\divider.txt`. Then ask:

> Read divider.txt with tina_read_results. Tell me the column names, row count, minimum and maximum for each trace, and the x value at each extreme.

| Tool | Inputs and behavior |
|---|---|
| `tina_status` | Returns installation version, workspace and desktop availability. |
| `tina_list_files` | Set `source` to `workspace` or `examples`. Optional `query` filters by substring. Returns names and total matches. |
| `tina_copy_example` | Use an exact listed `example` and a fresh `filename` ending in .tsc. Copies up to 16 MiB. |
| `tina_list_components` | Lists editable fields by `filename` with units, values and a source checksum. Each embedded model field includes its `model` name. Use `offset` and `limit` to see all fields. |
| `tina_edit_components` | Applies 1–32 values or SPICE expressions to a new .tsc, .lib, .mod, .inc or .cir copy with the same extension. |
| `tina_prepare_component_sweep` | Creates a workspace copy for each component combination without opening the editor. |
| `tina_create_netlist` | Provide a new .cir `filename` and ASCII SPICE `text` with title, circuit body and final .END. Maximum 64 KiB after CRLF conversion. |
| `tina_read_netlist` | Reads one UTF-8 or ASCII .cir, .lib, .mod or .inc file up to 64 KiB by `filename`. It returns the original text. |
| `tina_read_results` | Reads a .txt, .csv or .tsv `filename` up to 8 MiB. Returns columns, rows, row count and full-table extrema. |
| `tina_read_dc_table` | Reads a saved .txt or .tsv operating point up to 8 MiB. Returns signed readings and counts by kind. |
| `tina_validate_parameters` | Checks `analysis` and `parameters` offline and returns normalized inputs without touching TINA. |
| `tina_plan_batch` | Validates a batch or sweep offline and returns all runs in order with their baselines. |
| `tina_compare_results` | Compares 2–16 workspace exports of the same analysis against the first file. |

File listings and single results take a zero-based `offset` and a `limit` of 1 to 100, default 25. The catalog scans at most 10,000 entries. Workspace names are plain filenames up to 180 characters. No subdirectories, links or overwrites. Atomic creation requires hard-link support, such as NTFS.

For `tina_read_results`, use one UTF-8 numeric table with 2 to 32 columns and at most 4,096 characters per line. The first column is the independent variable. An optional header carries names and units. Separate values with tabs, commas, semicolons or whitespace. Decimal commas require tabs or semicolons. Whitespace headers must have one token per column. Remove extra titles, engineering suffixes, mixed tables and thousands separators. The first occurrence wins ties. Values retain source units. No unit conversions or interpolation are performed.

## DC operating points

Use `tina_read_dc_table` on a saved table, even in offline mode. This synthetic example shows the supported format.

```text
VP_1          5 V
VP_2          2.5 V
V_R1[1,2]     2.5 V
I_VG1[1,0]   -2.5 mA
```

The installed `TINA.CHM` topic **Analysis → DC Analysis → Table of DC Results** describes the label conventions, filters and text export. The parser identifies `VP_` as node voltage, `V_` as component voltage and `I_` as component current. Omitted units on these labels default to V or A. Other outputs require explicit units. Each row keeps its `label`, `kind` and original `display`. The signed `value` is in the base `unit` of V or A. For example, `-2.5 mA` becomes `-0.0025` A. Counts cover all exported rows, including those outside the requested page.

Use one reading per line with a label, whitespace or a separator (`=`, `:`, `;`), and a number. Decimal points, decimal commas and scientific notation are supported. Unit prefixes are case-sensitive, with `m` for milli and `M` for mega. Use UTF-8, BOM-marked UTF-16 or Windows-1252. Keep lines within 4,096 characters. Malformed readings or incompatible units fail the entire request with a line number.

## Configure analysis parameters

Pass any of the following JSON objects as arguments to `tina_validate_parameters`. For a desktop run, add the verified `editor_id` from `tina_status` to the same object and call `tina_run_analysis`. Offline validation checks the input schema and ranges. It cannot check whether the circuit contains a named source or the installed dialog supports a control.

**DC sweep** uses the selected input's base units, such as volts, amperes or ohms. Both ascending and descending sweeps are supported. The endpoints must differ. Optional `input_name` must match a selectable input exactly. Optional `hysteresis` requests a return sweep when true.

```json
{
  "analysis": "dc_sweep",
  "parameters": {
    "input_name": "VG1", "start_value": -7.5, "end_value": 7.5,
    "points": 201, "hysteresis": false
  }
}
```

**AC transfer** requires positive, increasing frequencies in hertz. Optional `spacing` accepts `linear` or `logarithmic`. Optional `diagram` selects one plot and clears the others. Choices are `amplitude`, `phase`, `amplitude_phase`, `nyquist` and `group_delay`.

```json
{
  "analysis": "ac_transfer",
  "parameters": {
    "start_hz": 10, "end_hz": 1000000, "points": 501,
    "spacing": "logarithmic", "diagram": "amplitude_phase"
  }
}
```

**Transient** uses seconds. Simulation starts at zero. The optional display start defaults to zero and must be nonnegative and less than `end_seconds`. Optional `initial_conditions` accepts `operating_point`, `use_initial_conditions` or `zero`. Optional `integration_method` accepts `euler` or `gear`. Optional `draw_excitation` controls display of the input waveform.

```json
{
  "analysis": "transient",
  "parameters": {
    "start_seconds": 0, "end_seconds": 0.002,
    "initial_conditions": "zero", "draw_excitation": true, "integration_method": "gear"
  }
}
```

Use finite JSON numbers without unit suffixes. Both sweeps require an integer `points` count including both endpoints. The server accepts 2 to 100,000 points to bound requested work. TINA can impose its own limits. The installed `TINA.CHM` topics **Transfer Characteristic**, **AC Transfer** and **Transient Analysis** describe these settings.

Omit `parameters` to keep TINA's current settings. DC operating-point tables take no parameters. When supplying an object, omitted switches and selectors retain their prior state. TINA may remember changes for future runs, including the selected DC input. The server never saves the schematic.

## Edit schematic components

Use a trusted workspace copy. For the example below call `tina_copy_example` with `example` set to `Filters_Others/10MHz LPF SK.TSC` and `filename` set to `filter.tsc`. Call `tina_list_components` with that filename. Check the labels, units and original values before editing.

Pass these arguments to `tina_edit_components` to change R1 to 12 kΩ and C1 to 33 pF in a fresh file.

```json
{
  "source": "filter.tsc",
  "filename": "filter-edited.tsc",
  "changes": {
    "R1": {"unit": "ohm", "value": 12000},
    "C1": {"unit": "F", "value": 3.3e-11}
  }
}
```

Use exact keys from `tina_list_components` and finite JSON numbers. Passive values in `ohm`, `F` and `H` must be positive. The response includes previous and new values, the new path and both SHA-256 checksums. Existing files are never replaced. Each edit starts from the saved file on disk. Unsaved changes in an open editor are outside this workflow.

### Voltage and current sources

Use the plain label for a DC source. For a generator, use the listed `label@parameter` key. The editor keeps the existing waveform type. The field names follow the installed TINA 9 help under Signal Editor → Standard excitations. The mapping to binary fields is inferred from examples.

| Example key | Meaning | Accepted unit and range |
|---|---|---|
| `Vs`, `IS1` | DC voltage or current | `V` or `A`, signed including zero |
| `Vin@offset` | Generator DC level | `V` or `A`, signed including zero |
| `ILOAD@amplitude` | Waveform amplitude | `V` or `A`, signed including zero |
| `Vin@frequency` | Sinusoidal, square or triangle frequency | `Hz`, positive |
| `Vin@phase` | Sinusoidal phase | `deg`, signed |
| `ILOAD@edge` | Square wave rise/fall time | `s`, zero to half the period |
| `VG1@width` | Pulse width | `s`, positive |
| `IG1@delay` | Unit step time | `s`, nonnegative |

For a mixed edit, copy `Current Measurement/Shunt Amplifier 12V_2.TSC` to `shunt.tsc` with `tina_copy_example`. Check its fields, then call `tina_edit_components` with these arguments.

```json
{
  "source": "shunt.tsc",
  "filename": "shunt-edited.tsc",
  "changes": {
    "Vs": {"unit": "V", "value": 11},
    "ILOAD@amplitude": {"unit": "A", "value": 0.25}
  }
}
```

### Diode, transistor and op-amp models

Call `tina_list_components` first. Use the exact `reference` and `unit` it returns. For example, `T4@BF` selects the forward gain on T4. The `model` field identifies the embedded model. Edits target the selected record in a new copy. The server never writes a shared library or changes the model type.

| Embedded model | Supported keys and units |
|---|---|
| Diode or Schottky SPICE card | `IS`, `IBV`, `IKF`, `ISR` in A, `BV`, `VJ` in V, `RS` in ohm, `CJ`, `CJO` in F, `TT` in s, `N`, `NR` dimensionless |
| NPN or PNP SPICE card | `IS`, `IKF`, `IKR` in A, `BF`, `BR`, `NF`, `NR` dimensionless, `VAF`, `VAR` in V, `RB`, `RC`, `RE` in ohm, `CJE`, `CJC` in F, `TF`, `TR` in s |
| Binary SPICE-BJT | `IS` in A |
| Binary level-3 MOSFET | Threshold `VTO` in V, transconductance parameter `KP` in A/V^2 |
| Binary standard five-pin op-amp | Open-loop gain `AOL` in V/V, input and output resistance `RIN`, `ROUT` in ohm, slew rate `SR` in V/s, input offset `VOS` in V |

Use the unit string `"1"` for dimensionless values including linear gain. Enter finite numbers in base units, such as `13000000` V/s for 13 V/µs. `VOS` and `VTO` allow either sign. Series and output resistances, capacitances, time constants, `IBV` and `ISR` allow zero. All other listed model parameters must be positive.

For example, use `tina_copy_example` to copy `Smps/General/Basic Buck Converter.TSC` to `buck.tsc`. Verify the listed keys, then pass these arguments to `tina_edit_components`.

```json
{
  "source": "buck.tsc",
  "filename": "buck-edited.tsc",
  "changes": {
    "T1@VTO": {"unit": "V", "value": 3.2},
    "OP1@VOS": {"unit": "V", "value": -0.001}
  }
}
```

Individual device records can carry a single embedded `.MODEL` card of up to 64 lines, each with at most 254 text bytes. The reader handles SPICE engineering suffixes, including `M` for milli and `MEG` for mega. Edits write plain numbers, update the line and enclosing record lengths and reread the complete copy. An absent key cannot be added through an edit.

**Format limits.** This experimental reader uses layouts observed in the installed TINA-TI 9 examples. It supports single-circuit OBSS V1.10 files with record revisions 53, 54, 55, 57 and 66. Binary fields use little-endian binary64 values. The reader checks framing, label, pin count, identity, field markers and resulting values. Ambiguous passive references, unknown passive revisions and malformed recognized layouts stop the operation. Duplicate source or model labels, unsupported source revisions and unfamiliar waveforms are omitted. General waveforms expose only the DC offset. Controlled sources, source internal resistance, connectivity, tolerances and drawing geometry are outside the editor's scope.

The format is undocumented. Binary and parser checks cannot establish that TINA loads the generated schematic or uses the requested value. Before relying on a sweep, open one disposable variant in TINA and verify the changed values under Edit → Properties. Only open trusted files. Structural checks do not validate embedded models or external references.

### External SPICE files and nested vendor macros

Use trusted workspace copies. Call `tina_list_components` on the root `.lib`, `.mod`, `.inc` or `.cir` file or on the `.tsc` containing a macro. Use the returned keys exactly. A slash indicates a scope inside the file. It never selects another file.

| Example reference | What changes |
|---|---|
| `MODEL:Q1@BF` | A top-level bipolar model in a standalone file |
| `GLOBAL@TEMPREF` | A top-level `.PARAM` declaration |
| `SUB:AMP@GAIN` | A subcircuit default or local parameter |
| `U1/SUB:AMP/INST:XU5@VMAXIO` | An explicit override on XU5 inside U1's AMP definition |
| `U1/SUB:TL431/MODEL:DMOD1@RS` | A diode model inside a vendor SPICE definition |
| `D1/D1@IS` | A diode inside a nested OBSS schematic |

Editing a definition can affect every instance that uses it. An explicit override changes the selected call. The server evaluates defaults in their declaration scope. It does not simulate runtime instance selection. The `raw` unit means an untyped SPICE parameter in its own scale. For example, `-2m` is returned as `-0.002`. The device model units above also apply to SPICE cards. NMOS and PMOS cards support `VTO`, `KP`, `RS`, `RD` and `IS` where present.

For example, copy `RTD Simulator/RTD3.TSC` to `rtd.tsc` using `tina_copy_example`. Verify its parameter listing and pass the following arguments to `tina_edit_components`.

```json
{
  "source": "rtd.tsc",
  "filename": "rtd-edited.tsc",
  "changes": {"U1/SUB:RTD3@RNOM": {"unit": "raw", "value": 110}}
}
```

### SPICE expressions and include chains

For example, put these three trusted files in the same workspace. Use `root.lib` as the source in MCP calls.

| File | Contents |
|---|---|
| `root.lib` | `.include "stage.inc"` |
| `values.mod` | `.param R=600m` |

Use these lines in `stage.inc`.

```spice
.inc values.mod
.subckt TL431 A K R
.model DMOD1 D (RS={R / 2})
.ends TL431
```

This small example supplies a parameter for an existing schematic. It is not a complete regulator model. `tina_list_components` returns `GLOBAL@R` and `SUB:TL431/MODEL:DMOD1@RS` with its resolved value of 0.3 ohm, original expression and direct dependencies. To replace a formula in a new copy, give `tina_edit_components` an `expression` without surrounding braces. Supply exactly one of `value` or `expression` per change.

```json
{
  "source": "root.lib",
  "filename": "quarter.lib",
  "changes": {
    "SUB:TL431/MODEL:DMOD1@RS": {"unit": "ohm", "expression": "R / 4"}
  }
}
```

The new file contains `RS={R / 4}` and resolves to 0.15 ohm. Changing an input preserves dependent expressions. Setting a formula field to a numeric value replaces the formula, even when the number equals its original result.

**Expression limits.** External files and framed vendor SPICE subcircuits support single-line braced or single-quoted numeric expressions in parameter assignments, instance overrides and recognized model fields. Names are case insensitive. Lookups use enclosing subcircuit scopes before global parameters and allow forward references. The evaluator supports engineering suffixes, `PI`, parentheses, unary signs, `+ - * /`, right-associative powers `^` and `**`, `ABS`, `SQRT`, `EXP`, `LN`, `LOG10`, two-argument `MIN`, `MAX`, `POW` and `PWR` (absolute base). It does not infer dimensions or execute code. Each expression allows 240 ASCII characters, 96 tokens, and 16 levels each of arithmetic and parameter dependencies. Unsupported functions and unresolved names are omitted. Invalid arithmetic or cycles can prevent loading a block. Binary fields accept only numbers.

**Include limits.** Only standalone workspace files expand `.include` or `.inc`. Each operand must be one plain filename, optionally quoted. The server rejects paths, links, repeated files, cycles and `.end` in fragments. All inputs together may use 64 KiB, 16 files including the root and eight include levels. Expanded text permits 8,192 lines and 4,096 bytes per line. Each SPICE block supports up to 2,048 editable fields and four nested subcircuits. The schematic reader descends through four nested vendor records. Stored schematic paths are never followed. Library sections, controls, encrypted content and conditional directives are unsupported.

Each operation snapshots the chain once. Generated model copies contain the expanded text, so later library changes cannot alter them. Listings and reports include child SHA-256 hashes in `includes` and the expanded input digest in `expanded_sha256`. The root digest covers its original bytes. These checks cannot establish that a third-party model is safe to simulate.

## Batch runs and parameter sweeps

Start offline with `tina_plan_batch`. Pass one of the following plans as the tool arguments. The planner validates **every run** before execution. It accepts 2–16 runs. The first run of each analysis type is the baseline for that type.

### Sweep an external model with a schematic

An external file can differ from the copy stored in TINA. To run a sweep, explicitly map each external axis to a matching embedded field. For example, use a workspace copy of the installed `SPICELIB/LM4782.LIB` and a copy of `TI Test Circuits/LM4782.TSC` named `amp.tsc`. List both files first because vendor versions vary.

```json
{
  "plan": {
    "source": "LM4782.LIB",
    "analysis": "transient",
    "component_axes": {
      "SUB:AMP/INST:XU5@VMAXIO": {"unit": "raw", "values": [1.8, 2.125]}
    },
    "target": {
      "filename": "amp.tsc",
      "bindings": {"SUB:AMP/INST:XU5@VMAXIO": "U1/SUB:AMP/INST:XU5@VMAXIO"}
    }
  }
}
```

1. `tina_plan_batch` recalculates every case and checks the bindings before writing. Each axis must drive a bound field directly or through an expression. Bindings need distinct targets with matching parameter, model name, kind and unit.
2. `tina_prepare_component_sweep` produces a fresh model and schematic per case. Omit `target` to produce only external files offline. For a macro-only sweep use the schematic as `source` and the listed schematic keys as axes.
3. In desktop mode, `tina_run_batch` takes the plan and a verified `editor_id`. It opens each generated schematic, exports results and compares compatible metrics to the first case. Each run links both copies, changes and checksums under `schematic` and `schematic.external_model`.

The binding transfers only the selected numeric values. Other circuit and model content comes from the target schematic. It never redirects TINA's library search path. A standalone library has no runnable circuit and requires a bound target for automatic simulation. File creation is atomic per file. A later write failure can leave a completed copy in the workspace.

### Sweep a formula input

Use the three files above with a workspace copy of `TI Test Circuits/TL432 Test Circuit.TSC` named `test.tsc`. Check both field listings first. This plan varies `R` and binds the calculated diode resistance to the matching field in U1.

```json
{
  "plan": {
    "source": "root.lib",
    "analysis": "transient",
    "component_axes": {"GLOBAL@R": {"unit": "raw", "values": [0.6, 0.25, 1]}},
    "target": {
      "filename": "test.tsc",
      "bindings": {"SUB:TL431/MODEL:DMOD1@RS": "U1/SUB:TL431/MODEL:DMOD1@RS"}
    }
  }
}
```

The preview shows 0.3, 0.125 and 0.5 ohm in `target_changes`. Offline preparation writes three independent model and schematic pairs. In desktop mode `tina_run_batch` collects exports and compares compatible results against the first run. A calculation error in any case stops preflight before the first copy or analysis.

### Sweep schematic values

For a diode and transistor sweep, copy `Smps/UCCx813-x_and_UCCx80x/UCC3803_TRANS_STEADY.TSC` to `device.tsc`. This plan combines two diode saturation currents with two transistor forward gains.

```json
{
  "plan": {
    "source": "device.tsc",
    "analysis": "transient",
    "parameters": {"end_seconds": 0.002},
    "component_axes": {
      "D1@IS": {"unit": "A", "values": [1.85e-6, 2.25e-6]},
      "T4@BF": {"unit": "1", "values": [367, 80]}
    }
  }
}
```

Use `tina_plan_batch` to check the grid and `tina_prepare_component_sweep` to generate the four copies offline. In desktop mode, pass the plan and a verified `editor_id` to `tina_run_batch`. It collects exports and compares compatible results with the first case (1.85 µA and gain 367). Each run records the model names, original and requested values, checksums and result file. You can mix model keys with source or passive keys from the same schematic.

For the shunt example, this plan varies the DC supply and load current amplitude. It creates four transient cases with the same time window. Each result is compared with the first case at 12 V and 0.5 A. You can include passive fields in the same grid.

```json
{
  "plan": {
    "source": "shunt.tsc",
    "analysis": "transient",
    "parameters": {"end_seconds": 0.002},
    "component_axes": {
      "Vs": {"unit": "V", "values": [12, 11]},
      "ILOAD@amplitude": {"unit": "A", "values": [0.5, 0.25]}
    }
  }
}
```

The planner checks every combination, including the edge time at each square wave frequency. Offline preparation creates copies only. Automatic simulation, export collection and baseline comparison require `tina_run_batch` in desktop mode.

This example uses the same `filter.tsc` and keeps the AC analysis settings fixed. The first combination uses the original nominal values. The remaining three combinations are compared with it.

```json
{
  "plan": {
    "source": "filter.tsc",
    "analysis": "ac_transfer",
    "parameters": {"start_hz": 1000, "end_hz": 100000000, "points": 401, "spacing": "logarithmic"},
    "component_axes": {
      "R1": {"unit": "ohm", "values": [10000, 12000]},
      "C1": {"unit": "F", "values": [2.7e-11, 3.3e-11]}
    }
  }
}
```

Use the same plan in any of these modes.

- `tina_plan_batch` checks references, units, values and analysis settings without writing files.
- `tina_prepare_component_sweep` builds all variants offline. Up to eight component axes are supported. References are sorted alphabetically and the last varies fastest. Each copy starts from the same snapshot. A write failure can leave completed copies in the workspace.
- `tina_run_batch` in desktop mode takes the plan and a verified `editor_id`. It creates each variant as needed, verifies its checksum in a classic File → Open dialog and waits for the generated name in the same editor window. It then runs and exports the analysis. Each collected run includes a `schematic` entry with its component changes, source and variant checksums. The JSON report links these to the result file and baseline deltas. The last schematic stays active and prior tabs may remain open. Use `tina_status` to refresh editor IDs.

Preparation and execution are separate operations. Each reads the source again and creates fresh copies. Prepare only when you want files for inspection. For automatic comparison, run the plan directly. A sweep of 16 copies of a 16 MiB source may require 256 MiB for schematics plus space for results.

### Sweep settings

The following plan compares two end times and two integration methods in four transient simulations.

```json
{
  "plan": {
    "analysis": "transient",
    "base": {"start_seconds": 0, "draw_excitation": true},
    "axes": {"end_seconds": [0.001, 0.002], "integration_method": ["euler", "gear"]}
  }
}
```

Each axis accepts explicit values for one field from the parameter examples above. The planner sorts field names alphabetically and takes every combination, with the last field varying fastest. Array order is preserved. Keep fixed fields in `base` separate from the axes. Use `axes` for analysis settings or `component_axes` for schematic values. For a resistor sweep within one DC transfer analysis, use the resistor's selectable TINA input name and specify endpoints in ohms.

### Named batch

Use `runs` for an exact sequence, including mixed analysis types. Give each run a distinct name. Set all options that must be reproducible because TINA can retain settings from previous runs.

```json
{
  "plan": {
    "runs": [
      {"name": "bias", "analysis": "dc_table"},
      {"name": "coarse", "analysis": "ac_transfer",
       "parameters": {"start_hz": 10, "end_hz": 100000, "points": 101, "spacing": "logarithmic"}},
      {"name": "fine", "analysis": "ac_transfer",
       "parameters": {"start_hz": 10, "end_hz": 100000, "points": 501, "spacing": "logarithmic"}}
    ]
  }
}
```

### Execute and collect

Only in desktop mode, add the verified `editor_id` beside `plan` and call `tina_run_batch`. Runs execute serially on one editor under the desktop lock. The tool uses the single-run checks described below. It may accept a new, previously unseen numbered page in a diagram created and exported by the same batch after confirming settings. It never reuses a diagram already open when the batch started. Between runs it can press Close on a DC table it just exported. It leaves the last result open.

Every successful export has a distinct filename and SHA-256 checksum. The response and a new `tina-batch-<random>.json` workspace report contain the plan, collected runs, settings, filenames, checksums and requested comparison page. The report uses version 1. Check `report_filename` or `report_error` in the response. A failed analysis, export or DC table dismissal stops the batch without retries. Inspect `status`, `failure`, `collected` and `skipped` before proceeding. Cancellation can leave raw exports without a report. No previous files are overwritten.

`timeout_seconds` applies to each analysis. The project allows 1,440 seconds per MCP tool call to cover 16 runs with up to 40 seconds for each analysis and 15 seconds each for opening a copy, exporting and intermediate DC table dismissal, plus processing. Other clients may need a longer timeout than their default.

### Compare results offline

Ask the client to call `tina_compare_results` with `analysis` and an ordered `filenames` array from the workspace. Put the baseline first. Verify that all files came from the same analysis and use consistent units. The tool cannot establish provenance from text alone.

- DC tables compare signed values by label, kind and base unit. `delta_value` is the current reading minus the baseline in V or A. The comparison supports up to 4,096 readings per table.
- Plots compare whole-file minima and maxima by trace name, with the x location of each extreme. `delta_min` and `delta_max` subtract the corresponding baseline extremes in the exported units. Check `x_range` and `range_changed` before interpreting them. No interpolation or sample-by-sample subtraction is performed. Headerless tables use column position, indicated by `labels` set to `position`.
- A missing, duplicated or incompatible label marks the run's comparison as `incompatible` and omits deltas. Its export is retained and later runs can proceed.
- Both tools page the metrics of each run with zero-based `offset` and `limit` from 1 to 32, default 10. Use the saved files to request more metrics without running another simulation.

Run `.\.venv\Scripts\python.exe -B -m unittest test_batch -v` for the offline batch checks. They simulate the desktop and write synthetic exports only in temporary directories. Live verification requires checking the report against manual runs on a disposable schematic.

## Experimental Windows analysis and extraction

Only use a trusted, disposable schematic. Add `'--desktop'` to the server argument list and reconnect when ready. Remove the flag and reconnect to disable desktop access. No tool launches TINA. Component sweeps can open generated copies in a running editor. Desktop actions can open dialogs and change focus.

### Run and extract in one call

Open the schematic in the English TINA-TI 9 editor. Check the active tab, settings and filters. Close unrelated prompts. Use `tina_status` to identify the editor. Ask the MCP client to run the following workflow.

> Check tina_status and verify that Demo is the only open schematic editor. Call tina_run_analysis once with its editor_id, analysis set to transient, timeout_seconds set to 30 and limit set to 10. Use TINA's current settings. Report the filename, trace names, sample count and extrema. If it fails, show the error and stop.

| `analysis` | Expected new result | Returned data |
|---|---|---|
| `dc_table` | Voltages/Currents table | Signed readings and counts by kind |
| `dc_sweep` | DC plot | Samples and extrema |
| `ac_transfer` | AC plot | Samples and extrema for the active page |
| `transient` | TR or transient plot | Samples and extrema |

`tina_run_analysis` posts one analysis command. It can press OK once in a recognized settings dialog owned by the editor. The adapter identifies numeric rows by count and vertical order in one aligned column, following the installed `QSMANUAL.PDF`, pages 51, 52 and 55. It identifies switches by their English captions. It reads back requested values before submitting. If the dialog is missing, the layout is unsupported, or readback differs, the tool stops. Changes already made may remain in the dialog. Inspect TINA before continuing. Use the separate tools below if you want to adjust or confirm settings yourself.

The server records visible windows before dispatch. It requires one matching new result in the editor's process and UI thread, with the same identity on two successive checks. Leave the circuit and windows unchanged during the run. A window identity cannot prove which simulation produced its contents. A plot reused in an already visible window is skipped, even if its title changes. Multiple matching results or unexpected prompts can prevent automatic selection.

The response includes `status` set to `extracted`, the editor ID and title, analysis, result ID and title, filename and parsed data. `settings_confirmed` indicates whether the tool submitted a dialog. `applied_parameters` contains the normalized fields verified before submission, or `null` when using existing settings. Check simulation validity separately. Use `offset` and `limit` for the returned page. Retrieve additional pages from the saved file without rerunning the simulation.

`timeout_seconds` controls the post-dispatch wait for a result, from 1 to 40 seconds, default 30. Export has a separate 15-second wait. Allow at least 60 seconds on the MCP client for both waits and processing. Only one desktop action can run at a time per server. Cancellation stops further automation but cannot undo a posted command or stop TINA's solver. After cancellation, timeout or an error, inspect TINA and `tina_status` before retrying. If TINA reused a window, verify its contents and use the separate extraction tool.

### Request and extract separately

1. Open the copy in the English TINA-TI 9 schematic editor. Check the active tab and close modal dialogs.
2. Call `tina_status`. Confirm the intended title and use its current `editor_id`. Keep the selected tab unchanged. Captions cannot distinguish two tabs with identical titles.
3. Call `tina_request_analysis` with that ID and one of `dc_table`, `dc_sweep`, `ac_transfer`, or `transient`. The adapter checks executable path, window identity and enabled menu names before posting one Windows command. The application may display a dialog or change focus.
4. A `queued` reply only confirms dispatch. Inspect the editor before retrying. Confirm settings in TINA and verify the output. If no native menu is available, use the [TI analysis workflow, section 4](https://www.ti.com/lit/ug/sbou052a/sbou052a.pdf#page=7) manually.

**For a DC operating point**, verify the open Voltages/Currents dialog and filters. Call `tina_status` again, find the matching entry in `dc_tables` and pass its `table_id` to `tina_extract_dc_table`. The tool uses the dialog's Save button and returns the readings, title, ID and a new `tina-dc-<random>.txt` filename. Use `tina_read_dc_table` with that filename for further pages. Filters are left unchanged, so absent readings cannot be assumed to be zero. If the table or Save button is unavailable, save a text copy in the workspace manually.

**For a DC sweep, AC or transient plot**, select the desired diagram tab and call `tina_status` again. Match the title under `diagrams` and pass its `diagram_id` to `tina_extract_results`. The response contains `title`, `diagram_id`, `filename` and the same samples and extrema as `tina_read_results`. For further pages call `tina_read_results` on that filename.

The installed TINA 9 help under Diagram Window → File → Export describes text export of the current page. Diagram recognition uses English captions such as `Demo - TR result1` from the installed `QSMANUAL.PDF`, pages 52, 53 and 56. A diagram ID identifies the process, window and caption. It cannot prove the data came from a particular request or detect a change that leaves all three unchanged.

Leave the selected result unchanged during export. The adapter requires a native File → Export menu for plots or one enabled Save button for DC tables, followed by a classic Windows Save dialog owned by that window. It rejects conflicting file types and never approves replacement prompts. Only one export runs per server. The adapter waits up to 15 seconds for the dialog and matching exclusive reads of a fresh file. Timeout, cancellation or an unsupported dialog can leave a dialog or file behind. Inspect TINA before retrying.

Run `.\.venv\Scripts\python.exe -B -m unittest test_simulation -v` for the offline workflow tests. They call the MCP server with private Windows menus, simulated dialogs and synthetic files. The full suite also tests the standalone tools and offline stdio connection. To verify live compatibility later, run each analysis on a disposable example with known settings. Compare a real DC export against the dialog with the same filters, checking labels, row count, signs and units. For plots compare sample count, trace names and extrema against a manual export.

## Trust boundary

Use a private local workspace on C: or D: on Windows. Keep it free of secrets and other writers. The MCP client can read supported files, create new files, and see editor titles in desktop mode. Results may be sent to the model by the client. The server has no telemetry. Files persist until you remove them. Git ignores the workspace contents.

SPICE checks cover basic file structure and reject several external directives. They cannot establish that a deck is safe, syntactically valid, or supported by TINA. Review sources and models before opening them. Use [TI's netlist import instructions](https://www.ti.com/lit/an/slva527/slva527.pdf#page=2) for subcircuits. The server does not convert binary .tsc schematics to SPICE or run a substitute solver.
