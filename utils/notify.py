# utils/notify.py
"""Failures are loud, part 1 (card QEKju5pw): a desktop notification from a
scheduled or catch-up run that went wrong. Qt-free; no new dependency.

Why it exists. A scheduled backup runs with nobody at the machine: a failure
printed one line and exited 1, which Task Scheduler swallows. Silence is never
success, so the END of such a run raises one notification, from the headless
process itself -- it does not need the app to be running.

**What notifies** (`notify_run`, judged AFTER `record_run`, so the stored status is
what is read -- `utils/status.py` is the one source of the words):

    | The run ended as ...                              | Notification              |
    |---------------------------------------------------|---------------------------|
    | failed, or the job reads Interrupted              | "<name> needs attention"  |
    | ok, but files were skipped (`ok_skipped`)         | "<name> finished with a note" |
    | ok, ok_changed, ok_links, ok_pruning_held         | none (quiet notes: stderr |
    |                                                   | and the Backup page)      |
    | cancelled (the person stopped it)                 | none                      |
    | the backup drive is not connected                 | none: an unplugged        |
    |  (`waiting_for_drive`)                            | removable drive is normal; |
    |                                                   | once past interval + grace |
    |                                                   | the banner shows it as     |
    |                                                   | overdue (utils/attention)  |
    | refused as busy                                   | none (nothing ran)        |
    | any manual (GUI) run                              | none: the person is looking|
    | the jobs file is damaged, so nothing ran          | "backups cannot run"      |
    |  (`notify_jobs_damaged`; exit 3)                  | (constant text)           |
    | failed, but the result could not be recorded      | "<name> needs attention"  |
    |  (`notify_unrecorded`: judged from the result)    |                           |

Only the triggers `scheduled` and `catchup` notify. An interruption the run
itself replaced (the previous run died, this one finished fine) is not announced:
the status after the record is Protected, and the `[WARN]` line plus the run log
already say so.

**The mechanism** is a Windows toast raised by a short Windows PowerShell 5.1
script (the WinRT `ToastNotificationManager`); macOS `osascript`; Linux does
nothing and says False. SECURITY: a job name and a failure reason are user and
file controlled text. They are NEVER part of the command line or of the script
text: they travel in two environment variables of the child process, and the
(constant) script reads them, XML-escapes them (`SecurityElement.Escape`) and
builds the toast XML from the escaped values only. On macOS they are `argv`
items of an AppleScript `on run argv`, never part of the script.

`notify` never raises, never prints (a headless run's stdout and exit code are
exactly what they were), waits at most `TOAST_TIMEOUT` seconds, and a failure is
one line in `<app data>/logs/notify.log` that carries no job name or path.
`SAFEKEEP_NO_NOTIFY=1` switches it off (the test suite sets it for the whole
session, and every child process inherits it, so no test can raise a toast).

**Catch-up** runs several jobs in one process; `batch()` caps it at
`BATCH_LIMIT` toasts, folds the rest into one "N more backups need attention".

UNVERIFIED on a real desktop: the toast appearing on screen, and the macOS path.
Try it: `python -c "from utils.notify import notify; print(notify('Safekeep test',
'This is a test notification.'))"`.
"""
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from typing import Dict, List, Optional

from utils import runlog
from utils.jobs_store import job_skipped_sample, run_cancelled, run_counts
from utils.status import FAILED, job_status

NO_NOTIFY_ENV = "SAFEKEEP_NO_NOTIFY"
TITLE_ENV = "SAFEKEEP_TOAST_TITLE"
TEXT_ENV = "SAFEKEEP_TOAST_TEXT"

# Only unattended runs notify: a manual run has the person looking at the window.
NOTIFY_TRIGGERS = ("scheduled", "catchup")

NAME_MAX = 60          # a job name inside a title
TITLE_MAX = 120
MESSAGE_MAX = 200      # the reason a toast carries, one line
TOAST_TIMEOUT = 15     # seconds; the run is never delayed longer than this
BATCH_LIMIT = 3        # toasts per catch-up process before the rest are folded
LOG_NAME = "notify.log"
LOG_MAX_BYTES = 32 * 1024
LOG_KEEP_LINES = 50

