# tests/ui_harness.py
# Card i2f83oDB: the reusable base for headless UI tests. Not a test module (pytest
# does not collect it); a test module imports the `ui` fixture from here:
#
#     from ui_harness import ui, require_qapp
#     APP = require_qapp()          # module level: skips the whole module cleanly
#
# What the fixture gives a test is the REAL app -- `main.main()`, the real window,
# the real tabs, the real worker threads, the real `app.exec()` -- with isolation
# that is asserted before anything runs, not requested:
#
#   * the offscreen Qt platform, and one shared QApplication (asserted)
#   * the app-data folder, the jobs file, the lock folder, the run-log folder and
#     the activity file all resolve inside the system temp folder (asserted)
#   * EVERY QSettings the app constructs is an IniFormat file under the test's
#     temp root, built with the app's own org/app names; its `fileName()` is
#     checked at construction and a violation aborts the test (a native
#     `QSettings(org, app)` is the REGISTRY on Windows, whatever `setPath` says)
#   * `utils.scheduler._run` and `._launchctl` (the OWNING module -- `backup_utils`
#     is only a facade) are recorders: a read-only query is allowed, a task for a
#     job that is not in the test's own jobs file raises and fails the test; the one
#     sign-in catch-up task (card 2YDbtx5z) is allowed to be created only while the jobs
#     file holds a scheduled job, and deleted only while it holds none. launchd
#     replaces an agent as `bootout` then `bootstrap`, so there a catch-up `bootout`
#     while a scheduled job exists is allowed ONLY as the first half of that pair:
#     one that is never followed by its `bootstrap` fails the test
#   * the launchd plist paths resolve inside the system temp folder (asserted)
#   * on teardown the real app-data folders and, on Windows, the real
#     `HKCU\Software\TechCabana` key are compared with how they were at the start
#
# A test is a generator driven by the real event loop. `yield` gives the loop one
# turn; `yield ui.until(cond, "why")` waits for a condition and then gives the loop
# ONE MORE turn before the test reads what the handler populated. There is no
# `processEvents` pump and no sleep: a hard watchdog fails a stalled scenario with
# a message that names what it was waiting for.
#
#     def test_x(ui):
#         def scenario(ui):
#             tab = ui.open_page(1)
#             yield ui.until(lambda: tab.backup_thread is None, "the page's first load")
#             assert ...
#         ui.run(scenario)
#
# Windows note: a headless render has a screen size too (offscreen defaults to
# 800x600). Nothing here asserts geometry; a test that must would configure a larger
# screen with `QT_QPA_PLATFORM=offscreen:configfile=<relative json path>`.
import inspect
import os
import subprocess
import sys
import tempfile
import time
import types

import pytest

# Before any Qt object exists. Forced, not defaulted: a developer's own
# QT_QPA_PLATFORM must not put a real window on their desktop.
os.environ["QT_QPA_PLATFORM"] = "offscreen"


class IsolationError(AssertionError):
    """A test would have touched something outside its temp root: abort it."""


class UiStall(AssertionError):
    """The scenario did not finish in time. The event loop WAS running, so this
    is the scenario waiting on a condition that never came true."""


class SchedulerViolation(AssertionError):
    """The app asked the OS scheduler for something the test did not allow."""


def _norm(path) -> str:
    """`path` resolved and case folded, for comparisons."""
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def inside(path, root) -> bool:
    """Whether `path` is `root` or below it, links resolved and case folded."""
    path, root = _norm(path), _norm(root)
    return path == root or path.startswith(root + os.sep)


def check_inside(path, root, what) -> None:
    """A precondition, not an action: raise `IsolationError` unless `path` is
    inside `root`. Called at the point each resource is created or resolved."""
    if not inside(path, root):
        raise IsolationError(f"{what} resolves to {os.fspath(path)!r}, outside {os.fspath(root)!r}")


# --- skipping cleanly -------------------------------------------------------------

