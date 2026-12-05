# utils/status.py
"""One status per backup job (card yKqZkEXM): Protected, Overdue, Failed, Not
verified, Never run, Waiting for drive (and Running while a backup is under way).

Qt-free, and the ONLY place these words and their rules live. The Backup page's
Protection column reads it now; the Home sentence, the logon catch-up
(`--catch-up`) and the notifications read it next, so they cannot disagree.
Nothing here writes anything or calls the clock: `now` is an argument.

    job_status(job, now, *, versions=None) -> Status

`now` is an aware UTC datetime (a naive one is taken to be UTC). `versions` is
what `versions.ordered_summaries(job)` returns -- `[(stamp, trailer summary or
None), ...]`, oldest first. When it is None the function reads the disk itself
(one scandir of the job's target plus one small tail read per version); the Qt
UI must never do that on its own thread, so it reads the list in its worker and
passes it in. An EMPTY list is not evidence that the backups are gone (an
unplugged drive lists empty): it means "no version information", and the status
is then worked out from the job's own record.

What "last good backup" means, first match wins:
  1. the job's `last_finished_utc` (written with every ok run, card ved3wVOQ);
  2. the newest listed version's trailer `finished_utc` (or, for a version with
     none, the local time its name states);
  3. only for a job from an older build, its `last_run` -- when `last_result` is
     ok, read as local time, DST-safe.
A failed or cancelled attempt never moves it, so a job whose last night failed
still knows when it was last protected.

Precedence, first row that applies wins (each row has a test):

    | # | Condition                                                       | State             |
    |---|-----------------------------------------------------------------|-------------------|
    | a | a `running` marker whose owner is alive                         | running           |
    | b | the last attempt was interrupted (marker with a dead owner, or  | failed            |
    |   | `last_result` starting "interrupted")                           | (cause interrupted)|
    | c | the last attempt failed, and its cause is `target_unavailable`  | waiting_for_drive |
    |   | the last attempt failed, any other cause                        | failed            |
    | d | the last attempt was cancelled: NOT an input. Decide as if it   | (continues below, |
    |   | had not happened, and add "The last attempt was cancelled."     |  adds a sentence) |
    | e | no good backup is known                                         | never_run         |
    | f | the newest backup is not verified (manifest has no verified     | not_verified      |
    |   | trailer, verification off, or a legacy version)                 |                   |
    | g | scheduled, and age > interval + grace                           | overdue           |
    | h | otherwise                                                       | protected         |

A manual-only job (schedule "manual", missing or unknown, exactly as the
scheduler reads it) never reaches g. It is `protected` if verified, in the neutral
`info` severity: nobody promised it a schedule, so it is not coloured green, and
its reason says how old the last backup is.

"Waiting for drive" is the one cause `target_unavailable`: the pre-flight refusal
"The target drive is not available" (the drive's root does not exist) and a drive
that went away mid-copy (`TargetWriteFailed` classifies WinError 3, 21, 53, 64,
67 and ENOENT/ESTALE as it). Everything else is a real fault the person can act
on, so it stays Failed: `no_space` (full disk), `path_too_long`, `file_too_large`,
`no_permission`, `target_write_failed`, `source_unavailable`, `source_incomplete`,
a verification failure, and the volume check "not the same drive as before"
(a DIFFERENT drive is connected, which needs a decision, not patience).

Facts the consumers read besides the words: `last_good`, `age`, `overdue_by`
(set whenever a scheduled job's last good backup is past due, including under a
Failed or Waiting-for-drive state, so a notification can escalate a drive that
has been missing for ten days), `cause`, `severity`, `needs_attention`, `manual`.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Dict, Optional, Sequence, Tuple

from utils import runner
from utils.copying import TARGET_CAUSES
from utils.fs_utils import short_when
from utils.jobs_store import (FINISHED_UTC_FORMAT, job_cause, job_result, job_running,
                              job_verify_mode, result_is_cancelled, result_is_ok,
                              valid_finished_utc)
from utils.preflight import TARGET_MISSING_PREFIX
from utils.versions import ordered_summaries, version_datetime


# ---------------------------------------------------------------------------
# States
# ---------------------------------------------------------------------------

PROTECTED = "protected"
OVERDUE = "overdue"
FAILED = "failed"
NOT_VERIFIED = "not_verified"
NEVER_RUN = "never_run"
WAITING_FOR_DRIVE = "waiting_for_drive"
RUNNING = "running"

# state -> (chip label, severity, needs attention). The one table the words,
# the colour class and "should this interrupt anybody" are read from.
# Severity: ok = green, info = neutral, warn = amber, error = red. Waiting for
# drive and Never run do not need attention: an unplugged removable drive and a
# job nobody has run yet are ordinary, and a notification must not nag for them.
_STATE_INFO = {
    PROTECTED: ("Protected", "ok", False),
    OVERDUE: ("Overdue", "warn", True),
    FAILED: ("Failed", "error", True),
    NOT_VERIFIED: ("Not verified", "warn", True),
    NEVER_RUN: ("Never run", "info", False),
    WAITING_FOR_DRIVE: ("Waiting for drive", "warn", False),
    RUNNING: ("Running", "info", False),
}

ZERO = timedelta(0)

# The failure cause that means "the backup drive is not connected".
DRIVE_CAUSE = "target_unavailable"

# The longest failure sentence quoted in a reason (the stored message can run to
# several sentences and a list of file paths).
REASON_MAX = 200


@dataclass(frozen=True)
class Status:
    """One job's status. Immutable; see the module docstring for each field."""
    state: str
    label: str
    reason: str
    severity: str
    needs_attention: bool
    last_good: Optional[datetime]       # aware UTC, or None
    age: Optional[timedelta]            # now - last_good, never negative
    overdue_by: Optional[timedelta]     # how far past due (age - interval), else None
    cause: Optional[str]                # failure cause code, or None
    manual: bool                        # the job has no schedule


