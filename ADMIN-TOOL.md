# Admin tool: rename data and manage scan targets

A small window program (Python's built-in tkinter, nothing new to install) with two tabs.

## Files

| File | Goes in |
|---|---|
| `admin_tool.bat` | project root, next to `start.bat` (double-click to open the tool) |
| `scanner_testing/admin_tool.py` | your scanner folder (the window) |
| `scanner_testing/data_edit.py` | your scanner folder (the rename logic, no window code) |
| `scanner_testing/tests/test_data_edit.py` | your scanner folder's `tests` |

They are new files; nothing existing is changed. When you promote to `scanner_stable`, copy
`admin_tool.py` and `data_edit.py` there too and change `FOLDER=` at the top of `admin_tool.bat`.

## Open it

Double-click `admin_tool.bat`, or `python admin_tool.py` inside the scanner folder.
It opens the same database the scanner in that folder uses (`XPSV_DB_PATH` in `scanner_settings.env`).
"Open another database..." switches to any other `test_reports.db`.
It is safe to use while the scanner and the web app are running.

## Tab "Rename data"

1. Pick a column (default `test_station`). The list shows every current value and how many reports have it.
2. Click a value (e.g. `Chroma 1`), type the new value (`Chroma 45kV`), press **Preview**.
3. The preview shows how many reports change, examples, and which scan targets get renamed too.
4. **Apply change...** asks once more, makes a full backup, then changes everything in one go.

Options:
- *Replace a piece of text inside values*: e.g. every `program_name` containing `-VN` gets `-VNA` instead.
- *Ignore case and extra spaces*: also catches `chroma 1 ` and `CHROMA 1`.
- *Old value is empty*: fill blank cells, e.g. operator blank -> `Unknown`.
- *Also rename it in Scan targets* (station column only, on by default): without this, the scanner
  would keep saving new reports from that computer under the old name.

Safety:
- Backup first, every time: `backups\test_reports_<date-time>_before-rename.db` next to the database
  ("Open backups folder" button). Each one is a full copy (about 75 MB now), so delete old ones now and then.
- To undo: stop the scanner and web app, then copy the backup over `test_reports.db`
  (and delete `test_reports.db-wal` / `-shm` if they exist).
- Every change is logged in `logs\admin_changes.log` (when, which Windows user, what, how many rows).
- `id`, `file_path` and the date/time columns cannot be edited: ATE ticks and notes in the web app point
  at `id`, and the scanner uses `file_path` to know which files it already has, so changing them would
  break ticks or import duplicates.

## Tab "Scan targets"

Everything `manage_targets.py` does, as buttons: **Add**, **Edit** (double-click a row), **Enable / Disable**,
**Set password**, **Delete**, **Check login** / **Check all** (runs `manage_targets.py check` and shows its output).
Passwords are typed into hidden fields and stored encrypted, exactly like the CLI. Changes apply at the
scanner's next cycle. Editing a station name here offers to rename the reports already stored under the old name.

`manage_targets.py` still works as before.

## Tests

    cd scanner_testing
    python -m pytest tests/test_data_edit.py
