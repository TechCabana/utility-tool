# tests/test_ui_smoke.py
# Card i2f83oDB: a headless smoke test of the REAL app. It boots `main.main()`
# (real window, real tabs, real QThread workers, real `app.exec()`) under the
# isolation in tests/ui_harness.py and drives it from the event loop. What it
# proves, one test each:
#   * the sidebar is exactly Home, Backup, Settings (in that order) and every entry
#     opens its own page; every QSettings the app built is an ini file under the
#     test root
#   * a job added through the real Add dialog and run through the real worker ends
#     with a verified version on disk, byte-identical to the source, the phases
#     "copying" then "verifying" were reported, and the row says OK in the OK style
#   * a scheduled (daily) job reaches the stubbed OS scheduler with its own task name
#     (the scheduler assertions run once per platform shape, pinned by `scheduler_os`)
#   * a truncated jobs file shows the damaged notice with Add disabled, and the same
#     widgets flip back when the file is healthy (the positive control)
#   * both themes build a stylesheet, switching changes the SAME live app's sheet,
#     and Home and Settings show in both
#   * closing the window ends the event loop by itself
# plus the harness's own guards (an escaping path, a real task name, a stalled
# scenario) each shown to fail. Nothing here writes the real app-data folders, the
# registry or the real Task Scheduler; the fixture asserts that on teardown.
import os
import sys
import tempfile

import pytest

from ui_harness import (IsolationError, SchedulerViolation, UiStall, check_inside,  # noqa: F401
                        require_qapp, scheduler_os, ui)

APP = require_qapp()

from PySide6 import QtWidgets  # noqa: E402

import main  # noqa: E402
from styles import tokens  # noqa: E402
from tabs import backup_tab  # noqa: E402
from utils import backup_utils, scheduler, versions  # noqa: E402
from widgets import icons  # noqa: E402

TRUNCATED = b'[{"id": "a1", "name": "half'
SOURCE_FILES = {"a.txt": b"alpha" * 200, "sub/b.bin": bytes(range(256)) * 20, "c.txt": b"gamma"}


# --- helpers ------------------------------------------------------------------------

def make_folders(tmp_path):
    """A small source tree and an empty target; returns (source, target)."""
    source, target = tmp_path / "src", tmp_path / "dst"
    target.mkdir()
    for name, data in SOURCE_FILES.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return source, target


def fill_add_dialog(monkeypatch, name, source, target, schedule_index):
    """Make the Add dialog fill itself in and press its own "Save job" button.

    The real dialog, validation and save handler run; only the modal `exec()`
    (which would block the loop on a nested one) is replaced by "type, then click".
    """
    def exec_(self):
        self.name_edit.setText(name)
        self.source_edit.setText(str(source))
        self.target_edit.setText(str(target))
        self.schedule.setCurrentIndex(schedule_index)       # 0 manual, 1 daily
        save = [b for b in self.findChildren(QtWidgets.QPushButton) if b.text() == "Save job"]
        assert len(save) == 1
        save[0].click()
        return self.result()
    monkeypatch.setattr(backup_tab.BackupJobDialog, "exec", exec_)


def tree_bytes(folder):
    """{relative path with / separators: bytes} of every file under `folder`."""
    found = {}
    for current, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(current, name)
            with open(path, "rb") as handle:
                found[os.path.relpath(path, folder).replace(os.sep, "/")] = handle.read()
    return found


def click_run(tab):
    """Press the live row's real "Run this job now" button. Rows are read from the
    layout: a row that refresh_backup replaced stays a child of the host until
    its deferred delete runs, so `findChildren` would find the old one too."""
    row = tab.jobs_layout.itemAt(0).widget()
    assert isinstance(row, backup_tab.JobRow)
    buttons = [b for b in row.findChildren(QtWidgets.QPushButton)
               if b.accessibleName().startswith("Run this job now")]
    assert len(buttons) == 1, [b.accessibleName() for b in buttons]
    buttons[0].click()


def pick_theme(window, value):
    """Choose a theme in Settings the way a user does (the combo box)."""
    combo = window.settings_tab.theme_combo
    index = combo.findData(value)
    assert index >= 0
    combo.setCurrentIndex(index)


# --- the app boots -------------------------------------------------------------------

