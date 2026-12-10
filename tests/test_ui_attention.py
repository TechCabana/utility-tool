# tests/test_ui_attention.py
# Card QEKju5pw, part 2 through the REAL app (the `ui` fixture of tests/ui_harness.py): the
# banner across the top of the window. What it proves, each with a positive control on the
# same live widget:
#   * booting with a failed job shows the banner naming it and carrying the status reason;
#     a healthy profile shows none; overdue (clock pinned), interrupted and several-job
#     banners read as designed; waiting-for-drive, never-run, cancelled and not-verified-only
#     profiles show none
#   * it follows the window to every page, has no close or dismiss control, and goes by
#     itself when the condition clears: a real run on the real worker thread, a removal, an
#     edit, the timer path
#   * "Back up now" runs the affected job through the Backup tab's own path (the version
#     appears, the page switches) and runs several one after another, never two at once,
#     retried when an operation is running; it is disabled while an operation runs
#   * a manual run from the GUI raises no notification
#   * keyboard, accessible text, both themes (pixels), 940 px wrapping, hostile names
# NO notification is ever raised: conftest.py sets the kill switch and the process seam fails.
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from ui_harness import require_qapp, ui  # noqa: F401

APP = require_qapp()

from PySide6 import QtCore, QtGui, QtTest, QtWidgets  # noqa: E402

import main  # noqa: E402
from styles import tokens  # noqa: E402
from tabs import backup_tab  # noqa: E402
from test_ui_smoke import pick_theme  # noqa: E402
from utils import attention, backup_utils, notify, status, versions  # noqa: E402
from utils.jobs_store import FINISHED_UTC_FORMAT  # noqa: E402
from widgets.attention_banner import BUSY_TIP, AttentionBanner  # noqa: E402

UTC = timezone.utc
PINNED = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
D = timedelta(days=1)
FAILED_TEXT = "failed: Backup failed: The drive is full. Nothing was pruned."


# --- building a profile ---------------------------------------------------------------------

def make_job(name, schedule="manual", result=FAILED_TEXT, cause="no_space", age=2 * timedelta(hours=1),
             now=PINNED, **fields):
    """A job record as the jobs file holds it; its last good backup is `age` before `now`."""
    job = backup_utils.new_job(name, "S", "T", schedule=schedule)
    job.update(last_run="2026-12-05T10:00:00", last_result=result, last_cause=cause,
               last_finished_utc=(now - age).strftime(FINISHED_UTC_FORMAT), last_precheck={"problems": 0})
    job.update(fields)
    return job


def real_job(tmp_path, name, **fields):
    """A job over a real 2-file source and an empty target, currently reading as Failed."""
    base = tmp_path / name
    source, target = base / "src", base / "dst"
    source.mkdir(parents=True)
    target.mkdir()
    (source / "a.txt").write_text(f"alpha {name}", encoding="utf-8")
    (source / "b.bin").write_bytes(bytes(range(200)))
    return make_job(name, source=str(source), target=str(target), now=datetime.now(UTC), **fields)


def write_jobs(ui, *jobs):
    """Put `jobs` in this test's own jobs file (before or while the app runs)."""
    with open(ui.jobs_file, "w", encoding="utf-8") as handle:
        json.dump(list(jobs), handle)


def pin_clock(monkeypatch, moment=PINNED):
    """Make the Backup tab's clock (the one seam every judgement reads) say `moment`."""
    monkeypatch.setattr(backup_tab.BackupTab, "now", lambda self: moment)
    monkeypatch.setattr(status, "_LOCAL_TZ", UTC)


def track_runs(monkeypatch):
    """Wrap `run_job` to count how many runs are inside it at once and in what order they
    started. Returns the shared state dict."""
    state = {"active": 0, "max": 0, "order": []}
    guard = threading.Lock()
    inner = backup_utils.run_job

    def wrapper(job, *args, **kwargs):
        with guard:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            state["order"].append(job["name"])
        try:
            return inner(job, *args, **kwargs)
        finally:
            with guard:
                state["active"] -= 1
    monkeypatch.setattr(backup_utils, "run_job", wrapper)
    return state


