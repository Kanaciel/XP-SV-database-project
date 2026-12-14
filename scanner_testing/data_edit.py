"""Bulk edits of stored report data, used by admin_tool.py (no GUI code here).

Main job: rename a value everywhere without rescanning, e.g. change every
report whose test_station is "Chroma 1" to "Chroma 45kV". Every change:
  1. can be previewed first (how many rows, a few before -> after examples),
  2. makes a full backup copy of the database before writing,
  3. runs in one transaction (all rows change, or none do),
  4. is written to logs/admin_changes.log.

Row ids never change, so ATE ticks and notes in the web app stay attached.
"""
import datetime
import getpass
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

# Columns that must not be bulk-edited:
#   id          - the web app's ATE ticks and notes point at it
#   file_path   - the scanner's "already stored" key; changing it makes the
#                 scanner import the same files again as duplicates
#   test_datetime / test_datetime_iso / file_modification_time - raw/derived
#                 timestamps; edit them and they no longer agree
LOCKED_COLUMNS = {"id", "file_path", "test_datetime", "test_datetime_iso",
                  "file_modification_time"}

MODE_EXACT = "exact"        # the whole value equals the old text
MODE_CONTAINS = "contains"  # replace the old text wherever it appears inside the value

EMPTY = None  # pass as old value to match empty cells (NULL or '')


@dataclass
class RenamePlan:
    column: str
    old: Optional[str]           # None = empty cells
    new: str
    mode: str = MODE_EXACT
    ignore_case: bool = False    # exact mode only: "chroma 1 " matches "Chroma 1"

    def describe(self) -> str:
        old = "(empty)" if self.old is None else repr(self.old)
        how = "contains" if self.mode == MODE_CONTAINS else "equals"
        case = ", ignoring case/spaces" if self.ignore_case and self.mode == MODE_EXACT else ""
        return f"{self.column}: {how} {old}{case} -> {self.new!r}"


@dataclass
class Preview:
    rows: int                                    # report rows that would change
    samples: List[Tuple[int, Optional[str], Optional[str]]] = field(default_factory=list)
    rows_already_new: int = 0                    # rows that already hold the new value
    targets: List[Tuple[str, str, str]] = field(default_factory=list)  # (path, before, after)


@dataclass
class Result:
    rows: int
    targets: int
    backup_path: Optional[Path]


class EditError(ValueError):
    """A plan that cannot be applied; the message is meant for the user."""


def _connect(db_path, readonly=False) -> sqlite3.Connection:
    if readonly:
        con = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    else:
        con = sqlite3.connect(str(db_path), timeout=30)
    return con


def editable_columns(db_path) -> List[str]:
    with closing(_connect(db_path, readonly=True)) as con:
        cols = [r[1] for r in con.execute("PRAGMA table_info(test_reports)")]
    return [c for c in cols if c not in LOCKED_COLUMNS]


def distinct_values(db_path, column: str, search: str = "", limit: int = 1000):
    """[(value, count)] most common first. search filters by 'contains', any case."""
    _check_column(db_path, column)
    sql = f"SELECT {column}, COUNT(*) FROM test_reports"
    params: list = []
    if search:
        sql += f" WHERE instr(lower({column}), lower(?)) > 0"
        params.append(search)
    sql += f" GROUP BY {column} ORDER BY COUNT(*) DESC, {column} LIMIT ?"
    params.append(limit)
    with closing(_connect(db_path, readonly=True)) as con:
        return con.execute(sql, params).fetchall()


def _check_column(db_path, column: str) -> None:
    # Column names go into SQL text, so only ever accept real, unlocked ones.
    if column not in editable_columns(db_path):
        raise EditError(f"Column {column!r} cannot be edited.")


def _validate(db_path, plan: RenamePlan) -> RenamePlan:
    _check_column(db_path, plan.column)
    if plan.mode not in (MODE_EXACT, MODE_CONTAINS):
        raise EditError(f"Unknown mode {plan.mode!r}.")
    new = (plan.new or "").strip()
    if plan.mode == MODE_CONTAINS:
        if not plan.old:
            raise EditError("Type the text to find.")
        if plan.old == plan.new:
            raise EditError("The new text is the same as the old text.")
        return RenamePlan(plan.column, plan.old, plan.new, MODE_CONTAINS, False)
    if not new:
        raise EditError("Type the new value.")
    if plan.old is not None and plan.old == new and not plan.ignore_case:
        raise EditError("The new value is the same as the old value.")
    return RenamePlan(plan.column, plan.old, new, MODE_EXACT, plan.ignore_case)


def _match(column: str, plan: RenamePlan) -> Tuple[str, list]:
    """WHERE clause that selects the cells this plan changes."""
    if plan.mode == MODE_CONTAINS:
        return f"instr({column}, ?) > 0", [plan.old]
    if plan.old is None:
        return f"({column} IS NULL OR TRIM({column}) = '')", []
    if plan.ignore_case:
        # also skip rows that are already exactly the new value
        return (f"lower(trim({column})) = lower(trim(?)) AND {column} IS NOT ?",
                [plan.old, plan.new])
    return f"{column} = ?", [plan.old]