def require_qapp():
    """The shared offscreen QApplication, or skip the calling MODULE (call this at
    module level of a test module).

    A missing platform plugin or a missing system library makes Qt abort the whole
    process rather than raise, so when no application exists yet the same
    construction is first tried in a child process and its exit code read.
    """
    try:
        from PySide6 import QtWidgets
    except ImportError as exc:
        pytest.skip(f"PySide6 is not installed: {exc}", allow_module_level=True)
    app = QtWidgets.QApplication.instance()
    if app is None:
        probe = ("from PySide6 import QtWidgets; a = QtWidgets.QApplication([]); "
                 "print(a.platformName())")
        try:
            done = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                                  text=True, timeout=120, env=dict(os.environ))
        except (OSError, subprocess.SubprocessError) as exc:
            pytest.skip(f"cannot probe for a Qt platform plugin: {exc}", allow_module_level=True)
        if done.returncode != 0 or done.stdout.strip() != "offscreen":
            pytest.skip("no usable Qt 'offscreen' platform plugin here "
                        f"(exit {done.returncode}): {done.stderr.strip()[-300:]}",
                        allow_module_level=True)
        app = QtWidgets.QApplication(["safekeep-ui-tests"])
    return app


# --- what must not change ---------------------------------------------------------

def _real_config_root() -> str:
    """The REAL per-user config folder, ignoring the redirect conftest applies to
    APPDATA / HOME (it is exactly what the tests must never touch)."""
    if os.name == "nt":
        return os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    import pwd
    home = pwd.getpwuid(os.getuid()).pw_dir
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support")
    return os.path.join(home, ".config")


def snapshot_real_folders() -> dict:
    """Every file and folder (relative path, size, mtime) under the real app-data
    folders this app or its QSettings could write: Safekeep, the pre-rename
    UtilityTool, and TechCabana (where an unredirected ini QSettings lands)."""
    seen = {}
    base = _real_config_root()
    for name in ("Safekeep", "UtilityTool", "TechCabana"):
        top = os.path.join(base, name)
        entries = []
        if os.path.isdir(top):
            for current, dirs, files in os.walk(top):
                for entry in dirs + files:
                    full = os.path.join(current, entry)
                    try:
                        st = os.stat(full)
                        entries.append((os.path.relpath(full, top), st.st_size, st.st_mtime_ns))
                    except OSError:
                        entries.append((os.path.relpath(full, top), -1, -1))
        seen[name] = (os.path.isdir(top), sorted(entries))
    return seen


def registry_subkeys():
    """Everything under HKCU\\Software\\TechCabana (Windows): every subkey, at any
    depth, with every value's name, type and data, as a sorted list; None where
    there is no registry or the key does not exist. Values, not only key names: a
    native `QSettings(org, app)` writes VALUES into keys that already exist (the
    legacy UtilityTool ones), which a names-only listing cannot see (review gate,
    batch 8)."""
    if os.name != "nt":
        return None
    import winreg

    def walk(path):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            subkeys, values, _ = winreg.QueryInfoKey(key)
            found = [(path, None, None, None)]
            for i in range(values):
                name, data, kind = winreg.EnumValue(key, i)
                found.append((path, name, kind, repr(data)))
            for i in range(subkeys):
                found.extend(walk(path + "\\" + winreg.EnumKey(key, i)))
            return found
    try:
        return sorted(walk("Software\\TechCabana"), key=repr)
    except FileNotFoundError:
        return None


# --- which scheduler the app sees --------------------------------------------------

@pytest.fixture(params=["win32", "darwin"])
def scheduler_os(request, monkeypatch):
    """Pin the platform `utils.scheduler` believes it is on, so a test of what is
    asked of the OS scheduler means the same thing on every machine and both shapes
    (schtasks, launchd) are exercised everywhere. Only the owning module's `sys` is
    swapped. A test parametrizes it indirectly to add "linux"."""
    from utils import scheduler
    monkeypatch.setattr(scheduler, "sys",
                        types.SimpleNamespace(platform=request.param, executable=sys.executable))
    return request.param


