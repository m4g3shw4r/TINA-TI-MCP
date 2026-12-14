# TINA-TI MCP

This local [MCP](https://py.sdk.modelcontextprotocol.io/) server helps prepare circuits and read numeric simulation exports. It uses stdio. The client starts it on demand and closes it on disconnect. It never launches TINA, contacts hardware, opens network ports, or edits an existing circuit.

**Default mode is offline.** It reads installed examples and version information from disk. Experimental desktop mode can run an analysis in an open TINA-TI 9 editor, submit the current settings and return the exported readings in one MCP call. Live TINA compatibility remains unverified.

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
| `tina_create_netlist` | Provide a new .cir `filename` and ASCII SPICE `text` with title, circuit body and final .END. Maximum 64 KiB after CRLF conversion. |
| `tina_read_netlist` | Reads UTF-8 or ASCII .cir, .lib or .mod text up to 64 KiB by `filename`. |
| `tina_read_results` | Reads a .txt, .csv or .tsv `filename` up to 8 MiB. Returns columns, rows, row count and full-table extrema. |
| `tina_read_dc_table` | Reads a saved .txt or .tsv operating point up to 8 MiB. Returns signed readings and counts by kind. |

Listing and results take a zero-based `offset` and a `limit` of 1 to 100, default 25. The catalog scans at most 10,000 entries. Workspace names are plain filenames up to 180 characters. No subdirectories, links or overwrites. Atomic creation requires hard-link support, such as NTFS.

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

## Experimental Windows analysis and extraction

Only use a trusted, disposable schematic. Add `'--desktop'` to the server argument list and reconnect when ready. Remove the flag and reconnect to disable desktop access. No tool launches TINA or opens a circuit. Desktop actions can open dialogs and change focus.

### Run and extract in one call

Open the schematic in the English TINA-TI 9 editor. Check the active tab, settings and filters. Close unrelated prompts. Use `tina_status` to identify the editor. Ask the MCP client to run the following workflow.

> Check tina_status and verify that Demo is the only open schematic editor. Call tina_run_analysis once with its editor_id, analysis set to transient, timeout_seconds set to 30 and limit set to 10. Use TINA's current settings. Report the filename, trace names, sample count and extrema. If it fails, show the error and stop.

| `analysis` | Expected new result | Returned data |
|---|---|---|
| `dc_table` | Voltages/Currents table | Signed readings and counts by kind |
| `dc_sweep` | DC plot | Samples and extrema |
| `ac_transfer` | AC plot | Samples and extrema for the active page |
| `transient` | TR or transient plot | Samples and extrema |

`tina_run_analysis` posts one analysis command. It can press OK once in a recognized settings dialog owned by the editor. The dialog captions follow the installed `QSMANUAL.PDF`, pages 51, 52 and 55. The tool leaves all values as configured. Use the separate tools below if you want to adjust or confirm settings yourself.

The server records visible windows before dispatch. It requires one matching new result in the editor's process and UI thread, with the same identity on two successive checks. Leave the circuit and windows unchanged during the run. A window identity cannot prove which simulation produced its contents. A plot reused in an already visible window is skipped, even if its title changes. Multiple matching results or unexpected prompts can prevent automatic selection.

The response includes `status` set to `extracted`, the editor ID and title, analysis, result ID and title, filename and parsed data. `settings_confirmed` indicates whether the tool submitted a dialog. Check simulation validity separately. Use `offset` and `limit` for the returned page. Retrieve additional pages from the saved file without rerunning the simulation.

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