def _new_value(column: str, plan: RenamePlan) -> Tuple[str, list]:
    if plan.mode == MODE_CONTAINS:
        return f"replace({column}, ?, ?)", [plan.old, plan.new]
    return "?", [plan.new]


def _rename_targets_applies(plan: RenamePlan) -> bool:
    # A target with no station name means "use the computer's IP"; never
    # turn that into a fixed name just because blank report cells are renamed.
    return plan.column == "test_station" and plan.old is not None


def preview(db_path, plan: RenamePlan, sample_size: int = 15) -> Preview:
    plan = _validate(db_path, plan)
    where, wparams = _match(plan.column, plan)
    expr, eparams = _new_value(plan.column, plan)
    with closing(_connect(db_path, readonly=True)) as con:
        rows = con.execute(f"SELECT COUNT(*) FROM test_reports WHERE {where}", wparams).fetchone()[0]
        samples = con.execute(
            f"SELECT id, {plan.column}, {expr} FROM test_reports WHERE {where} ORDER BY id LIMIT ?",
            eparams + wparams + [sample_size]).fetchall()
        already = 0
        if plan.mode == MODE_EXACT:
            already = con.execute(f"SELECT COUNT(*) FROM test_reports WHERE {plan.column} = ?",
                                  [plan.new]).fetchone()[0]
        targets = []
        if _rename_targets_applies(plan):
            t_where, t_wp = _match("test_station", plan)
            t_expr, t_ep = _new_value("test_station", plan)
            targets = con.execute(
                f"SELECT path, test_station, {t_expr} FROM network_targets WHERE {t_where} ORDER BY id",
                t_ep + t_wp).fetchall()
    return Preview(rows, samples, already, targets)


def backup_database(db_path, backup_dir=None, reason: str = "backup") -> Path:
    """Full, consistent copy of the database (safe while the scanner and web
    app are running). Returns the backup file's path."""
    db_path = Path(db_path)
    backup_dir = Path(backup_dir) if backup_dir else db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    needed = db_path.stat().st_size + 10 * 1024 * 1024
    if shutil.disk_usage(backup_dir).free < needed:
        raise EditError(f"Not enough free disk space in {backup_dir} for a backup "
                        f"(needs about {needed // (1024 * 1024)} MB). Nothing was changed.")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"{db_path.stem}_{stamp}_{reason}.db"
    n = 1
    while target.exists():
        n += 1
        target = backup_dir / f"{db_path.stem}_{stamp}_{reason}_{n}.db"
    with closing(_connect(db_path, readonly=True)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    return target


def apply(db_path, plan: RenamePlan, rename_targets: bool = True,
          make_backup: bool = True, backup_dir=None, log_path=None) -> Result:
    """Apply the plan. rename_targets: for test_station, also rename the
    station of matching scan targets, so future scans use the new name."""
    plan = _validate(db_path, plan)
    backup = backup_database(db_path, backup_dir, "before-rename") if make_backup else None

    where, wparams = _match(plan.column, plan)
    expr, eparams = _new_value(plan.column, plan)
    with closing(_connect(db_path)) as con:
        with con:  # one transaction
            rows = con.execute(f"UPDATE test_reports SET {plan.column} = {expr} WHERE {where}",
                               eparams + wparams).rowcount
            targets = 0
            if rename_targets and _rename_targets_applies(plan):
                t_where, t_wp = _match("test_station", plan)
                t_expr, t_ep = _new_value("test_station", plan)
                targets = con.execute(
                    f"UPDATE network_targets SET test_station = {t_expr} WHERE {t_where}",
                    t_ep + t_wp).rowcount
    write_log(log_path, f"RENAME {plan.describe()} | {rows} report rows, {targets} targets"
                        f" | db {db_path} | backup {backup or 'none'}")
    return Result(rows, targets, backup)


def rename_target_path(db_path, old_path: str, new_path: str) -> None:
    """Change a scan target's folder path, keeping its other settings and password."""
    new_path = new_path.strip()
    if not new_path:
        raise EditError("The path cannot be empty.")
    with closing(_connect(db_path)) as con:
        with con:
            if con.execute("SELECT 1 FROM network_targets WHERE path = ?", (new_path,)).fetchone():
                raise EditError(f"There is already a target with path {new_path}.")
            if con.execute("UPDATE network_targets SET path = ? WHERE path = ?",
                           (new_path, old_path)).rowcount == 0:
                raise EditError(f"No target with path {old_path}.")


def write_log(log_path, message: str) -> None:
    if not log_path:
        return
    try:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        try:
            user = getpass.getuser()
        except Exception:
            user = "?"
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"{stamp}  {user}@{os.environ.get('COMPUTERNAME', '')}  {message}\n")
    except OSError:
        pass  # a log problem must never undo or block a finished change