def test_the_sidebar_is_exactly_home_backup_settings_and_each_entry_opens_its_page(ui):
    def scenario(ui):
        window = ui.window
        assert [b.text() for b in window.buttons] == ["Home", "Backup", "Settings"]
        assert [label for label, _icon, _i in main.NAV] == ["Home", "Backup", "Settings"]
        assert [type(window.stacked.widget(i)).__name__ for i in range(window.stacked.count())] \
            == ["HomeTab", "BackupTab", "SettingsTab"]
        assert window.windowTitle() == "Safekeep" and window.isVisible()
        for index, button in enumerate(window.buttons):
            button.click()
            yield                                        # one loop turn per page change
            assert window.stacked.currentIndex() == index
            assert window.nav_group.checkedId() == index
            assert window.stacked.currentWidget().isVisible()

        # Every QSettings the app built is an ini file under the test root, and
        # the app really used it (a positive control that the factory was in the path).
        assert ui.settings_made, "main.main() built no QSettings through the harness"
        assert {(org, app) for org, app, _ in ui.settings_made} >= {("TechCabana", "Safekeep")}
        for _org, _app, path in ui.settings_made:
            check_inside(path, ui.root, "a QSettings file")
        check_inside(window.settings.fileName(), ui.root, "the window's settings")
        window.settings.sync()
        assert window.settings.value("ui/last_tab") is not None
    ui.run(scenario)
    assert ui.exit_code == 0


# --- add a job, run it, see it verified ---------------------------------------------------

@pytest.mark.parametrize("scheduler_os", ["win32", "darwin", "linux"], indirect=True)
def test_adding_a_job_and_running_it_ends_with_a_verified_version_and_an_ok_row(
        ui, scheduler_os, tmp_path, monkeypatch):
    source, target = make_folders(tmp_path)
    fill_add_dialog(monkeypatch, "Smoke", source, target, schedule_index=0)

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        assert not tab.jobs_empty.isHidden() and tab.job_add_btn.isEnabled()   # nothing yet

        tab.job_add_btn.click()                       # the real Add path
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None,
                       "the saved job's row and its pre-check")
        job = tab.jobs[0]
        assert job["name"] == "Smoke" and job["schedule"] == "manual"
        assert tab.jobs_empty.isHidden()
        assert ui.phases == [] and ui.run_results == []             # added, not run yet

        click_run(tab)                                # the real worker thread
        yield ui.until(lambda: ui.run_results and tab.backup_thread is None,
                       "the run, its record and the remeasure after it")
        (result,) = ui.run_results
        assert result["ok"] is True, result["message"]
        assert ui.phases == ["copying", "verifying"]

        stored = backup_utils.get_job(job["id"])
        stamp = versions.latest_version(stored)
        assert stamp == result["version"]
        assert versions.is_verified(stored, stamp)
        assert tree_bytes(versions.version_path(stored, stamp)) == SOURCE_FILES

        assert tab.jobs_layout.count() == 1
        row = tab.jobs_layout.itemAt(0).widget()
        assert isinstance(row, backup_tab.JobRow) and row.job["id"] == job["id"]
        labels = row.findChildren(QtWidgets.QLabel)
        ok_cells = [l for l in labels if l.text() == "OK"]
        assert len(ok_cells) == 1 and ok_cells[0].objectName() == "StatusOk"
        assert not any(l.objectName() in ("StatusError", "StatusWarn") for l in labels)
        # Card yKqZkEXM: the Protection chip, judged from the version data the real
        # worker read after the run. A manual job is Protected in the neutral style.
        chips = [l for l in labels if l.property("chip") == "protection"]
        assert len(chips) == 1 and (chips[0].text(), chips[0].objectName()) == ("Protected", "Hint")
        assert "manual backups are run by you" in chips[0].toolTip()
    ui.run(scenario)

    # A manual job never reaches the scheduler beyond "make sure no task exists":
    # the stub saw that (so it really was in the path), and nothing else.
    calls = [args for _kind, args in ui.scheduler_calls]
    if scheduler_os == "win32":
        assert calls and all(c[:3] == ["schtasks", "/delete", "/tn"] for c in calls), calls
    elif scheduler_os == "darwin":
        assert calls and all(c[0] == "bootout" for c in calls), calls
    else:
        assert calls == []