# ---------------------------------------------------------------------------
# Schedule: ONE definition of "due", shared with the logon catch-up
# ---------------------------------------------------------------------------
# The catch-up (`--catch-up`) and every other reader of "is this backup late"
# must call `schedule_interval` / `overdue_grace` / `is_overdue`; never re-derive.

SCHEDULE_INTERVALS = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}

# A backup is not late the moment its interval ends: the task has not had a
# chance (a laptop wakes, logs on and catches up minutes later; a run takes a
# while). Grace is the larger of two hours and a tenth of the interval, so a
# daily job reads Overdue after 26 h 24 min and a weekly one after 7 d 16 h 48 min.
# The same threshold decides the status and `is_overdue`, so the Backup page and
# the catch-up agree about the same job at the same second.
MIN_GRACE = timedelta(hours=2)
GRACE_FRACTION = 0.10


def schedule_interval(job: Dict) -> Optional[timedelta]:
    """How often `job` is meant to back up: 24 h for daily, 7 d for weekly, None
    for manual -- and for a missing or unknown schedule, which is how the
    scheduler reads it (it registers no task for anything but daily/weekly)."""
    schedule = job.get("schedule") if isinstance(job, dict) else None
    return SCHEDULE_INTERVALS.get(schedule) if isinstance(schedule, str) else None


def overdue_grace(interval: timedelta) -> timedelta:
    """The slack allowed past `interval` before a backup is late."""
    return max(MIN_GRACE, interval * GRACE_FRACTION)


def is_overdue(job: Dict, now: datetime, last_good: Optional[datetime]) -> Tuple[bool, timedelta]:
    """`(overdue, by)`: True when `job` is scheduled and `last_good` is older than
    its interval plus grace (strictly: exactly at the threshold is not late).

    `by` is how long past DUE it is (age minus the interval, grace not
    subtracted -- the number a person can picture), `ZERO` when not overdue.
    A manual job, or one with no good backup, is never overdue. A `last_good` in
    the future (the clock was set back) counts as age 0.
    """
    interval = schedule_interval(job)
    if interval is None or last_good is None:
        return False, ZERO
    age = max(_as_utc(now) - _as_utc(last_good), ZERO)
    if age <= interval + overdue_grace(interval):
        return False, ZERO
    return True, age - interval


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

# None = the machine's own zone. A seam: tests set a fixed zone, because a
# machine-local conversion cannot be pinned (and Windows has no `tzset`).
_LOCAL_TZ: Optional[tzinfo] = None


