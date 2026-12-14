import sqlite3

import pytest

import data_edit
from data_edit import MODE_CONTAINS, EditError, RenamePlan
from database import DatabaseManager


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "reports.db"
    DatabaseManager(path)
    con = sqlite3.connect(path)
    rows = [("Chroma 1", "PASS", "a"), ("Chroma 1", "FAIL", "b"), ("chroma 1 ", "PASS", "c"),
            ("Chroma 2", "PASS", "d"), (None, "PASS", "e"), ("", "PASS", "f")]
    con.executemany("INSERT INTO test_reports (test_station, result, file_path) VALUES (?, ?, ?)", rows)
    con.executemany("INSERT INTO network_targets (path, test_station) VALUES (?, ?)",
                    [(r"\\1.1.1.1\R", "Chroma 1"), (r"\\2.2.2.2\R", "Chroma 2"), (r"\\3.3.3.3\R", None)])
    con.commit()
    con.close()
    return path


def stations(path):
    con = sqlite3.connect(path)
    try:
        return ([r[0] for r in con.execute("SELECT test_station FROM test_reports ORDER BY id")],
                [r[0] for r in con.execute("SELECT test_station FROM network_targets ORDER BY id")])
    finally:
        con.close()


def test_locked_columns_are_not_editable(db):
    cols = data_edit.editable_columns(db)
    assert "test_station" in cols and "file_path" not in cols and "id" not in cols
    with pytest.raises(EditError):
        data_edit.preview(db, RenamePlan("file_path", "a", "z"))
    with pytest.raises(EditError):
        data_edit.distinct_values(db, "test_station; DROP TABLE test_reports")


def test_exact_preview_then_apply_renames_reports_and_targets(db, tmp_path):
    plan = RenamePlan("test_station", "Chroma 1", "Chroma 45kV")
    p = data_edit.preview(db, plan)
    assert p.rows == 2
    assert [s[1:] for s in p.samples] == [("Chroma 1", "Chroma 45kV")] * 2
    assert p.targets == [(r"\\1.1.1.1\R", "Chroma 1", "Chroma 45kV")]

    log = tmp_path / "logs" / "admin_changes.log"
    r = data_edit.apply(db, plan, backup_dir=tmp_path / "bk", log_path=log)
    assert (r.rows, r.targets) == (2, 1)
    reports, targets = stations(db)
    assert reports == ["Chroma 45kV", "Chroma 45kV", "chroma 1 ", "Chroma 2", None, ""]
    assert targets == ["Chroma 45kV", "Chroma 2", None]
    # the backup still has the old data
    assert stations(r.backup_path)[0][:2] == ["Chroma 1", "Chroma 1"]
    assert "Chroma 45kV" in log.read_text(encoding="utf-8")


def test_ids_never_change(db, tmp_path):
    con = sqlite3.connect(db)
    before = con.execute("SELECT id, file_path FROM test_reports ORDER BY id").fetchall()
    con.close()
    data_edit.apply(db, RenamePlan("test_station", "Chroma 1", "X"), backup_dir=tmp_path / "bk")
    con = sqlite3.connect(db)
    assert con.execute("SELECT id, file_path FROM test_reports ORDER BY id").fetchall() == before
    con.close()


def test_ignore_case_and_spaces(db, tmp_path):
    plan = RenamePlan("test_station", "CHROMA 1", "Chroma 1", ignore_case=True)
    assert data_edit.preview(db, plan).rows == 1   # only the odd spelling; exact ones already match
    data_edit.apply(db, plan, make_backup=False, rename_targets=False)
    assert stations(db)[0][:3] == ["Chroma 1"] * 3


def test_targets_can_be_left_alone(db):
    data_edit.apply(db, RenamePlan("test_station", "Chroma 1", "New"), rename_targets=False, make_backup=False)
    assert stations(db)[1] == ["Chroma 1", "Chroma 2", None]


def test_targets_only_renamed_for_station_column(db):
    p = data_edit.preview(db, RenamePlan("result", "FAIL", "FAILED"))
    assert p.rows == 1 and p.targets == []


def test_empty_cells(db):
    plan = RenamePlan("test_station", None, "Unknown")
    assert data_edit.preview(db, plan).rows == 2
    data_edit.apply(db, plan, make_backup=False)
    assert stations(db)[0][4:] == ["Unknown", "Unknown"]
    assert stations(db)[1][2] is None    # a target without a station name keeps using its IP


def test_contains_mode(db):
    plan = RenamePlan("test_station", "Chroma", "CHR", mode=MODE_CONTAINS)
    p = data_edit.preview(db, plan)
    assert p.rows == 3   # case-sensitive: "chroma 1 " is not matched
    data_edit.apply(db, plan, make_backup=False)
    assert stations(db) == (["CHR 1", "CHR 1", "chroma 1 ", "CHR 2", None, ""], ["CHR 1", "CHR 2", None])


def test_merge_is_reported(db):
    p = data_edit.preview(db, RenamePlan("test_station", "Chroma 1", "Chroma 2"))
    assert p.rows == 2 and p.rows_already_new == 1


@pytest.mark.parametrize("plan", [
    RenamePlan("test_station", "Chroma 1", ""),
    RenamePlan("test_station", "Chroma 1", "Chroma 1"),
    RenamePlan("test_station", "", "x", mode=MODE_CONTAINS),
])
def test_bad_plans_are_refused(db, plan):
    with pytest.raises(EditError):
        data_edit.preview(db, plan)


def test_rename_target_path_keeps_password(db):
    con = sqlite3.connect(db)
    con.execute("UPDATE network_targets SET password = 'dpapi:v1:xx' WHERE id = 1")
    con.commit()
    con.close()
    data_edit.rename_target_path(db, r"\\1.1.1.1\R", r"\\9.9.9.9\R")
    con = sqlite3.connect(db)
    assert con.execute("SELECT path, password FROM network_targets WHERE id = 1").fetchone() == \
        (r"\\9.9.9.9\R", "dpapi:v1:xx")
    con.close()
    with pytest.raises(EditError):
        data_edit.rename_target_path(db, r"\\9.9.9.9\R", r"\\2.2.2.2\R")


def test_distinct_values_search(db):
    values = dict(data_edit.distinct_values(db, "test_station", "chroma 1"))
    assert values == {"Chroma 1": 2, "chroma 1 ": 1}