# --- the session ------------------------------------------------------------------

class _Wait:
    """One thing a scenario is waiting for."""

    def __init__(self, cond, why, timeout):
        self.cond, self.why, self.deadline = cond, why, time.monotonic() + timeout
        self.seen = False


class UiSession:
    """One isolated boot of the real app. Built by the `ui` fixture."""

    def __init__(self, app, root, monkeypatch):
        self.app, self.root, self._mp = app, root, monkeypatch
        self.window = None
        self.exit_code = None
        self.settings_made = []      # (org, app, fileName) of every QSettings built
        self.scheduler_calls = []    # (kind, args) of every call the stub saw
        self.scheduler_violations = []
        self._catchup_booted_out = False   # launchd: a re-register half done
        self.phases = []             # run_job's phases, in order
        self.run_results = []        # run_job's result dicts
        self.slot_errors = []        # exceptions that escaped a slot / event handler
        self.loop_stalled = None
        self._returned = False
        self._gen = None
        self._wait = None
        self._error = None
        self._done = False
        self._timer = self._dog = None

    # -- what a scenario uses ---------------------------------------------------
    @property
    def tab(self):
        """The Backup page."""
        return self.window.stacked.widget(1)

    def open_page(self, index: int):
        """Show page `index` the way a sidebar click does; returns the page."""
        self.window.go_to_tab(index, animate=False)
        return self.window.stacked.widget(index)

    def until(self, cond, why: str, timeout: float = 30.0) -> _Wait:
        """`yield ui.until(...)`: wait for `cond()`, then one more loop turn."""
        return _Wait(cond, why, timeout)

    def settle_backup_tab(self):
        """A condition: the Backup page has loaded and no worker is running."""
        tab = self.tab
        return lambda: tab._backup_loaded and tab.backup_thread is None

    # -- the real scheduler, replaced ----------------------------------------------
    def _job_ids_now(self) -> set:
        """Ids of the jobs in THIS test's own jobs file (empty if unreadable)."""
        from utils import jobs_store
        try:
            return {job["id"] for job in jobs_store.load_jobs()}
        except Exception:
            return set()

    def _allowed_name(self, name: str) -> bool:
        """Whether `name` is the task / launchd label of a job this test created
        (`Safekeep_Backup_<id>`, `com.techcabana.safekeep.backup.<id>`)."""
        return any(name.endswith("_" + job_id) or name.endswith("." + job_id)
                   for job_id in self._job_ids_now())

    def _scheduled_jobs_now(self) -> int:
        """How many daily / weekly jobs THIS test's own jobs file holds right now."""
        from utils import jobs_store
        try:
            return sum(1 for job in jobs_store.load_jobs()
                       if job.get("schedule") in ("daily", "weekly"))
        except Exception:
            return 0

    def _catchup_allowed(self, name: str, creating: bool) -> bool:
        """Whether the sign-in catch-up task (card 2YDbtx5z) may be touched this way
        NOW. Narrow on purpose: it is created only while the jobs file holds at least
        one scheduled job, and deleted only while it holds none (the last one was
        just removed, or there never was one). Any other call is a violation, so a
        sync that registers it for a manual-only list, or deletes it while a
        scheduled job exists, fails the test. (schtasks replaces with one `/create /f`;
        launchd needs two calls, judged by `fake_launchctl`.)"""
        from utils import scheduler
        if name not in (scheduler.CATCHUP_TASK_NAME, scheduler.LAUNCHD_CATCHUP_LABEL):
            return False
        return (self._scheduled_jobs_now() > 0) == creating

    def _violation(self, message):
        self.scheduler_violations.append(message)
        raise SchedulerViolation(message)

    def fake_run(self, args):
        """Stands in for `scheduler._run` (schtasks)."""
        args = list(args)
        self.scheduler_calls.append(("schtasks", args))
        if args[:2] == ["schtasks", "/query"]:
            return ("/tn" not in args), ""                    # read-only; no task "exists"
        if args[1:2] in (["/delete"], ["/create"]) and "/tn" in args:
            name = args[args.index("/tn") + 1]
            if self._catchup_allowed(name, creating=args[1] == "/create"):
                return (True, "SUCCESS") if args[1] == "/create" else (
                    False, "ERROR: The system cannot find the file specified.")
            if self._allowed_name(name):
                if args[1] == "/delete":
                    return False, "ERROR: The system cannot find the file specified."
                return True, "SUCCESS"
        self._violation(f"schtasks was asked for something the test did not allow: {args}")

    def fake_launchctl(self, args):
        """Stands in for `scheduler._launchctl` (macOS): `bootout <domain> <label>`
        and `bootstrap <domain> <plist>`, for this test's own jobs or the catch-up."""
        args = list(args)
        self.scheduler_calls.append(("launchctl", args))
        if len(args) == 3 and args[0] in ("bootout", "bootstrap"):
            creating = args[0] == "bootstrap"
            label = args[2]
            if creating:
                if not inside(args[2], tempfile.gettempdir()):
                    self._violation(f"launchctl was given a plist outside the temp folder: {args}")
                label = os.path.splitext(os.path.basename(args[2]))[0]
            if self._allowed_name(label) or self._launchd_catchup_allowed(label, creating):
                return (True, "") if creating else (False, "")
        self._violation(f"launchctl was asked for something the test did not allow: {args}")

    def _launchd_catchup_allowed(self, label: str, creating: bool) -> bool:
        """The catch-up rule in launchd's shape. `bootstrap`: only while a scheduled
        job exists. `bootout`: a removal when there is none, otherwise the first half
        of a re-register, which `scheduler_problems` holds to its `bootstrap`; a
        second `bootout` before that is a violation."""
        from utils import scheduler
        if label != scheduler.LAUNCHD_CATCHUP_LABEL:
            return False
        if creating:
            if not self._catchup_allowed(label, creating=True):
                return False
            self._catchup_booted_out = False
            return True
        if self._catchup_booted_out:
            return False
        self._catchup_booted_out = self._scheduled_jobs_now() > 0
        return True

    def scheduler_problems(self) -> list:
        """Every violation so far, plus a catch-up that was booted out while a
        scheduled job existed and never loaded again (that is a deletion)."""
        unfinished = (["the catch-up was booted out while a scheduled job exists and was "
                       "never bootstrapped again"] if self._catchup_booted_out else [])
        return self.scheduler_violations + unfinished

    # -- the settings factory ---------------------------------------------------------
    def make_settings(self, *args):
        """The only `QSettings` the app can build under the fixture: the app's own
        org/app names, an IniFormat file under the temp root, `fileName()` checked."""
        from PySide6 import QtCore
        if len(args) != 2 or not all(isinstance(a, str) for a in args):
            raise IsolationError(f"unexpected QSettings signature {args!r}: the harness only "
                                 "knows (org, app); extend it before the app uses another")
        real = self._real_qsettings
        settings = real(real.Format.IniFormat, real.Scope.UserScope, *args)
        check_inside(settings.fileName(), self.root, f"QSettings{args!r}")
        self.settings_made.append((args[0], args[1], settings.fileName()))
        return settings

    # -- driving the real loop ------------------------------------------------------------
    def run(self, scenario, timeout: float = 90.0) -> None:
        """Boot the real app through `main.main()`, drive `scenario(self)` from
        the real event loop, close the window when it ends, then re-raise whatever
        the scenario (or a slot) raised. `timeout` is the watchdog."""
        import main
        from PySide6 import QtCore, QtWidgets
        session, app = self, self.app

        class SharedApp:
            """Stands in for QtWidgets.QApplication inside `main`: Qt allows one
            application, so constructing it hands back the running one."""
            def __new__(cls, *_args, **_kwargs):
                return app
            instance = staticmethod(QtWidgets.QApplication.instance)

        class WidgetsProxy:
            """`main.QtWidgets` with only QApplication replaced."""
            QApplication = SharedApp

            def __getattr__(self, name):
                return getattr(QtWidgets, name)

        RealWindow = main.MainWindow

        class CapturingWindow(RealWindow):
            """The real MainWindow; remembers itself and schedules the drive."""
            def __init__(self, settings):
                super().__init__(settings)
                session.window = self
                QtCore.QTimer.singleShot(0, lambda: session._start(scenario, timeout))

        names = (app.applicationName(), app.organizationName(), app.applicationVersion())
        self._mp.setattr(main, "QtWidgets", WidgetsProxy())
        self._mp.setattr(main, "MainWindow", CapturingWindow)
        self._mp.setattr(sys, "excepthook", lambda *exc: self.slot_errors.append(exc))
        try:
            self.exit_code = main.main()
        finally:
            self._returned = True
            app.setApplicationName(names[0])
            app.setOrganizationName(names[1])
            app.setApplicationVersion(names[2])
        if self._error is not None:
            raise self._error
        if self.slot_errors:
            kind, value, trace = self.slot_errors[0]
            raise AssertionError(f"{len(self.slot_errors)} exception(s) escaped a Qt slot; "
                                 f"the first: {kind.__name__}: {value}").with_traceback(trace)
        if self.loop_stalled:
            raise UiStall(self.loop_stalled)
        assert self.exit_code == 0, f"app.exec() returned {self.exit_code}"

    def _start(self, scenario, timeout):
        """Runs once, inside the event loop: start the tick and the watchdog."""
        from PySide6 import QtCore
        try:
            gen = scenario(self)
            self._gen = gen if inspect.isgenerator(gen) else iter(())
        except BaseException as exc:
            self._error = exc
            return self._finish()
        self._timer = QtCore.QTimer(self.window)
        self._timer.setInterval(10)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._dog = QtCore.QTimer(self.window)
        self._dog.setSingleShot(True)
        self._dog.timeout.connect(self._watchdog)
        self._dog.start(int(timeout * 1000))

    def _tick(self):
        """One step of the scenario per loop turn."""
        if self._done:
            return
        try:
            wait = self._wait
            if wait is not None and not wait.seen:
                if wait.cond():
                    wait.seen = True          # true now; the loop gets one more turn
                elif time.monotonic() > wait.deadline:
                    raise UiStall(f"timed out waiting for: {wait.why}")
                return
            try:
                self._wait = next(self._gen)  # None = one plain turn
            except StopIteration:
                return self._finish()
            if self._wait is not None and not isinstance(self._wait, _Wait):
                raise TypeError(f"a scenario may yield None or ui.until(...), not {self._wait!r}")
        except BaseException as exc:
            self._error = exc
            self._finish()

    def _watchdog(self):
        """The whole scenario ran out of time."""
        wait = self._wait.why if self._wait is not None else "nothing (between steps)"
        self._error = self._error or UiStall(
            f"the scenario did not finish in time; it was waiting for: {wait}")
        self._finish()

    def _finish(self):
        """Close the window -- what the X button does; the app must then leave its
        loop by itself. If it does not within two seconds, that is recorded and the
        loop is stopped so the test fails instead of hanging."""
        from PySide6 import QtCore, QtWidgets
        self._done = True
        for timer in (self._timer, self._dog):
            if timer is not None:
                timer.stop()
        if self.window is not None and not self.window.isHidden():
            self.window.close()

        def not_exited():
            if self._returned:                 # the loop did end; a late timer must not
                return                         # stop the NEXT test's loop
            self.loop_stalled = ("window.close() did not end the event loop "
                                 "(is a dialog or another window still open?)")
            # exit(), not quit(): quit() first tries to close every window, and a
            # window that refuses to close (the very fault being reported) would
            # keep the loop running forever.
            QtWidgets.QApplication.exit(1)
        QtCore.QTimer.singleShot(2000, not_exited)