def _as_utc(moment: datetime) -> datetime:
    """`moment` as aware UTC; a naive value is taken to be UTC already."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _local_to_utc(naive: datetime) -> datetime:
    """A naive LOCAL wall-clock time as aware UTC. The system zone decides DST
    (a time in the repeated autumn hour takes its first reading, one in the
    skipped spring hour is shifted forward), never a fixed offset."""
    if _LOCAL_TZ is not None:
        return naive.replace(tzinfo=_LOCAL_TZ).astimezone(timezone.utc)
    return naive.astimezone(timezone.utc)


def _parse_local(text) -> Optional[datetime]:
    """A stored local ISO time (`last_run`, a marker's `since`) as aware UTC, or
    None for anything that is not one. Never raises."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
        return _as_utc(moment) if moment.tzinfo else _local_to_utc(moment)
    except (ValueError, OverflowError, OSError):
        return None


def _parse_finished(text) -> Optional[datetime]:
    """A `FINISHED_UTC_FORMAT` string as aware UTC; None if it is not a valid one."""
    valid = valid_finished_utc(text)
    if valid is None:
        return None
    return datetime.strptime(valid, FINISHED_UTC_FORMAT).replace(tzinfo=timezone.utc)


def _plural(count: int, unit: str) -> str:
    """"1 hour", "2 hours"."""
    return f"{count} {unit}" if count == 1 else f"{count} {unit}s"


def human_duration(span: timedelta) -> str:
    """`span` in the one unit a person would say, rounded DOWN (a figure that is
    too small never claims more time than passed): "less than a minute",
    "5 minutes", "1 hour", "3 hours", "2 days", "10 days", then, from 14 days,
    the nearest "about 3 weeks", from 60 days "about 2 months", from 730 days
    "about 2 years". A negative span reads as zero."""
    seconds = max(span.total_seconds(), 0)
    if seconds < 60:
        return "less than a minute"
    if seconds < 3600:
        return _plural(int(seconds // 60), "minute")
    if seconds < 86400:
        return _plural(int(seconds // 3600), "hour")
    days = seconds / 86400
    if days < 14:
        return _plural(int(days), "day")
    if days < 60:
        return f"about {round(days / 7)} weeks"
    if days < 730:
        return f"about {round(days / 30.4)} months"
    return f"about {round(days / 365)} years"


def _ago(span: timedelta) -> str:
    """"3 hours ago"."""
    return f"{human_duration(span)} ago"


def _day(moment: datetime, now: datetime) -> str:
    """`moment` as a short local date, "10 Dec" (with the year when it is not this one)."""
    local = moment.astimezone(_LOCAL_TZ)
    here = now.astimezone(_LOCAL_TZ)
    text = f"{local.day} {local:%b}"
    return text if local.year == here.year else f"{text} {local.year}"


# ---------------------------------------------------------------------------
# Reading the job
# ---------------------------------------------------------------------------

def _read_versions(job: Dict) -> list:
    """The job's versions straight from disk (`versions.ordered_summaries`), or
    [] when the target cannot be listed. The only disk read in this module, and
    only when the caller passed no `versions`."""
    try:
        return ordered_summaries(job)
    except (KeyError, TypeError, OSError):
        return []


def _newest(versions) -> Optional[Tuple[str, Optional[Dict]]]:
    """The newest well-formed `(stamp, summary)` entry of `versions`, or None."""
    try:
        for entry in reversed(list(versions)):
            if (isinstance(entry, (tuple, list)) and len(entry) == 2
                    and isinstance(entry[0], str)
                    and (entry[1] is None or isinstance(entry[1], dict))):
                return entry[0], entry[1]
    except TypeError:
        pass
    return None


def _version_finish(entry) -> Optional[datetime]:
    """When version `entry` finished: its trailer's UTC time, else the local time
    its name states (a version made before trailers carried one)."""
    stamp, summary = entry
    finished = _parse_finished((summary or {}).get("finished_utc"))
    if finished is not None:
        return finished
    named = version_datetime(stamp)
    if named is None:
        return None
    try:
        return _local_to_utc(named)
    except (ValueError, OverflowError, OSError):
        return None


def _failure_sentence(result: str, cause: Optional[str]) -> str:
    """One plain sentence for why the last run failed, from the stored text.

    Drops the stored `failed:` and the engine's own `Backup failed:` prefix, keeps
    the first sentence (the rest is "nothing was pruned" bookkeeping), collapses
    whitespace and caps the length. Falls back to the cause's own wording, then to
    a generic one, so a bare `failed:` still says something.
    """
    text = result[len("failed"):].lstrip(": ") if result.startswith("failed") else result
    text = " ".join(text.split())
    if text.startswith("Backup failed: "):
        text = text[len("Backup failed: "):]
    text = text.split(". ")[0].strip()
    if not text and cause in TARGET_CAUSES:
        text = TARGET_CAUSES[cause].format(drive="backup drive")
    if not text:
        text = "the backup did not finish"
    if len(text) > REASON_MAX:
        text = text[:REASON_MAX - 3].rstrip() + "..."
    return text if text.endswith((".", "!", "?")) else text + "."


def _drive_missing_message(result: str) -> bool:
    """True when an OLD stored failure (before `last_cause` existed) is the
    engine's own "backup drive is not connected" text. Narrow on purpose: only
    the two exact sentences the engine writes for it, so no other failure is ever
    relabelled by a guess."""
    return (result.startswith("failed: " + TARGET_MISSING_PREFIX)
            or TARGET_CAUSES[DRIVE_CAUSE].format(drive="backup drive") in result)


# ---------------------------------------------------------------------------
# The function
# ---------------------------------------------------------------------------

def job_status(job: Dict, now: datetime, *,
               versions: Optional[Sequence] = None) -> Status:
    """`job`'s one status at `now` (see the module docstring for every rule).

    Pure apart from the process-table read `runner.job_interrupted` makes for a
    start marker, and the disk read when `versions` is None. Never raises for a
    job whose fields hold junk: each is read through the shared validators and an
    unreadable one counts as absent.
    """
    job = job if isinstance(job, dict) else {}
    now = _as_utc(now)
    interval = schedule_interval(job)
    manual = interval is None
    if versions is None:
        versions = _read_versions(job)
    newest = _newest(versions)

    from_job = _parse_finished(job.get("last_finished_utc"))
    result = job_result(job)
    ok = result_is_ok(result)
    last_good = (from_job or (_version_finish(newest) if newest else None)
                 or (_parse_local(job.get("last_run")) if ok else None))
    age = max(now - last_good, ZERO) if last_good else None
    overdue, by = is_overdue(job, now, last_good)

    def make(state: str, reason: str, cause: Optional[str] = None) -> Status:
        """A `Status` for `state` carrying the facts computed above."""
        label, severity, attention = _STATE_INFO[state]
        if state == PROTECTED and manual:
            severity = "info"          # nobody scheduled it, so it is not green
        return Status(state, label, reason, severity, attention, last_good, age,
                      by if overdue else None, cause, manual)

    def good_clause() -> str:
        """The sentence that says when the last good backup was, for a failure."""
        if last_good is None:
            return " No backup has finished yet."
        return f" The last good backup was {_ago(age)}."

    # (a) a backup is running right now
    try:
        interrupted = runner.job_interrupted(job)
    except Exception:  # the process table is a courtesy read; never fail a status on it
        interrupted = None
    if job_running(job) is not None and interrupted is None:
        return make(RUNNING, "A backup is running now.")

    # (b) the last attempt began and never finished
    if interrupted or result.startswith(runner.INTERRUPTED_PREFIX):
        since = interrupted["since"] if interrupted else job.get("last_run", "")
        return make(FAILED, f"The last backup was interrupted (started {short_when(since)}) "
                            f"and never finished.{good_clause()}", "interrupted")

    # (c) the last attempt failed
    if result and not ok and not result_is_cancelled(result):
        cause = job_cause(job) or (DRIVE_CAUSE if _drive_missing_message(result) else None)
        if cause == DRIVE_CAUSE:
            return make(WAITING_FOR_DRIVE,
                        f"Waiting for the backup drive to be connected.{good_clause()}", cause)
        return make(FAILED, f"The last backup failed: {_failure_sentence(result, cause)}"
                            f"{good_clause()}", cause)

    # (d) a cancelled attempt changes nothing about protection; it is only said
    note = " The last attempt was cancelled." if result_is_cancelled(result) else ""

    # (e) no good backup is known
    if last_good is None:
        return make(NEVER_RUN, ("Never run yet." if not job.get("last_run")
                                else "No backup has finished yet.") + note)

    # (f) the newest backup has not been checked
    if newest is not None:
        summary = newest[1]
        verified = isinstance(summary, dict) and summary.get("verified") is True
        off = isinstance(summary, dict) and summary.get("verify") == "off"
    else:
        # No listing (an unplugged drive lists empty). An ok run with a
        # `last_finished_utc` came from a build that verifies, unless the job's
        # mode is "off"; a job with neither is from before manifests: unverified.
        off = job_verify_mode(job) == "off"
        verified = from_job is not None and not off
    if not verified:
        why = ("verification is turned off for this job" if off
               else "it has no completed check, so it may not restore")
        late = f" It is also overdue by {human_duration(by)}." if overdue else ""
        return make(NOT_VERIFIED, f"The last backup ({_ago(age)}) was not checked: {why}.{late}{note}")

    # (g) scheduled and late
    if overdue:
        return make(OVERDUE, f"Overdue by {human_duration(by)}: the last good backup was on "
                             f"{_day(last_good, now)} ({_ago(age)}).{note}")

    # (h) protected
    if manual:
        return make(PROTECTED, f"Last backup {_ago(age)} (manual backups are run by you).{note}")
    return make(PROTECTED, f"Last backup {_ago(age)}, checked.{note}")
