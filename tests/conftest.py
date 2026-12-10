# tests/conftest.py
# Keep every test off the real %APPDATA%: the lock files (utils/locks.py) live
# in `<app data>/locks`, and run_job / save_job / record_run all take one.
# Each test gets a fresh, empty locks folder OUTSIDE tmp_path (several tests
# list tmp_path and would otherwise see a stray "locks" directory).
import atexit
import os
import shutil
import tempfile

import pytest

# Fail closed (review gate, batch 3). The fixtures below redirect two names, and
# each test file redirects JOBS_FILE itself; a test that forgets one would write
# the REAL %APPDATA%/Safekeep (jobs file, locks, and since card 52 a log line per
# run). So the whole session's app-data root is a throwaway folder, set BEFORE
# any repo module is imported (jobs_store reads it at import). On Windows that
# is APPDATA; on macOS and Linux `app_dir()` is built from the home folder
# (`~/Library/Application Support/Safekeep`, `~/.config/Safekeep`), which APPDATA
# does not move, so HOME (and XDG_CONFIG_HOME, which Qt reads on Linux) go to the
# same throwaway folder. Windows reads `~` from USERPROFILE, which stays as it is
# (the UI harness and others need the real one to prove it was not touched), so the
# launchd plist paths are redirected on their own below.
_SESSION_APPDATA = tempfile.mkdtemp(prefix="safekeep-tests-")
os.environ["APPDATA"] = _SESSION_APPDATA
if os.name != "nt":
    os.environ["HOME"] = _SESSION_APPDATA
    os.environ["XDG_CONFIG_HOME"] = os.path.join(_SESSION_APPDATA, ".config")
atexit.register(shutil.rmtree, _SESSION_APPDATA, ignore_errors=True)

# Card QEKju5pw: NO test may raise a real desktop notification. Many tests run a
# failing job through `main._run_headless_job` (in this process or in a child
# `python main.py --run-backup-job`), and a failed scheduled run notifies. The
# kill switch is an environment variable so a child process inherits it; the
# notifier's own tests remove it for one test at a time and replace the one
# process-spawning seam (see `no_real_notification` below).
os.environ["SAFEKEEP_NO_NOTIFY"] = "1"


def _inside(path: str, root: str) -> bool:
    """Whether `path` is `root` or below it, links resolved and case folded."""
    path = os.path.normcase(os.path.realpath(path))
    root = os.path.normcase(os.path.realpath(root))
    return path == root or path.startswith(root + os.sep)


# A precondition, not an action: if the redirect above did not take (a platform
# whose app-data folder is derived some other way), stop the whole session before
# any test can write the real folder.
from utils import fs_utils  # noqa: E402

_resolved = fs_utils.app_dir_for(fs_utils.APP_NAME)
assert _inside(_resolved, _SESSION_APPDATA), (
    f"tests would use the real app-data folder {_resolved!r}, not a folder under "
    f"{_SESSION_APPDATA!r}")
if os.name != "nt":
    assert _inside(os.path.expanduser("~"), _SESSION_APPDATA), os.path.expanduser("~")

from utils import copying, jobs_store, restore_test, runlog, scheduler  # noqa: E402

assert _inside(jobs_store.JOBS_FILE, _SESSION_APPDATA), jobs_store.JOBS_FILE

# The macOS branch of the scheduler writes its plist BEFORE it calls launchctl, so
# the process guard further down cannot stop a file landing in the real
# `~/Library/LaunchAgents` (it happened on Windows, from a harness that forced the
# branch). Any plist path under the real `~/Library` goes to the session's throwaway
# folder instead; a test that points `expanduser` at its own folder is left alone.
# Replaced once, on the module, so a test's `monkeypatch.undo()` cannot remove it.
_REAL_LIBRARY = os.path.join(os.path.expanduser("~"), "Library")
_LAUNCH_AGENTS = os.path.join(_SESSION_APPDATA, "LaunchAgents")


def _away_from_the_real_home(real_path_function):
    """`real_path_function`, with a result under the real `~/Library` redirected."""
    def redirected(*args, **kwargs):
        path = real_path_function(*args, **kwargs)
        if _inside(path, _REAL_LIBRARY):
            return os.path.join(_LAUNCH_AGENTS, os.path.basename(path))
        return path
    return redirected


for _name in ("launchd_plist_path", "launchd_catchup_plist_path"):
    setattr(scheduler, _name, _away_from_the_real_home(getattr(scheduler, _name)))


@pytest.fixture(autouse=True)
def no_real_notification(monkeypatch):
    """Second line of defence behind the kill switch above: the one place the
    notifier spawns a process (`utils.notify._run_process`) fails the test if it
    is ever reached, so an unset switch or a test that clears it by mistake
    raises an error instead of a toast on the owner's desktop. A test of the
    notifier replaces it with a recorder of its own."""
    from utils import notify

    attempts = []

    def refuse(argv, env, timeout):
        # Recorded AND raised: `notify` swallows every exception (by design), so
        # raising alone would let the attempt pass unnoticed; the teardown fails.
        attempts.append(list(argv[:1]))
        raise AssertionError(f"a test tried to launch a real notification: {argv[:1]}")
    monkeypatch.setattr(notify, "_run_process", refuse)
    yield
    assert attempts == [], f"a test launched a real notification: {attempts}"