def banner_of(ui):
    """The window's banner."""
    return ui.window.attention_banner


def idle(ui):
    """A condition: the Backup tab has no operation running."""
    return lambda: ui.tab.backup_thread is None


# --- shown, and not ---------------------------------------------------------------------------

def test_booting_with_one_failed_job_shows_the_banner_naming_it_with_the_status_reason(ui):
    write_jobs(ui, make_job("Family photos"))

    def scenario(ui):
        banner = banner_of(ui)
        assert ui.window.stacked.currentIndex() == 0                    # on Home: Backup never opened
        assert banner.isVisible() and not banner.isHidden()
        reason = status.job_status(make_job("Family photos"), ui.tab.now(), versions=[]).reason
        assert banner.label.text() == f"Family photos needs attention: {reason}"
        assert "The drive is full" in banner.label.text()
        assert banner.button.text() == "Back up now" and banner.button.isEnabled()
        assert banner.property("severity") == "error"
        yield
    ui.run(scenario)


def test_a_healthy_profile_shows_no_banner_and_the_same_widget_shows_when_a_job_fails(ui):
    write_jobs(ui, make_job("Fine", result="ok", cause=""))

    def scenario(ui):
        banner = banner_of(ui)
        assert banner.isHidden() and not banner.isVisible()
        assert not ui.window.attention_items()
        write_jobs(ui, make_job("Fine", result="ok", cause=""), make_job("Broken"))
        ui.window.refresh_attention()                                   # positive control: same widget
        yield
        assert banner.isVisible() and "Broken needs attention" in banner.label.text()
        write_jobs(ui, make_job("Fine", result="ok", cause=""))
        ui.window.refresh_attention()                                   # ... and it goes again
        yield
        assert banner.isHidden() and not banner.isVisible()
    ui.run(scenario)


def test_an_empty_profile_and_a_damaged_jobs_file_show_no_banner(ui):
    def scenario(ui):
        assert banner_of(ui).isHidden()
        with open(ui.jobs_file, "w", encoding="utf-8") as handle:
            handle.write('[{"id": "half')
        ui.window.refresh_attention()                                   # must not raise
        yield
        assert banner_of(ui).isHidden()
    ui.run(scenario)


def test_an_overdue_daily_job_shows_a_warning_banner_with_the_clock_pinned(ui, monkeypatch):
    pin_clock(monkeypatch)
    write_jobs(ui, make_job("Nightly", schedule="daily", result="ok", cause="", age=4 * D))

    def scenario(ui):
        banner = banner_of(ui)
        assert banner.isVisible() and banner.property("severity") == "warn"
        assert banner.label.text().startswith("Nightly needs attention: Overdue by 3 days")
        yield
    ui.run(scenario)


def test_the_same_overdue_job_is_not_shown_when_the_clock_says_it_is_fresh(ui, monkeypatch):
    pin_clock(monkeypatch, PINNED - 3 * D)                              # 1 day old, inside its interval
    write_jobs(ui, make_job("Nightly", schedule="daily", result="ok", cause="", age=D))

    def scenario(ui):
        assert banner_of(ui).isHidden()
        yield
    ui.run(scenario)


def test_an_interrupted_run_shows_as_interrupted(ui, monkeypatch):
    pin_clock(monkeypatch)
    write_jobs(ui, make_job("Crashy", result="interrupted: started 2026-12-05T09:00:00 and never finished",
                            cause=""), make_job("Slow", schedule="daily", result="ok", cause="", age=5 * D))

    def scenario(ui):
        assert banner_of(ui).label.text() == ("2 backups need attention: Crashy (Interrupted) "
                                              "and Slow (Overdue by 4 days)")
        assert "was interrupted" in banner_of(ui).toolTip()
        yield
    ui.run(scenario)


def test_several_backups_name_at_most_three_and_count_the_rest(ui, monkeypatch):
    pin_clock(monkeypatch)
    write_jobs(ui, make_job("A"), make_job("B", schedule="daily", result="ok", cause="", age=6 * D),
               make_job("C"), make_job("D"), make_job("E"))

    def scenario(ui):
        banner = banner_of(ui)
        assert banner.label.text() == ("5 backups need attention: A (Failed), C (Failed), D (Failed), "
                                       "and 2 more")
        tip = banner.toolTip()
        assert all(f"{name}:" in tip for name in "ABCDE")               # the tooltip names every one
        assert banner.accessibleDescription().count(";") == 4
        yield
    ui.run(scenario)


