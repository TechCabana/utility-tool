# tests/test_protection_column.py
# Card yKqZkEXM, the screen half: the Backup page shows ONE protection status and
# its reason for every job, as a chip under the job's name, apart from the unchanged
# "Status" (what the last run did). It is not a column of its own: that made the table
# wider than the minimum window (tests/test_ui_jobs_width.py). The words and rules are
# tested in test_status.py; this file checks they reach the widget: the chip's place,
# its text, its existing style name, the reason as tooltip AND accessible description,
# that the Status cell is untouched, and that a rebuild re-judges against the tab's
# own clock.
#
# Offscreen Qt, the tab's own `refresh_backup` (no worker thread is started), a
# jobs file in a temp folder, and the tab's `now()` pinned to a fixed moment.
import os
from datetime import datetime, timedelta, timezone

import pytest

from utils import backup_utils, jobs_store, status

UTC = timezone.utc
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
H, D = timedelta(hours=1), timedelta(days=1)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """The jobs file in a temp folder, and UTC as the machine's zone."""
    monkeypatch.setattr(jobs_store, "JOBS_FILE", str(tmp_path / "backup_jobs.json"))
    monkeypatch.setattr(status, "_LOCAL_TZ", UTC)


@pytest.fixture
def qt_app():
    """An offscreen QApplication; no QSettings is constructed by these tests."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6 import QtWidgets
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def stamp(age):
    """`age` before NOW as the `finished_utc` text."""
    return (NOW - age).strftime(jobs_store.FINISHED_UTC_FORMAT)


def saved_job(name, age=None, **fields):
    """Save a job that last finished `age` before NOW (None: never run) and return it."""
    job = backup_utils.new_job(name, "S", "T", schedule=fields.pop("schedule", "daily"))
    if age is not None:
        job.update(last_run=(NOW - age).strftime("%Y-%m-%dT%H:%M:%S"), last_result="ok",
                   last_finished_utc=stamp(age))
    job.update(fields)
    backup_utils.save_job(job)
    return job


KEEP = []


def tab_with(qt_app, *jobs, now=NOW, versions=None):
    """A Backup tab that loaded the saved jobs, pinned to `now`."""
    from tabs import backup_tab
    tab = backup_tab.BackupTab()
    tab.now = lambda: now
    tab._versions.update(versions or {})
    tab.refresh_backup()
    KEEP.append(tab)          # a tab nobody references is deleted with its rows
    return tab


def row_of(tab, job):
    """The live JobRow of `job` (read from the layout: a replaced row lingers as a child)."""
    from tabs import backup_tab
    rows = [tab.jobs_layout.itemAt(i).widget() for i in range(tab.jobs_layout.count())]
    found = [r for r in rows if isinstance(r, backup_tab.JobRow) and r.job["id"] == job["id"]]
    assert len(found) == 1
    return found[0]


def chip_and_status(row):
    """(the Protection chip, the last-run Status cell) of a row."""
    from PySide6 import QtWidgets
    labels = row.findChildren(QtWidgets.QLabel)
    chips = [l for l in labels if l.property("chip") == "protection"]
    cells = [l for l in labels if l.property("chip") != "protection"
             and (l.objectName().startswith("Status") or l.text() in ("Never run", "Cancelled"))]
    assert len(chips) == 1 and len(cells) == 1, ([l.text() for l in chips], [l.text() for l in cells])
    return chips[0], cells[0]


def test_the_chip_sits_under_the_job_name_and_is_not_a_column(qt_app):
    from tabs import backup_tab
    names = [column[0] for column in backup_tab.JOB_COLUMNS]
    assert names == ["Job", "Schedule", "Status", "Last run"]
    job = saved_job("Where", 2 * H)
    chip, cell = chip_and_status(row_of(tab_with(qt_app, job), job))
    job_cell = chip.parentWidget().layout()
    assert job_cell.itemAt(0).widget().full_text() == "Where"      # the name ...
    assert job_cell.indexOf(chip) == 1                             # ... then the chip
    assert cell.parentWidget() is not chip.parentWidget()
    assert chip.accessibleName() == "Where: Protected"


def test_a_protected_job_shows_a_green_chip_with_its_reason_on_hover(qt_app):
    job = saved_job("P", 2 * H)
    chip, cell = chip_and_status(row_of(tab_with(qt_app, job), job))
    assert (chip.text(), chip.objectName()) == ("Protected", "StatusOk")
    assert chip.toolTip() == chip.accessibleDescription() == "Last backup 2 hours ago, checked."
    assert (cell.text(), cell.objectName()) == ("OK", "StatusOk")


def test_a_daily_job_last_run_ten_days_ago_shows_overdue_while_its_status_cell_still_says_ok(qt_app):
    """The audit's finding: this used to be a plain green OK."""
    job = saved_job("O", 10 * D)
    chip, cell = chip_and_status(row_of(tab_with(qt_app, job), job))
    assert (chip.text(), chip.objectName()) == ("Overdue", "StatusWarn")
    assert "Overdue by 9 days" in chip.toolTip() and chip.toolTip() == chip.accessibleDescription()
    assert (cell.text(), cell.objectName()) == ("OK", "StatusOk")        # the last run did succeed