# Windows PowerShell's own AppUserModelID (`FOLDERID_System` + its exe path). It
# is registered by every Windows 10/11 Start menu, which is why a toast sent
# under it is shown without Safekeep registering anything (no registry write).
# The toast therefore reads "Windows PowerShell" as its source. UNVERIFIED here.
POWERSHELL_AUMID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

# The script, in two parts so the first can be tested alone: BUILD makes the
# toast XML from the two escaped environment values and touches no notification
# API; SHOW is the only part that can put anything on screen. Single quotes only
# (no double quote to escape on the command line), one statement per line joined
# by `;` so `-Command` sees one line. It holds NO user text.
_BUILD = (
    "$ErrorActionPreference = 'Stop'; "
    f"$t = [System.Security.SecurityElement]::Escape($env:{TITLE_ENV}); "
    f"$m = [System.Security.SecurityElement]::Escape($env:{TEXT_ENV}); "
    "[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]; "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    "$xml.LoadXml(('<toast><visual><binding template=''ToastGeneric''>"
    "<text>{0}</text><text>{1}</text></binding></visual></toast>' -f $t, $m)); "
)
_SHOW = (
    "[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]; "
    "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
    f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{POWERSHELL_AUMID}').Show($toast); "
    "exit 0"
)
TOAST_SCRIPT = _BUILD + _SHOW


# ---------------------------------------------------------------------------
# Text: one line, no control characters, no absolute path
# ---------------------------------------------------------------------------

# An absolute path in a sentence: a drive path, a UNC path or a POSIX one. A
# folder name may hold spaces ("C:\Users\Jane Doe\...", "/Users/Jane Doe/..."), so
# every segment FOLLOWED by a separator may contain them; only the last segment
# stops at whitespace (review gate, batch 8: a profile folder with a space used to
# end the match there and put the rest of the tree, user name included, in the
# toast). An inner segment never holds ':' or ',' so the match cannot run on into
# the next drive path or a list. Windows inner separators are backslashes only.
_PATH = re.compile(
    r"""(?:(?:[A-Za-z]:[\\/]|\\\\[^\s\\/]+[\\/])(?:[^\\\n"'<>|:,]*\\)*[^\s\\/"'<>|]*"""
    r"""|(?<![\w.:/])/+(?=[^\s/])(?:[^/\n"'<>|:,]*/)*[^\s/"'<>|]*)""")
_TAIL_PUNCTUATION = ".,;:!?)]"


def _basename(match: "re.Match") -> str:
    """A matched absolute path reduced to its last component (and any sentence
    punctuation that followed it), so a toast never names a folder tree."""
    text = match.group(0)
    tail = ""
    while text and text[-1] in _TAIL_PUNCTUATION:
        tail, text = text[-1] + tail, text[:-1]
    parts = [part for part in re.split(r"[\\/]+", text) if part]
    return (parts[-1] if parts else "") + tail


def scrub_paths(text: str) -> str:
    """`text` with every absolute path replaced by its last component."""
    return _PATH.sub(_basename, text)


def clean_text(value, limit: int) -> str:
    """`value` as ONE line of at most `limit` characters: newlines, control
    characters, bidi overrides and lone surrogates become spaces, runs of spaces
    collapse, and an over-long text ends in "...". Never raises."""
    text = "" if value is None else str(value)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:max(limit - 3, 0)].rstrip() + "..."
    return text


def toast_env(title: str, message: str) -> Dict[str, str]:
    """The two environment variables that carry a toast's text to the script:
    exactly `TITLE_ENV` and `TEXT_ENV`, cleaned and capped, never empty (an empty
    variable does not exist on Windows). The ONLY place the text goes."""
    return {TITLE_ENV: clean_text(title, TITLE_MAX) or "Safekeep",
            TEXT_ENV: clean_text(message, MESSAGE_MAX) or "Safekeep needs your attention."}