def test_states_that_are_not_failures_or_lateness_show_no_banner_and_a_failure_added_then_does(ui, monkeypatch):
    pin_clock(monkeypatch)
    quiet = [
        make_job("Unplugged", result="failed: The target drive is not available.", cause="target_unavailable"),
        make_job("Fresh", result="", cause="", last_run="", last_finished_utc=""),          # never run
        make_job("Stopped", result="cancelled", cause=""),                                  # cancelled, fresh
        make_job("Unchecked", result="ok", cause="", last_finished_utc=""),                 # not verified only
        make_job("Hand", result="ok", cause="", age=400 * D),                               # manual, ancient
    ]
    write_jobs(ui, *quiet)

    def scenario(ui):
        states = {job["name"]: status.job_status(job, PINNED, versions=[]).state for job in quiet}
        assert states == {"Unplugged": "waiting_for_drive", "Fresh": "never_run", "Stopped": "protected",
                          "Unchecked": "not_verified", "Hand": "protected"}
        assert banner_of(ui).isHidden()
        write_jobs(ui, *quiet, make_job("Truly broken"))                # positive control
        ui.window.refresh_attention()
        yield
        assert banner_of(ui).isVisible()
        assert banner_of(ui).label.text().startswith("Truly broken needs attention")
    ui.run(scenario)


# --- it stays until the condition clears ---------------------------------------------------------

def test_the_banner_follows_every_page_and_has_no_way_to_dismiss_it(ui):
    write_jobs(ui, make_job("Stays"))

    def scenario(ui):
        banner = banner_of(ui)
        for index in (1, 2, 0, 1):
            ui.open_page(index)
            yield
            assert banner.isVisible(), f"gone on page {index}"
            assert ui.window.stacked.currentIndex() == index
        assert [b.text() for b in banner.findChildren(QtWidgets.QAbstractButton)] == ["Back up now"]
        assert not banner.findChildren(QtWidgets.QToolButton)
        words = " ".join(w.accessibleName().lower() + w.toolTip().lower()
                         for w in [banner, *banner.findChildren(QtWidgets.QWidget)])
        assert "dismiss" not in words and "close" not in words
        QtTest.QTest.keyClick(banner, QtCore.Qt.Key_Escape)             # no shortcut hides it either
        QtTest.QTest.mouseClick(banner.label, QtCore.Qt.LeftButton)
        yield
        assert banner.isVisible()
    ui.run(scenario)


def test_back_up_now_runs_the_job_through_the_tab_and_the_banner_clears_without_a_restart(
        ui, tmp_path, monkeypatch):
    job = real_job(tmp_path, "Docs")
    write_jobs(ui, job)
    tracker = track_runs(monkeypatch)

    def scenario(ui):
        banner, tab = banner_of(ui), ui.tab
        assert banner.isVisible() and ui.window.stacked.currentIndex() == 0
        banner.button.click()
        assert ui.window.stacked.currentIndex() == 1                    # the person sees it happen
        assert tab.backup_thread is not None                            # the tab's own worker, started
        assert not banner.button.isEnabled() and banner.button.toolTip() == BUSY_TIP
        yield ui.until(lambda: len(ui.run_results) == 1 and tab.backup_thread is None,
                       "the run, its record and the remeasure after it")
        assert ui.run_results[0]["ok"] is True, ui.run_results[0]["message"]
        stored = backup_utils.get_job(job["id"])
        stamp = versions.latest_version(stored)
        assert stamp and versions.is_verified(stored, stamp)            # a real, verified version
        assert banner.isHidden() and not banner.isVisible()             # cleared by itself
        assert tracker["order"] == ["Docs"]
    ui.run(scenario)