@pytest.mark.parametrize("scheduler_os", ["win32", "darwin", "linux"], indirect=True)
def test_a_scheduled_job_reaches_only_the_stubbed_scheduler_under_its_own_name(
        ui, scheduler_os, tmp_path, monkeypatch):
    source, target = make_folders(tmp_path)
    fill_add_dialog(monkeypatch, "Nightly", source, target, schedule_index=1)

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        tab.job_add_btn.click()
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None,
                       "the saved job's row and its pre-check")
        job_id = tab.jobs[0]["id"]
        if scheduler_os == "win32":
            all_created = [a for _k, a in ui.scheduler_calls if a[:2] == ["schtasks", "/create"]]
            # Card 2YDbtx5z: the job's own task, and the one sign-in catch-up task the
            # first scheduled job brings with it (tests/test_ui_catchup.py has the rest).
            assert sorted(a[a.index("/tn") + 1] for a in all_created) == sorted(
                [scheduler.task_name(job_id), scheduler.CATCHUP_TASK_NAME])
            created = [a for a in all_created if a[a.index("/tn") + 1] == scheduler.task_name(job_id)]
            assert len(created) == 1
            # Card 9ey0qHdM: registered from a task XML (so the battery and missed-start
            # settings apply), the temp file is gone, and the save line says what that means.
            assert created[0][2] == "/xml" and "/sc" not in created[0] and "/st" not in created[0]
            assert not os.path.exists(created[0][3])
            assert ("Registered with Windows Task Scheduler. It also runs if the computer "
                    "was off at the time, and it keeps running on battery.") in tab.backup_status.text()
        elif scheduler_os == "darwin":
            own, catchup = scheduler.launchd_label(job_id), scheduler.LAUNCHD_CATCHUP_LABEL
            assert {kind for kind, _ in ui.scheduler_calls} == {"launchctl"}
            # The whole launchd conversation, in order: the app's start (no job yet)
            # removes any old catch-up; the save replaces the job's agent, then the
            # catch-up's (card 2YDbtx5z), each as bootout then bootstrap.
            assert [(a[0], os.path.basename(a[2])) for _k, a in ui.scheduler_calls] == [
                ("bootout", catchup),
                ("bootout", own), ("bootstrap", own + ".plist"),
                ("bootout", catchup), ("bootstrap", catchup + ".plist")]
            for _kind, args in ui.scheduler_calls:
                if args[0] == "bootstrap":
                    check_inside(args[2], tempfile.gettempdir(), "a launchd plist")
                    assert os.path.isfile(args[2])
            assert "Registered with launchd." in tab.backup_status.text()
        else:
            assert ui.scheduler_calls == []          # no scheduler on this platform
    ui.run(scenario)


# --- a damaged jobs file ------------------------------------------------------------------

def test_a_truncated_jobs_file_shows_the_notice_with_add_disabled_and_a_healthy_one_does_not(ui):
    with open(ui.jobs_file, "wb") as handle:
        handle.write(TRUNCATED)

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        # Damaged: the notice is on screen, Add is off, the tables are gone.
        assert tab.jobs_damaged.isVisible() and not tab.jobs_damaged.isHidden()
        assert not tab.job_add_btn.isEnabled()
        assert tab.jobs_empty.isHidden() and tab.job_header.isHidden()
        assert tab.start_empty_btn.isVisible()        # no .bak, so the way out is offered
        assert not tab.jobs_damaged.cta.isEnabled()   # and there is nothing to restore
        assert "damaged" in tab.backup_status.text().lower()
        with open(ui.jobs_file, "rb") as handle:
            assert handle.read() == TRUNCATED         # looking never changes the file

        # Positive control, same live widgets: a healthy file flips every one of them.
        with open(ui.jobs_file, "wb") as handle:
            handle.write(b"[]")
        tab.refresh_backup()
        yield
        assert tab.jobs_damaged.isHidden() and not tab.jobs_damaged.isVisible()
        assert tab.job_add_btn.isEnabled()
        assert not tab.jobs_empty.isHidden()
    ui.run(scenario)


# --- themes ---------------------------------------------------------------------------------

@pytest.mark.parametrize("theme", sorted(tokens.PALETTES))
def test_each_theme_builds_a_stylesheet_from_the_real_template(theme):
    template = (main.BASE_DIR / "styles" / "theme.qss.tmpl").read_text(encoding="utf-8")
    sheet = tokens.build_stylesheet(template, theme,
                                    extra=icons.stylesheet_icons(tokens.PALETTES[theme]))
    assert len(sheet) > 1000 and "@@" not in sheet


def test_switching_theme_changes_the_same_live_apps_stylesheet_and_both_pages_still_show(ui):
    def scenario(ui):
        window = ui.window
        seen = {}
        for theme in ("light", "dark", "light"):
            pick_theme(window, theme)                 # Settings > Appearance, the real combo
            yield
            sheet = ui.app.styleSheet()
            assert sheet and "@@" not in sheet
            assert main._ACTIVE_THEME == theme
            assert str(window.settings.value("ui/theme")) == theme
            if theme in seen:
                assert sheet == seen[theme]           # light again is the first light, exactly
            seen[theme] = sheet
            for index in (0, 2):                      # Home and Settings, in this theme
                page = ui.open_page(index)
                yield
                assert window.stacked.currentWidget() is page and page.isVisible()
                assert page.findChildren(QtWidgets.QWidget)
            assert [b.icon().isNull() for b in window.buttons] == [False] * 3
        assert seen["light"] != seen["dark"]          # the switch really changed the sheet
    ui.run(scenario)