def test_a_failed_job_shows_a_red_chip_and_the_reason(qt_app):
    job = saved_job("F", 3 * H, last_result="failed: Backup failed: The backup drive is full (failed on a.txt). "
                                            "Nothing was saved.", last_cause="no_space")
    chip, cell = chip_and_status(row_of(tab_with(qt_app, job), job))
    assert (chip.text(), chip.objectName()) == ("Failed", "StatusError")
    assert "The backup drive is full (failed on a.txt)." in chip.toolTip()
    assert (cell.text(), cell.objectName()) == ("Failed", "StatusError")


def test_a_job_waiting_for_its_drive_shows_an_amber_chip_not_a_red_one(qt_app):
    job = saved_job("W", 3 * H, last_result="failed: The target drive is not available, so nothing was "
                                            "backed up: E:", last_cause="target_unavailable")
    chip, cell = chip_and_status(row_of(tab_with(qt_app, job), job))
    assert (chip.text(), chip.objectName()) == ("Waiting for drive", "StatusWarn")
    assert chip.toolTip().startswith("Waiting for the backup drive to be connected.")
    assert cell.objectName() == "StatusError" and cell.text() == "Failed"   # the last run did fail


def test_a_never_run_job_shows_a_neutral_chip(qt_app):
    job = saved_job("N")
    chip, cell = chip_and_status(row_of(tab_with(qt_app, job), job))
    assert (chip.text(), chip.objectName(), chip.toolTip()) == ("Never run", "Hint", "Never run yet.")
    assert cell.text() == "Never run"


def test_a_manual_job_shows_how_old_its_backup_is_and_is_not_green(qt_app):
    job = saved_job("M", 30 * D, schedule="manual")
    chip, _cell = chip_and_status(row_of(tab_with(qt_app, job), job))
    assert (chip.text(), chip.objectName()) == ("Protected", "Hint")
    assert chip.toolTip() == "Last backup about 4 weeks ago (manual backups are run by you)."


def test_a_backup_the_worker_found_unverified_shows_not_verified(qt_app):
    job = saved_job("U", 1 * H)
    summary = {"type": "end", "verify": "off", "verified": False, "finished_utc": stamp(1 * H)}
    tab = tab_with(qt_app, job, versions={job["id"]: [("20261205-110000", summary)]})
    chip, _cell = chip_and_status(row_of(tab, job))
    assert (chip.text(), chip.objectName()) == ("Not verified", "StatusWarn")
    assert "turned off" in chip.toolTip()


def test_every_job_gets_a_chip_and_the_same_rebuild_re_judges_it_at_the_tabs_clock(qt_app):
    """One live tab, judged twice: the same job goes from Protected to Overdue when only the
    tab's `now()` moves (a fresh render would be right either way and could not show this)."""
    jobs = [saved_job("A", 2 * H), saved_job("B", 3 * D), saved_job("C"), saved_job("D", 1 * H, schedule="manual")]
    tab = tab_with(qt_app, *jobs)
    assert [chip_and_status(row_of(tab, j))[0].text() for j in jobs] == [
        "Protected", "Overdue", "Never run", "Protected"]
    tab.now = lambda: NOW + 10 * D
    tab.refresh_backup()
    assert [chip_and_status(row_of(tab, j))[0].text() for j in jobs] == [
        "Overdue", "Overdue", "Never run", "Protected"]
    assert row_of(tab, jobs[0]).protection.state == "overdue"


def test_a_row_built_without_a_status_derives_one_from_its_own_record(qt_app):
    from tabs import backup_tab
    row = backup_tab.JobRow(saved_job("X"))
    chip, _cell = chip_and_status(row)
    assert chip.text() == "Never run" and row.protection.state == "never_run"