# ---------------------------------------------------------------------------
# The platform calls
# ---------------------------------------------------------------------------

def powershell_path() -> str:
    """Windows PowerShell 5.1 by its full system path (not a PATH lookup), or the
    bare name when `SystemRoot` is not usable."""
    root = os.environ.get("SystemRoot") or os.environ.get("windir")
    if root:
        candidate = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        if os.path.isfile(candidate):
            return candidate
    return "powershell.exe"


def toast_command() -> List[str]:
    """The Windows command line: constant, with no user text in it. (No
    `-ExecutionPolicy`: that only governs script files, and `-Command` runs inline
    text.)"""
    return [powershell_path(), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
            "-Command", TOAST_SCRIPT]


def mac_command(title: str, message: str) -> List[str]:
    """The macOS command line: the AppleScript is constant and the text rides as
    `argv` items 1 and 2, so it is never parsed as script. UNVERIFIED (no Mac)."""
    return ["osascript", "-e", "on run argv",
            "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e", "end run", title, message]


def _run_process(argv: List[str], env: Optional[Dict[str, str]], timeout: float) -> int:
    """Run `argv` hidden and return its exit code. THE seam: the one place a
    process is spawned, so tests replace it with a recorder that fails if the real
    PowerShell would have been launched."""
    completed = subprocess.run(
        argv, env=env, timeout=timeout, capture_output=True, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return completed.returncode


def _log(line: str) -> None:
    """One line to `<app data>/logs/notify.log`, newest kept; never raises, never
    prints. Carries no job name and no path."""
    try:
        folder = runlog._logs_dir()
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, LOG_NAME)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {clean_text(line, 200)}\n")
        if os.path.getsize(path) > LOG_MAX_BYTES:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                lines = handle.readlines()[-LOG_KEEP_LINES:]
            with open(path, "w", encoding="utf-8") as handle:
                handle.writelines(lines)
    except Exception:  # a log line is a courtesy
        pass


def notify(title: str, message: str) -> bool:
    """Raise one desktop notification; True when it was handed to the OS.

    Never raises, never prints. A missing PowerShell, a non-zero exit, a timeout,
    an unsupported platform or `SAFEKEEP_NO_NOTIFY` all return False.
    """
    try:
        if os.environ.get(NO_NOTIFY_ENV):
            return False
        text = toast_env(title, message)
        if sys.platform == "win32":
            argv, env = toast_command(), dict(os.environ, **text)
        elif sys.platform == "darwin":
            argv, env = mac_command(text[TITLE_ENV], text[TEXT_ENV]), None
        else:
            return False
        code = _run_process(argv, env, TOAST_TIMEOUT)
        if code != 0:
            _log(f"the notifier exited with code {code}")
            return False
        return True
    except Exception as exc:
        _log(f"the notifier failed: {type(exc).__name__}")
        return False


# ---------------------------------------------------------------------------
# A catch-up raises at most BATCH_LIMIT toasts
# ---------------------------------------------------------------------------

_batch: Optional[Dict[str, int]] = None


@contextmanager
def batch(limit: int = BATCH_LIMIT):
    """While active, `deliver` sends at most `limit` toasts and counts the rest;
    on exit one "N more backups need attention" toast is raised for them. Used by
    `--catch-up`, which runs many jobs in one process."""
    global _batch
    _batch = {"limit": limit, "sent": 0, "more": 0}
    try:
        yield
    finally:
        state, _batch = _batch, None
        if state and state["more"]:
            count = state["more"]
            notify(f"Safekeep: {count} more backups need attention",
                   "Open Safekeep to see which ones.")


def deliver(title: str, message: str) -> bool:
    """`notify`, subject to the active `batch` limit (a folded toast is not sent
    and returns False)."""
    if _batch is not None:
        if _batch["sent"] >= _batch["limit"]:
            _batch["more"] += 1
            return False
        _batch["sent"] += 1
    return notify(title, message)


