# tests/test_ui_jobs_width.py
# The jobs table must fit the app's minimum window (940x620). The Backup page's
# horizontal scrollbar is switched off, so anything wider than the viewport is not
# scrolled to, it is simply cut off: "Add job", the delete icons, the last-run time.
# A fifth "Protection" column did exactly that (the content needed more than the
# viewport had). This boots the real window at 940x620 with jobs in the widest
# states, in both themes, and checks the real geometry.
import os
from datetime import datetime, timedelta, timezone

from ui_harness import require_qapp, ui  # noqa: F401

APP = require_qapp()

from PySide6 import QtCore, QtWidgets  # noqa: E402

from tabs import backup_tab  # noqa: E402
from utils import backup_utils, jobs_store  # noqa: E402
from utils.fs_utils import short_when  # noqa: E402
from widgets.common import ElidedLabel  # noqa: E402

LONG_NAME = "Family photos and the very long name of the archive folder " * 2


def write_jobs(tmp_path):
    """Jobs in the states with the widest cells, saved to the test's jobs file."""
    source, target = tmp_path / "src", tmp_path / "dst"
    source.mkdir()
    target.mkdir()
    now = datetime.now(timezone.utc)
    ran = datetime.now() - timedelta(hours=2)

    def add(name, schedule="daily", age=timedelta(hours=2), **fields):
        job = backup_utils.new_job(name, str(source), str(target), schedule=schedule)
        job.update(last_run=ran.strftime("%Y-%m-%dT%H:%M:%S"), last_result="ok",
                   last_finished_utc=(now - age).strftime(jobs_store.FINISHED_UTC_FORMAT))
        job.update(fields)
        backup_utils.save_job(job)

    held = {"last_pruning_held": True, "last_baseline_files": 123456, "last_files": 12}
    add(LONG_NAME, last_skipped=1, last_changed=1, last_links=2, **held)
    add("W" * 60, schedule="weekly", last_result="failed: The drive is full.",
        last_cause="no_space", **held)
    add("Overdue docs", age=timedelta(days=10))
    add("USB stick", last_result="failed: The target drive is not available.",
        last_cause="target_unavailable")
    add("Interrupted one", last_result=backup_utils.INTERRUPTED_PREFIX + " it never finished")
    add("Stopped", last_result="cancelled")
    add("Never", schedule="manual", last_run="", last_result="", last_finished_utc="")
    add("Last year", last_run="2020-09-30T08:49:00")


def job_rows(tab) -> list:
    """The live job rows (the layout also holds the dividers between them)."""
    rows = [tab.jobs_layout.itemAt(i).widget() for i in range(tab.jobs_layout.count())]
    return [r for r in rows if isinstance(r, backup_tab.JobRow)]


def page_scroll(tab):
    """The Backup page's one scroll area."""
    return [s for s in tab.findChildren(QtWidgets.QScrollArea)
            if s.accessibleName() == "Backup content"][0]


def clipped(widget) -> str:
    """Why the text of `widget` does not fit it, or "" if it does."""
    if isinstance(widget, ElidedLabel):
        return ""    # elides by design: names and paths, full text in the tooltip
    if isinstance(widget, QtWidgets.QLabel) and widget.wordWrap():
        metrics = widget.fontMetrics()
        word = max(widget.text().split(), key=metrics.horizontalAdvance, default="")
        if widget.width() < metrics.horizontalAdvance(word):
            return f"{word!r} is wider than its {widget.width()} px"
        if widget.height() < widget.heightForWidth(widget.width()):
            return f"needs {widget.heightForWidth(widget.width())} px of height, has {widget.height()}"
        return ""
    if widget.width() < widget.sizeHint().width():
        return f"needs {widget.sizeHint().width()} px, has {widget.width()}"
    return ""


def problems(tab) -> list:
    """Everything on the jobs table that does not fit the page's viewport."""
    scroll = page_scroll(tab)
    viewport = scroll.viewport()
    found = []
    needed = scroll.widget().minimumSizeHint().width()
    if needed > viewport.width():
        found.append(f"content needs {needed} px, the viewport has {viewport.width()}")

    rows = job_rows(tab)
    assert len(rows) == 8
    watched = [("Add job", tab.job_add_btn)]
    watched += [("header " + l.text(), l) for l in tab.job_header.findChildren(QtWidgets.QLabel)
                if l.text()]
    for row in rows:
        name = row.job["name"][:12]
        buttons = row.findChildren(QtWidgets.QPushButton)
        icons = [b for b in buttons if b is not row.release_btn]
        assert len(icons) == 3
        last = [l for l in row.findChildren(QtWidgets.QLabel)
                if l.text() == short_when(row.job.get("last_run", ""))]
        assert len(last) == 1, (name, "the last-run label is missing or its text was changed")
        labels = row.findChildren(QtWidgets.QLabel)
        watched += [(f"{name}: {w.accessibleName() or w.text()}", w) for w in buttons + labels]
    for what, widget in watched:
        left = widget.mapTo(viewport, QtCore.QPoint(0, 0)).x()
        if left < 0 or left + widget.width() > viewport.width():
            found.append(f"{what}: spans {left}..{left + widget.width()} of {viewport.width()}")
        reason = clipped(widget)
        if reason:
            found.append(f"{what}: {reason}")
    return found


def laid_out(tab, turns=5):
    """A condition for `ui.until`: every row is shown, the scrolled page has been
    given the size its content asks for, and no geometry in the table has moved for
    `turns` loop turns. A rebuilt or restyled table is shown and laid out over
    several turns, so counting yields is a race."""
    seen = []

    def settled():
        rows = job_rows(tab)
        now = [(w.width(), w.height(), w.x(), w.y()) for r in rows
               for w in [r] + r.findChildren(QtWidgets.QWidget)]
        page = page_scroll(tab).widget()
        needed = page.minimumSizeHint()
        ready = (all(r.isVisible() for r in rows)
                 and page.width() >= needed.width() and page.height() >= needed.height())
        seen.append(now if ready else None)
        return ready and len(seen) >= turns and all(g == now for g in seen[-turns:])
    return settled


def test_the_jobs_table_fits_the_minimum_window_in_both_themes(ui, tmp_path, monkeypatch):
    write_jobs(tmp_path)

    def scenario(ui):
        window = ui.window
        window.resize(940, 620)
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        assert (window.width(), window.height()) == (940, 620)    # the resize really took
        held = [r for r in tab.findChildren(backup_tab.JobRow) if r.release_btn is not None]
        assert held, "no row has the pruning-hold line"
        for theme in ("dark", "light"):
            combo = window.settings_tab.theme_combo
            combo.setCurrentIndex(combo.findData(theme))
            yield ui.until(laid_out(tab), f"the {theme} table's layout")
            assert problems(tab) == [], theme

        # Positive control: the same check must see a table that is too wide, made
        # the way the real fault was made, by columns that need more than the window.
        wider = (("Job", 5, 400),) + backup_tab.JOB_COLUMNS[1:]
        monkeypatch.setattr(backup_tab, "JOB_COLUMNS", wider)
        tab.refresh_backup()
        yield ui.until(laid_out(tab), "the rebuilt rows' layout")
        seen = problems(tab)
        assert any("content needs" in p for p in seen) and any("spans" in p for p in seen), seen
    ui.run(scenario)