def test_two_failed_jobs_run_one_after_another_never_together(ui, tmp_path, monkeypatch):
    first, second = real_job(tmp_path, "First"), real_job(tmp_path, "Second")
    write_jobs(ui, first, second)
    tracker = track_runs(monkeypatch)
    toasts = []
    monkeypatch.setattr(notify, "notify", lambda title, message: toasts.append(title) or True)

    def scenario(ui):
        banner, tab = banner_of(ui), ui.tab
        assert banner.label.text().startswith("2 backups need attention: First (Failed) and Second (Failed)")
        banner.button.click()
        assert tab.backup_thread is not None
        ui.window.back_up_attention()                                   # pressed again while busy: ignored
        # Opening the Backup page for the first time starts its own measurement, so
        # neither backup could start yet: both wait, and go when it finishes.
        assert ui.window._attention_queue == [first["id"], second["id"]] and ui.run_results == []
        yield ui.until(lambda: len(ui.run_results) == 2 and tab.backup_thread is None
                       and banner.isHidden(), "both runs and the banner clearing")
        assert tracker["order"] == ["First", "Second"] and tracker["max"] == 1
        assert all(result["ok"] for result in ui.run_results)
        assert ui.window._attention_queue == []
        for job in (first, second):
            stored = backup_utils.get_job(job["id"])
            assert versions.is_verified(stored, versions.latest_version(stored))
        assert toasts == []                                             # a GUI run notifies nobody
    ui.run(scenario)


def test_a_failing_run_from_the_banner_keeps_it_up_raises_no_notification_and_re_enables_the_button(
        ui, tmp_path, monkeypatch):
    job = real_job(tmp_path, "Doomed")
    write_jobs(ui, job)
    ran = []

    def failing_run(job, *args, **kwargs):
        ran.append(job["name"])
        return {"ok": False, "message": "Backup failed: The drive is full.", "cause": "no_space"}
    monkeypatch.setattr(backup_utils, "run_job", failing_run)
    toasts = []
    monkeypatch.setattr(notify, "notify", lambda title, message: toasts.append((title, message)) or True)
    monkeypatch.setattr(notify, "notify_run", lambda *a, **k: toasts.append(("notify_run", a)) or True)

    def scenario(ui):
        banner, tab = banner_of(ui), ui.tab
        banner.button.click()
        yield ui.until(lambda: ran == ["Doomed"] and tab.backup_thread is None, "the failing run")
        assert banner.isVisible() and "Doomed needs attention" in banner.label.text()
        assert "The drive is full" in banner.label.text()               # the NEW failure's reason
        assert banner.button.isEnabled()                                # free again after the run
        assert toasts == []                                             # manual GUI run: no toast
    ui.run(scenario)


def test_an_operation_running_disables_the_button_and_a_queued_backup_waits_for_it(ui, tmp_path, monkeypatch):
    job = real_job(tmp_path, "Waiting")
    write_jobs(ui, job)
    tracker = track_runs(monkeypatch)

    def scenario(ui):
        banner, tab, window = banner_of(ui), ui.tab, ui.window
        ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        assert banner.button.isEnabled() and banner.button.toolTip() != BUSY_TIP
        tab.refresh_changes()                                           # an operation of the tab's own
        assert tab.backup_thread is not None
        assert not banner.button.isEnabled() and banner.button.toolTip() == BUSY_TIP
        window._attention_queue = [job["id"]]
        window._advance_attention_queue()                               # cannot start: the tab is busy
        assert tracker["order"] == [] and window._attention_queue == [job["id"]]
        yield ui.until(lambda: len(ui.run_results) == 1 and tab.backup_thread is None,
                       "the queued backup, started when the measurement finished")
        assert tracker["order"] == ["Waiting"] and window._attention_queue == []
        assert ui.run_results[0]["ok"] is True
        yield
        assert banner.isHidden()
    ui.run(scenario)


def test_a_queued_backup_that_no_longer_needs_attention_by_its_turn_is_dropped(ui, tmp_path, monkeypatch):
    healthy = real_job(tmp_path, "Healed", result="ok", cause="")
    write_jobs(ui, healthy)
    tracker = track_runs(monkeypatch)

    def scenario(ui):
        ui.window._attention_queue = [healthy["id"], "no-such-job"]
        ui.window._advance_attention_queue()
        yield
        assert tracker["order"] == [] and ui.window._attention_queue == []
        assert ui.tab.backup_thread is None
    ui.run(scenario)