# --- closing ---------------------------------------------------------------------------------

def test_closing_the_window_ends_the_event_loop_by_itself(ui):
    state = {}

    def scenario(ui):
        state["window"] = ui.window
        yield
        ui.window.close()                             # what the X button does
        yield ui.until(lambda: False, "never: the loop must already have ended", timeout=5)
    ui.run(scenario)
    assert ui.exit_code == 0 and ui.loop_stalled is None and ui._error is None
    assert state["window"].isHidden()
    assert ui.tab.backup_thread is None


# --- the harness's own guards, each shown to fail ------------------------------------------------

def test_the_watchdog_fails_a_stalled_scenario_with_what_it_waited_for(ui):
    def scenario(ui):
        yield ui.until(lambda: False, "a condition that never comes", timeout=0.3)
    with pytest.raises(UiStall, match="a condition that never comes"):
        ui.run(scenario)


def test_a_settings_file_outside_the_root_aborts_the_test(ui, tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere")
    with pytest.raises(IsolationError, match="outside"):
        check_inside(outside / "x.ini", ui.root, "a QSettings file")
    # ...and the fixture's own factory really applies that check to what it builds:
    # pointing Qt's ini folder somewhere else makes the next construction abort.
    real = ui._real_qsettings
    real.setPath(real.Format.IniFormat, real.Scope.UserScope, str(outside))
    try:
        with pytest.raises(IsolationError):
            ui.make_settings("TechCabana", "Safekeep")
        with pytest.raises(IsolationError, match="signature"):
            ui.make_settings("only-one-argument")
    finally:
        real.setPath(real.Format.IniFormat, real.Scope.UserScope, str(ui.root / "qsettings"))


def test_a_task_for_a_job_the_test_did_not_create_is_refused_and_fails_the_test(ui):
    calls = [["schtasks", "/delete", "/tn", "Safekeep_Backup_deadbeef", "/f"],
             ["schtasks", "/create", "/tn", "Anything_Else", "/sc", "daily"],
             ["schtasks", "/change", "/tn", "Safekeep_Backup_deadbeef"]]
    for args in calls:
        with pytest.raises(SchedulerViolation):
            scheduler._run(args)
    with pytest.raises(SchedulerViolation):
        scheduler._launchctl(["bootout", "gui/501", "com.techcabana.safekeep.backup.deadbeef"])
    assert len(ui.scheduler_violations) == 4
    assert scheduler._run(["schtasks", "/query", "/fo", "csv", "/nh"]) == (True, "")   # a read is fine
    ui.scheduler_violations.clear()               # the teardown would otherwise (rightly) fail


def test_the_fixture_puts_the_app_state_and_the_scheduler_where_it_says(ui):
    from utils import fs_utils, jobs_store
    assert scheduler._run == ui.fake_run and scheduler._launchctl == ui.fake_launchctl
    check_inside(fs_utils.app_dir(), tempfile.gettempdir(), "app_dir()")
    check_inside(jobs_store.JOBS_FILE, ui.root, "the jobs file")
    assert backup_utils.load_jobs() == []          # a fresh, empty jobs file


def test_the_registry_snapshot_sees_a_changed_value_not_only_a_new_key(monkeypatch):
    """Review gate, batch 8: a native QSettings writes VALUES into keys that already
    exist, so the teardown's registry snapshot must change when only a value does.
    A fake `winreg` (never the real registry) holds one key with one value."""
    import types
    import ui_harness
    top, legacy = "Software\\TechCabana", "Software\\TechCabana\\UtilityTool"
    tree = {top: ({"geometry": ("old", 3)}, ["UtilityTool"]),
            legacy: ({"ui/theme": ("dark", 1)}, [])}

    class Key:
        def __init__(self, path):
            if path not in tree:
                raise FileNotFoundError(path)
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    fake = types.SimpleNamespace(
        HKEY_CURRENT_USER=object(),
        OpenKey=lambda _root, path: Key(path),
        QueryInfoKey=lambda key: (len(tree[key.path][1]), len(tree[key.path][0]), 0),
        EnumKey=lambda key, i: tree[key.path][1][i],
        EnumValue=lambda key, i: (lambda item: (item[0], item[1][0], item[1][1]))(
            sorted(tree[key.path][0].items())[i]))
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(ui_harness.os, "name", "nt")
    before = ui_harness.registry_subkeys()
    tree[legacy][0]["ui/theme"] = ("light", 1)   # a value changes, no key is added
    after = ui_harness.registry_subkeys()
    assert before is not None and before != after