# ---------------------------------------------------------------------------
# Deciding whether a run is worth a notification
# ---------------------------------------------------------------------------

def _job_name(job) -> str:
    """How a job reads in a title: its name (cleaned and capped), else "A backup"."""
    name = clean_text(job.get("name") if isinstance(job, dict) else "", NAME_MAX)
    return name or "A backup"


def _skipped_sentence(job: Dict, count: int) -> str:
    """"3 files were not copied: a.txt, b.txt and 1 more." from the stored sample
    (file names only, never a path)."""
    names = [clean_text(name, 80) for name in job_skipped_sample(job)]
    names = [name for name in names if name]
    head = "1 file was not copied" if count == 1 else f"{count} files were not copied"
    if not names:
        return head + "."
    more = count - len(names)
    return f"{head}: {', '.join(names)}" + (f" and {more} more." if more > 0 else ".")


JOBS_DAMAGED_TITLE = "Safekeep: backups cannot run"
JOBS_DAMAGED_TEXT = "The list of backups is damaged, so nothing was backed up. Open Safekeep to restore it."


def notify_jobs_damaged(trigger: str) -> bool:
    """A scheduled or catch-up run found the jobs file damaged and ran nothing.

    Every backup stops until the person opens the app, and the window's banner
    cannot say so (it reads the same damaged file), so this is the loudest case
    of all: one toast per such run, with constant text (no name, no path). Review
    gate, batch 8: `--run-backup-job` and `--catch-up` used to exit 3 in silence.
    Never raises."""
    try:
        if trigger not in NOTIFY_TRIGGERS:
            return False
        return deliver(JOBS_DAMAGED_TITLE, JOBS_DAMAGED_TEXT)
    except Exception as exc:
        _log(f"could not raise the damaged-jobs notification: {type(exc).__name__}")
        return False


def notify_unrecorded(job: Dict, result: Dict, trigger: str) -> bool:
    """A run FAILED but its result could not be written to the jobs file (the
    jobs-file lock timed out, or the file broke meanwhile), so the stored status
    still reads the previous outcome and `notify_run` would stay quiet. Judged
    from the run's own result instead: the job's name and the run's message (paths
    reduced to their last name). An ok, cancelled or busy run raises nothing.
    Review gate, batch 8. Never raises."""
    try:
        if trigger not in NOTIFY_TRIGGERS or not isinstance(result, dict):
            return False
        if result.get("ok") or result.get("busy") or run_cancelled(result):
            return False
        reason = clean_text(scrub_paths(str(result.get("message") or "")), MESSAGE_MAX)
        return deliver(f"Safekeep: {_job_name(job)} needs attention",
                       reason or "The last backup failed.")
    except Exception as exc:
        _log(f"could not judge an unrecorded run: {type(exc).__name__}")
        return False


def notify_run(job: Dict, result: Dict, now: datetime, trigger: str) -> bool:
    """Raise a notification for a finished headless run when it is worth one (see
    the module table); True when one was handed to the OS.

    `job` is the job AS STORED after `record_run` and `now` an aware UTC time, so
    `status.job_status` reads what the person will see everywhere else. Never
    raises. Disk is read for the status's version list: this is a headless
    process, never the UI thread.
    """
    try:
        if trigger not in NOTIFY_TRIGGERS or not isinstance(result, dict):
            return False
        if result.get("busy") or run_cancelled(result):
            return False
        name = _job_name(job)
        state = job_status(job, now)
        if state.state == FAILED:
            reason = clean_text(scrub_paths(state.reason), MESSAGE_MAX)
            return deliver(f"Safekeep: {name} needs attention", reason)
        skipped = run_counts(result)[0] if result.get("ok") else 0
        if skipped:
            sentence = scrub_paths(_skipped_sentence(job, skipped))
            return deliver(f"Safekeep: {name} finished with a note", sentence)
        return False
    except Exception as exc:
        _log(f"could not judge a run for a notification: {type(exc).__name__}")
        return False