def test_closing_the_window_empties_the_queue_and_starts_nothing_more(ui, tmp_path, monkeypatch):
    first, second = real_job(tmp_path, "One"), real_job(tmp_path, "Two")
    write_jobs(ui, first, second)
    tracker = track_runs(monkeypatch)

    def scenario(ui):
        ui.window.attention_banner.button.click()
        assert ui.window._attention_queue == [first["id"], second["id"]]
        ui.window.close()                                               # what the X button does
        assert ui.window._attention_queue == [] and ui.window._closing
        yield ui.until(lambda: False, "never: the loop must already have ended", timeout=5)
    ui.run(scenario)
    assert tracker["order"] in ([], ["One"]) and "Two" not in tracker["order"]


# --- the other places the banner is refreshed ------------------------------------------------------------

def test_removing_the_failed_job_hides_the_banner_and_editing_the_overdue_one_to_manual_does_too(
        ui, monkeypatch):
    pin_clock(monkeypatch)
    broken = make_job("Broken")
    late = make_job("Late", schedule="daily", result="ok", cause="", age=5 * D)
    write_jobs(ui, broken, late)
    monkeypatch.setattr(backup_tab.ConfirmDialog, "ask", staticmethod(lambda *a, **k: True))

    def scenario(ui):
        banner, tab = banner_of(ui), ui.tab
        ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        assert banner.label.text().startswith("2 backups need attention")
        tab.remove_backup_job(broken)
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None, "the removal")
        assert banner.isVisible() and banner.label.text().startswith("Late needs attention: Overdue by 4 days")
        tab._save_and_schedule(dict(late, schedule="manual"), "Updated")      # the edit handler
        yield ui.until(lambda: tab.backup_thread is None, "the save's pre-check")
        assert banner.isHidden()                                        # a manual job is never late
    ui.run(scenario)


def test_the_timer_re_reads_the_jobs_so_an_app_left_open_notices_a_failure(ui):
    def scenario(ui):
        window, banner = ui.window, banner_of(ui)
        assert window.attention_timer.isActive() and window.attention_timer.interval() == main.ATTENTION_REFRESH_MS
        assert main.ATTENTION_REFRESH_MS == 5 * 60 * 1000
        window.attention_timer.stop()                                   # a test never depends on it firing
        assert banner.isHidden()
        write_jobs(ui, make_job("Overnight"))                           # a scheduled run failed meanwhile
        window.attention_timer.timeout.emit()                           # what the timer does
        yield
        assert banner.isVisible() and "Overnight" in banner.label.text()
    ui.run(scenario)


# --- keyboard, words, looks ---------------------------------------------------------------------------------

def test_the_button_is_the_first_stop_in_the_tab_order_and_space_and_enter_press_it(ui):
    write_jobs(ui, make_job("Keys"))

    def scenario(ui):
        window, banner = ui.window, banner_of(ui)
        button = banner.button
        assert not button.hasFocus() and window.focusWidget() is not button   # never steals focus
        stops = [w for w in _focus_chain(window.centralWidget())
                 if w.focusPolicy() & QtCore.Qt.TabFocus and w.isVisibleTo(window) and w.isEnabled()]
        assert stops[0] is button                                       # before the sidebar and the page
        hits = []
        banner.back_up_requested.disconnect(window.back_up_attention)   # press it without starting a run
        banner.back_up_requested.connect(lambda: hits.append("pressed"))
        button.setFocus()
        QtTest.QTest.keyClick(button, QtCore.Qt.Key_Space)
        QtTest.QTest.keyClick(button, QtCore.Qt.Key_Return)
        QtTest.QTest.keyClick(button, QtCore.Qt.Key_Enter)
        assert hits == ["pressed"] * 3
        yield
    ui.run(scenario)


def _focus_chain(root):
    """Every widget of `root`'s keyboard focus chain, once, in order."""
    chain, seen, widget = [], set(), root
    while widget is not None and id(widget) not in seen:
        seen.add(id(widget))
        chain.append(widget)
        widget = widget.nextInFocusChain()
    return chain


