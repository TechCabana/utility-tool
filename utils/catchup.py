# utils/catchup.py
"""The sign-in catch-up (card 2YDbtx5z): run every scheduled backup that is late.

Qt-free and side-effect-light. A PC that was off at 20:00 never fires that
night's calendar task. `StartWhenAvailable` is Windows' own rule for a missed
start (unverified here across a full power-off), and it cannot help a task that
was never registered or never fired; the catch-up does not depend on it. So one
per-user task (`scheduler.sync_catchup_task`) runs
`main.py --catch-up` shortly after sign-in; this module decides WHICH jobs it
runs and what happens around each one. The run itself is the scheduled
`--run-backup-job` path (`main._run_headless_job`), passed in as `run_one`, so a
catch-up backup behaves exactly like a scheduled one: the same pre-flight, the
same `[WARN]` notes, the first-run pre-check, the automatic test restore, the
same `record_run`. Only the run log's `trigger` differs (`catchup`).

**Which jobs (`select_catchup_jobs`).** The rule is the status card's, never a
second one: `utils.status.job_status` gives the job's state and last good backup,
and `utils.status.is_overdue` (interval plus grace: a daily job is late after
26 h 24 min, a weekly one after 7 d 16 h 48 min) decides "late", so the Backup
page's "Overdue" and the catch-up cannot disagree about the same job. The
table, first row that applies wins:

    | Job                                                          | Caught up? |
    |--------------------------------------------------------------|------------|
    | not daily or weekly (manual, missing or unknown schedule)    | never      |
    | running now (a live owner)                                   | no         |
    | scheduled, never produced a good backup, nothing failed      | yes        |
    | its last good backup is older than interval + grace          | yes        |
    | otherwise (inside its interval, or in the grace)             | no         |

"Its last good backup is late" is tested on `last_good` directly, not on the
state label, so a job whose LAST attempt failed (state `failed` or
`waiting_for_drive`) but whose last good backup is stale IS selected, and one
that failed last night with a fresh good backup behind it is NOT (the next
calendar run retries it). A scheduled job that has never produced a backup is
selected too: the PC was off at its first slot. A scheduled job that has never
succeeded and whose last attempt FAILED is not (state `failed`, no last good):
that is a real fault the person must fix, and retrying it at every sign-in would
only repeat it.

**At run time** a selected job is skipped, not failed, when its backup drive is
not connected (`drive_missing`, the same "nearest existing ancestor" test the
pre-flight uses). It is checked BEFORE `run_job`, because the pre-flight would
record that refusal as the job's last result (a failure, `target_unavailable`),
turning a quiet "Overdue" into "Waiting for drive" noise merely because the
catch-up ran while the drive was unplugged. A job whose run lock is held is
skipped as "already running". One job failing never stops the others.

**One catch-up at a time.** `lock_path()` is a lock file in the app-data locks
folder (`utils/locks.py`), held for the whole walk, so a second logon trigger or
a manual `--catch-up` finds it and exits 4 ("already running", as the other
headless entry points do) instead of racing the first.
"""
import os
from datetime import datetime
from typing import Callable, Dict, List, Tuple

from utils import jobs_store
from utils.preflight import nearest_existing_ancestor
from utils.status import RUNNING, NEVER_RUN, is_overdue, job_status, schedule_interval

# `run_one`'s exit codes, the same ones `--run-backup-job` exits with.
RUN_OK, RUN_FAILED, RUN_JOBS_DAMAGED, RUN_BUSY = 0, 1, 3, 4


def lock_path() -> str:
    """Where the one-catch-up-at-a-time lock lives (the app-data locks folder).
    Read through `jobs_store` so a test's redirected locks folder applies."""
    return os.path.join(jobs_store._locks_dir(), "catch-up.lock")


def select_catchup_jobs(jobs, now: datetime) -> List[Dict]:
    """The jobs a catch-up should run, in the jobs file's own order.

    See the module docstring for the rule and its table. Pure apart from what
    `job_status` reads (the job's target listing, when it can be read). Never
    raises: anything that is not a job, and a job whose fields are junk, is left
    out rather than stopping the walk for the jobs that are fine.
    """
    chosen = []
    for job in jobs if isinstance(jobs, (list, tuple)) else []:
        if not isinstance(job, dict) or schedule_interval(job) is None:
            continue                       # not a job, or manual / unknown: never
        if not isinstance(job.get("id"), str) or not job["id"]:
            continue                       # `run_job` could not run it (no usable id)
        try:
            status = job_status(job, now)
            late = status.state == NEVER_RUN or is_overdue(job, now, status.last_good)[0]
        except Exception:                  # a junk job must not stop the others
            continue
        if status.state != RUNNING and late:
            chosen.append(job)
    return chosen


def drive_missing(job: Dict) -> bool:
    """True when `job`'s backup drive is not connected: not even the root of its
    target exists (an unplugged drive letter, a share that is down). The pre-flight
    refuses that run with cause `target_unavailable`; asking first lets the
    catch-up skip without writing a failed result. A job with no target is not
    "missing a drive" (the run's own pre-flight reports that)."""
    target = job.get("target")
    if not isinstance(target, str) or not target:
        return False
    return nearest_existing_ancestor(target) is None


def _name(job: Dict) -> str:
    """How a job reads in one output line: its name, else its id."""
    return str(job.get("name") or job.get("id") or "(unnamed)")


def catch_up(jobs, now: datetime, run_one: Callable[[Dict], Tuple[int, str]],
             say: Callable[[str], None] = print) -> int:
    """Run every job `select_catchup_jobs` picks, one after another; return the
    process exit code.

    `run_one(job) -> (code, message)` runs ONE job through the scheduled path and
    returns `--run-backup-job`'s exit code (0 ok, 1 failed, 3 jobs file damaged,
    4 already running) and the run's message. Prints one plain line per job
    through `say` and a closing summary:

        Caught up: <name>                              (code 0)
        Skipped (drive not connected): <name>          (never calls run_one)
        Skipped (already running): <name>              (code 4: not a failure)
        Failed: <name>: <reason>                       (code 1, or run_one raised)

    Exit code: 0 when nothing was due or every job was caught up or skipped, 1
    when at least one run failed, 3 as soon as a job reports the jobs file
    damaged (every other job reads the same file, so the walk stops). 2 is not
    used: a catch-up has no job id to be unknown.
    """
    due = select_catchup_jobs(jobs, now)
    if not due:
        say("Nothing to catch up.")
        return 0
    caught, skipped, failed = 0, 0, 0
    for job in due:
        name = _name(job)
        if drive_missing(job):
            say(f"Skipped (drive not connected): {name}")
            skipped += 1
            continue
        try:
            code, message = run_one(job)
        except Exception as exc:           # one job raising must not stop the rest
            code, message = RUN_FAILED, f"{type(exc).__name__}: {exc}"
        if code == RUN_OK:
            say(f"Caught up: {name}")
            caught += 1
        elif code == RUN_BUSY:
            say(f"Skipped (already running): {name}")
            skipped += 1
        else:
            say(f"Failed: {name}: {message}")
            failed += 1
            if code == RUN_JOBS_DAMAGED:
                say("The jobs file is damaged, so the catch-up stopped.")
                return RUN_JOBS_DAMAGED
    say(f"Catch-up finished: {caught} caught up, {skipped} skipped, {failed} failed.")
    return RUN_FAILED if failed else RUN_OK