@pytest.fixture
def ui(tmp_path, monkeypatch):
    """The isolated, instrumented real app; see the module comment."""
    app = require_qapp()
    from PySide6 import QtCore
    import main
    from tabs import backup_tab  # noqa: F401  (imported so a broken tab fails here)
    from utils import activity, backup_utils, fs_utils, jobs_store, runlog, scheduler

    # --- preconditions: abort the test, never merely log ---------------------------
    if app.platformName() != "offscreen":
        raise IsolationError(f"Qt platform is {app.platformName()!r}, not 'offscreen'")
    temp_base = tempfile.gettempdir()
    root = tmp_path / "ui"
    root.mkdir()
    check_inside(root, temp_base, "the test root")
    check_inside(fs_utils.app_dir(), temp_base, "app_dir()")
    check_inside(jobs_store._locks_dir(), temp_base, "the locks folder")
    check_inside(runlog._logs_dir(), temp_base, "the run-log folder")
    # The launchd branch writes its plist before any call the recorders see.
    check_inside(scheduler.launchd_plist_path("x"), temp_base, "the launchd job plists")
    check_inside(scheduler.launchd_catchup_plist_path(), temp_base, "the launchd catch-up plist")
    real_before, registry_before = snapshot_real_folders(), registry_subkeys()

    session = UiSession(app, root, monkeypatch)
    session.jobs_file = str(root / "backup_jobs.json")
    session.activity_file = str(root / "activity.json")
    monkeypatch.setattr(jobs_store, "JOBS_FILE", session.jobs_file)
    monkeypatch.setattr(activity, "ACTIVITY_FILE", session.activity_file)
    check_inside(jobs_store.JOBS_FILE, root, "the jobs file")
    check_inside(activity.ACTIVITY_FILE, root, "the activity file")

    # --- QSettings: redirect Qt's ini location, then wrap the constructor --------------
    real = QtCore.QSettings
    session._real_qsettings = real
    probe = real(real.Format.IniFormat, real.Scope.UserScope, "probe", "probe").fileName()
    default_path = os.path.dirname(os.path.dirname(probe))   # <path>/<org>/<app>.ini
    settings_root = str(root / "qsettings")
    real.setPath(real.Format.IniFormat, real.Scope.UserScope, settings_root)
    check_inside(real(real.Format.IniFormat, real.Scope.UserScope, "probe", "probe").fileName(),
                 root, "QSettings after setPath")
    monkeypatch.setattr(QtCore, "QSettings", session.make_settings)

    # --- the OS scheduler: a recorder on the OWNING module -------------------------------
    monkeypatch.setattr(scheduler, "_run", session.fake_run)
    monkeypatch.setattr(scheduler, "_launchctl", session.fake_launchctl)

    # --- read-only observers on the engine (the facade is what the tab calls) -------------
    real_run_job = backup_utils.run_job

    def observed_run_job(job, on_progress=None, should_abort=None, on_phase=None, *a, **k):
        """run_job with its phases and result noted on the way through."""
        def phase(name):
            session.phases.append(name)
            if on_phase is not None:
                on_phase(name)
        result = real_run_job(job, on_progress, should_abort, phase, *a, **k)
        session.run_results.append(result)
        return result
    monkeypatch.setattr(backup_utils, "run_job", observed_run_job)

    old_sheet, old_theme = app.styleSheet(), main._ACTIVE_THEME
    try:
        yield session
    finally:
        app.setStyleSheet(old_sheet)
        main._ACTIVE_THEME = old_theme
        real.setPath(real.Format.IniFormat, real.Scope.UserScope, default_path)

    # --- nothing stray: reached only when the test body itself did not raise ---------------
    assert session.scheduler_problems() == [], session.scheduler_problems()
    assert snapshot_real_folders() == real_before, "the real app-data folders changed"
    assert registry_subkeys() == registry_before, "HKCU\\Software\\TechCabana changed"