class _SchedulerProcessGuard:
    """Stands in for `utils.scheduler.subprocess`: every attribute is the real
    module's except `run`, which records the attempt and raises."""

    def __init__(self, real, attempts):
        self._real, self._attempts = real, attempts

    def __getattr__(self, name):
        return getattr(self._real, name)

    def run(self, args, *_args, **_kwargs):
        """Refuse to spawn `schtasks` / `launchctl`; remember who asked."""
        self._attempts.append(list(args)[:4])
        raise AssertionError(f"a test reached the real OS scheduler: {list(args)[:4]}")


@pytest.fixture(autouse=True)
def no_real_scheduler(monkeypatch):
    """No test may reach the REAL `schtasks` or `launchctl` (review gate, batch 8).

    Tests stub `utils.scheduler._run` (schtasks), but `register_task`,
    `sync_catchup_task` and friends take the launchd branch on a Mac, where a
    `_run` stub is never reached and `launchctl bootout gui/<uid> <label>` runs for
    real -- the HOME redirect above moves the plist files, not the launchd domain,
    so it would unload the owner's own agent. This guard sits under BOTH branches,
    on the one module attribute they spawn through. Recorded AND raised, because
    `sync_catchup_task` swallows every exception by contract; the teardown fails.
    A test that stubs `_run` / `_launchctl` never reaches it."""
    from utils import scheduler

    attempts = []
    monkeypatch.setattr(scheduler, "subprocess", _SchedulerProcessGuard(scheduler.subprocess, attempts))
    yield
    assert attempts == [], f"a test reached the real OS scheduler: {attempts}"


@pytest.fixture(autouse=True)
def isolated_locks_dir(tmp_path_factory, monkeypatch):
    """Point backup_utils at a throwaway locks folder and return its path."""
    path = tmp_path_factory.mktemp("locks")
    monkeypatch.setattr(jobs_store, "_locks_dir", lambda: str(path))
    return path


@pytest.fixture(autouse=True)
def isolated_logs_dir(tmp_path_factory, monkeypatch):
    """Point the run log (utils/runlog.py) at a throwaway folder.

    run_job appends a line per run to `<app data>/logs`; without this every test
    that runs a job would write into the REAL %APPDATA%/Safekeep/logs.
    """
    path = tmp_path_factory.mktemp("logs")
    monkeypatch.setattr(runlog, "_logs_dir", lambda: str(path))
    return path


@pytest.fixture(autouse=True)
def no_automatic_restore_test(request):
    """Switch off the test restore that follows a saved job's first backup
    (card 0Bv7mvB3) for every test file but the one that tests it.

    Without this, every older test that saves a job and runs it would get one
    extra run-log line, one extra sentence in the message and a stored
    `last_restore_test` it knows nothing about. A module opts back in by setting
    `AUTO_RESTORE_TEST = True` at module level (tests/test_restore_test.py).
    """
    if getattr(request.module, "AUTO_RESTORE_TEST", False):
        yield
        return
    # Assigned and restored by hand, not through `monkeypatch`: some older tests
    # call `monkeypatch.undo()` mid-test, which would switch the test restore
    # back on in the middle of a run.
    original = restore_test.automatic
    restore_test.automatic = lambda *args, **kwargs: None
    try:
        yield
    finally:
        restore_test.automatic = original


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch):
    """Skip the half-second wait before the retry pass (utils/copying.py).

    Tests that skip files would each sleep it; the ones that care about the
    pass replace `copying._retry_pause` with a hook of their own instead.
    """
    monkeypatch.setattr(copying, "RETRY_PAUSE_SECONDS", 0)


@pytest.fixture(scope="session", autouse=True)
def clear_read_only_debris(tmp_path_factory):
    """At session end, clear the read-only mark on every file under this run's
    temp folder (card fEC32w6P).

    Finished versions are read-only, so a test's `tmp_path` ends the session
    full of read-only files, and a folder like that can make the NEXT run's
    temp-folder rotation fail loudly or leave debris. Clearing the mark lets
    pytest delete it like any other folder. Links and junctions are never
    followed, so nothing outside the temp folder is touched.
    """
    yield
    import stat
    from utils.fs_utils import _is_link_like, long_path
    stack = [str(tmp_path_factory.getbasetemp())]
    while stack:
        try:
            with os.scandir(long_path(stack.pop())) as entries:
                listing = list(entries)
        except OSError:
            continue
        for entry in listing:
            try:
                if _is_link_like(entry):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                else:
                    mode = stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode)
                    os.chmod(entry.path, mode | stat.S_IWUSR)
            except OSError:
                pass