def test_the_banner_has_an_accessible_name_and_description_with_the_visible_text(ui):
    write_jobs(ui, make_job("Voice"), make_job("Over", schedule="daily", result="ok", cause="",
                                               age=9 * D, now=datetime.now(UTC)))

    def scenario(ui):
        banner = banner_of(ui)
        assert banner.accessibleName() == f"Attention: {banner.label.text()}"
        assert banner.accessibleName().startswith("Attention: ")
        assert "Voice:" in banner.accessibleDescription() and "Over:" in banner.accessibleDescription()
        assert banner.button.accessibleName() == "Back up now"
        assert banner.button.accessibleDescription() == banner.label.text()
        yield
    ui.run(scenario)


def test_a_job_name_that_looks_like_markup_stays_plain_text_everywhere(ui):
    write_jobs(ui, make_job("<b>Bold</b> & <i>it</i>"))

    def scenario(ui):
        banner = banner_of(ui)
        assert banner.label.textFormat() == QtCore.Qt.PlainText
        assert banner.label.text().startswith("<b>Bold</b> & <i>it</i> needs attention")
        assert "&lt;b&gt;Bold&lt;/b&gt; &amp; &lt;i&gt;it&lt;/i&gt;" in banner.toolTip()
        assert "<b>Bold</b>" not in banner.toolTip().replace("&lt;b&gt;", "")
        yield
    ui.run(scenario)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_both_themes_paint_the_stripe_in_the_themes_own_error_and_warn_tokens(theme, ui, monkeypatch):
    pin_clock(monkeypatch)
    write_jobs(ui, make_job("Hue"))

    def stripe(banner):
        """The banner as it renders, and the colour of the middle of its left stripe."""
        image = banner.grab().toImage()
        return image, image.pixelColor(1, image.height() // 2)

    def scenario(ui):
        banner = banner_of(ui)
        pick_theme(ui.window, theme)
        yield
        assert banner.isVisible() and "AttentionBanner" in ui.app.styleSheet()
        palette = tokens.PALETTES[theme]
        _image, colour = stripe(banner)
        assert colour == QtGui.QColor(palette["error"]), (theme, colour.name())
        write_jobs(ui, make_job("Late", schedule="daily", result="ok", cause="", age=5 * D))
        ui.window.refresh_attention()                                   # overdue only: the warn stripe
        yield
        _image, colour = stripe(banner)
        assert banner.property("severity") == "warn"
        assert colour == QtGui.QColor(palette["warn"]), (theme, colour.name())
        assert palette["warn"] != palette["error"]
    ui.run(scenario)


def test_the_longest_banner_wraps_at_the_minimum_window_width_without_clipping(ui, monkeypatch):
    """At 940 px the banner is 940 - 2 * 16 = 908 px wide. Five 60-character names: the
    sentence must wrap onto more lines, not run out of the frame or push the button away."""
    names = [chr(ord("A") + i) * 60 for i in range(5)]
    write_jobs(ui, *[make_job(name) for name in names])

    def scenario(ui):
        window = ui.window
        assert window.minimumWidth() == 940
        banner = AttentionBanner()
        banner.show_banner(attention.banner_for(attention.attention_items(
            [make_job(name) for name in names], PINNED)))
        width = 940 - 2 * tokens.SPACE_BLOCK
        banner.setFixedWidth(width)
        needed = banner.layout().totalHeightForWidth(width)
        banner.resize(width, needed)
        banner.layout().activate()
        label = banner.label
        assert label.height() >= label.heightForWidth(label.width())        # every line has room
        assert label.width() + banner.button.width() <= width               # the button stays inside
        assert needed < 200                                                 # a few lines, not a wall
        assert banner.button.geometry().right() < width
        print(f"banner at {width}px: height {needed}px, label {label.width()}px wide, "
              f"{label.heightForWidth(label.width())}px of text")
        # and in the live window, whatever width the offscreen screen allows
        banner_live = banner_of(ui)
        yield
        live = banner_live.label
        assert live.height() >= live.heightForWidth(live.width())
        assert banner_live.width() <= window.width()
        banner.deleteLater()
    ui.run(scenario)
