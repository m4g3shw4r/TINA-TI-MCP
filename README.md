# TINA-TI MCP

This local [MCP](https://py.sdk.modelcontextprotocol.io/) server helps prepare circuits and read numeric simulation exports. It uses stdio. The client starts it on demand and closes it on disconnect. It never launches TINA, contacts hardware, opens network ports, or edits an existing circuit.

**Default mode is offline.** It reads installed examples and version information from disk. Experimental desktop mode can request an analysis in an open TINA-TI 9 editor and automatically export and read a selected diagram. You still confirm simulation settings and check which result page is active. Live TINA compatibility remains unverified.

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

Listing and results take a zero-based `offset` and a `limit` of 1 to 100, default 25. The catalog scans at most 10,000 entries. Workspace names are plain filenames up to 180 characters. No subdirectories, links or overwrites. Atomic creation requires hard-link support, such as NTFS.

Use one UTF-8 numeric table with 2 to 32 columns and at most 4,096 characters per line. The first column is the independent variable. An optional header carries names and units. Separate values with tabs, commas, semicolons or whitespace. Decimal commas require tabs or semicolons. Whitespace headers must have one token per column. Remove extra titles, engineering suffixes, mixed tables and thousands separators. The first occurrence wins ties. Values retain source units. No unit conversions or interpolation are performed.

## Experimental Windows analysis and extraction

Only use a trusted, disposable schematic. Add `'--desktop'` to the server argument list and reconnect when ready. This registers `tina_request_analysis` and `tina_extract_results`. Remove the flag and reconnect to disable desktop access.

1. Open the copy in the English TINA-TI 9 schematic editor. Check the active tab and close modal dialogs.
2. Call `tina_status`. Confirm the intended title and use its current `editor_id`. Keep the selected tab unchanged. Captions cannot distinguish two tabs with identical titles.
3. Call `tina_request_analysis` with that ID and one of `dc_table`, `dc_sweep`, `ac_transfer`, or `transient`. The adapter checks executable path, window identity and enabled menu names before posting one Windows command. The application may display a dialog or change focus.
4. A `queued` reply only confirms dispatch. Inspect the editor before retrying. Confirm settings in TINA and verify the output. If no native menu is available, use the [TI analysis workflow, section 4](https://www.ti.com/lit/ug/sbou052a/sbou052a.pdf#page=7) manually.

5. For a DC sweep, AC or transient plot, select the desired diagram tab and call `tina_status` again. Match the title under `diagrams` and pass its `diagram_id` to `tina_extract_results`. You can also start here with an existing plot. A DC voltage table has no diagram page and still requires manual inspection.
6. Leave the page and dialog unchanged during export. The response contains `title`, `diagram_id`, `filename` and the same samples and extrema as `tina_read_results`. Use `offset` and `limit` for the first page. For further pages call `tina_read_results` on that filename. Each new extraction creates a separate file.

The installed TINA 9 help under Diagram Window → File → Export describes text export of the current page. Diagram recognition uses English captions such as `Demo - TR result1` from the installed `QSMANUAL.PDF`, pages 52, 53 and 56. A diagram ID identifies the process, window and caption. It cannot prove the data came from a particular request or detect a change that leaves all three unchanged.

The adapter requires a native File → Export menu and a classic Windows Save dialog owned by the diagram. It checks for a text command or a selected `(*.txt)` format. It never approves replacement prompts. Only one export runs per server. The adapter waits up to 15 seconds for the dialog and matching exclusive reads of a new `tina-<random>.txt` file. Timeout, cancellation or an unsupported dialog can leave a dialog or file behind. Inspect TINA before retrying. If needed, export a supported table manually and use `tina_read_results`.

Run `.\.venv\Scripts\python.exe -B -m unittest test_export -v` for the offline extraction tests. They use private Windows menus, simulated dialogs and temporary files. To verify live compatibility later, compare the sample count, trace names and extrema for the same diagram against a manual text export.

## Trust boundary

Use a private local workspace on C: or D: on Windows. Keep it free of secrets and other writers. The MCP client can read supported files, create new files, and see editor titles in desktop mode. Results may be sent to the model by the client. The server has no telemetry. Files persist until you remove them. Git ignores the workspace contents.

SPICE checks cover basic file structure and reject several external directives. They cannot establish that a deck is safe, syntactically valid, or supported by TINA. Review sources and models before opening them. Use [TI's netlist import instructions](https://www.ti.com/lit/an/slva527/slva527.pdf#page=2) for subcircuits. The server does not convert binary .tsc schematics to SPICE or run a substitute solver.
