# utils/scheduler.py
"""Scheduling a job with the OS: Windows Task Scheduler and macOS launchd.

Split out of utils/backup_utils.py (card 95) as a pure move; that module
re-exports everything here. Qt-free.

**Scheduling is handed to the OS, and the OS differs.** Configuration lives
in this app; the recurring trigger belongs to the platform. Windows uses
`schtasks.exe` and macOS uses `launchd`, both of which ship with the system,
so neither adds a dependency. Linux has no equivalent implemented and reports
that plainly rather than pretending a job is scheduled.

This is the one place the repo departs from CLAUDE.md §1's "no per-OS
branching" goal, by explicit owner decision, and the branching is confined to
the four functions at the bottom of this file.

**The macOS path is unverified.** It was written on a Windows machine and has
never been run on a Mac. The parts that can be tested without one - the plist
that gets written and the path it is written to - are covered by
tests/test_backup_utils.py; loading it with `launchctl` is not. A failure
there reports the real error rather than claiming success, which is the most
that can honestly be promised until someone runs it.
"""
import csv
import io
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Dict, List, Optional, Tuple


# Windows only: keep schtasks' console window from flashing over the app.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------------------
# Windows Task Scheduler
# ---------------------------------------------------------------------------

# Task Scheduler name prefixes. The legacy one is what tasks were registered
# under before the Safekeep rename; only utils/migrate.py asks for it, to
# remove an old task once its replacement has registered.
TASK_PREFIX = "Safekeep_Backup_"
LEGACY_TASK_PREFIX = "UtilityTool_Backup_"


def task_name(job_id: str, legacy: bool = False) -> str:
    """The scheduled task's name. Prefixed so every task this app owns is
    identifiable in Task Scheduler, and keyed on the job id so a rename never
    strands one. `legacy=True` gives the pre-rename name."""
    return f"{LEGACY_TASK_PREFIX if legacy else TASK_PREFIX}{job_id}"


def job_command(job_id: str) -> str:
    """The command line a scheduled task runs -- the headless CLI in main.py.

    `sys.executable` is the interpreter actually running, so a job created
    from the venv schedules the venv's python. A PyInstaller build sets
    `sys.frozen`, in which case the executable *is* the app and takes the flag
    directly.

    Packaging gap, stated rather than hidden: a task created while running
    from source hardcodes that interpreter and that checkout path, so moving
    or deleting either breaks the schedule silently (the task runs and fails).
    Re-creating the job after packaging fixes it; a packaged build is the real
    answer and is out of this card's scope.
    """
    return " ".join(_quote(part) for part in job_argv(job_id))


def _quote(part: str) -> str:
    """Quote one command-line part, only when it contains a space.

    The single definition of the quoting rule: `job_command` joins quoted
    parts into one string and `job_command_parts` (the task XML's Command and
    Arguments) quotes the same way, so the two cannot drift apart.
    """
    return f'"{part}"' if " " in part else part


def job_command_parts(job_id: str) -> Tuple[str, str]:
    """`job_command` split into `(command, arguments)` for a task's `<Exec>`.

    Task Scheduler wants the program and its arguments in separate elements;
    `schtasks /tr` used to split the one string itself. `f"{command}
    {arguments}"` is exactly `job_command(job_id)`.
    """
    argv = job_argv(job_id)
    return _quote(argv[0]), " ".join(_quote(part) for part in argv[1:])


def job_argv(job_id: str) -> List[str]:
    """The same command as an argv list, which is what launchd wants.

    `schtasks` takes one quoted string; a launchd plist takes an array of
    arguments and does no shell parsing of its own. Building the list first
    and joining it for Windows keeps one definition of what actually runs.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, "--run-backup-job", job_id]
    entry = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")
    return [sys.executable, entry, "--run-backup-job", job_id]


# The task XML schema's namespace and the lowest schema version that has every
# element used below (StartWhenAvailable, ExecutionTimeLimit and RunLevel are
# all 1.2, i.e. Vista and later).
TASK_XML_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
TASK_XML_VERSION = "1.2"

# `schtasks /create /sc WEEKLY` needed an explicit day and the app picked
# Monday rather than grow a field on the job form nobody asked for. The task
# keeps that day exactly (launchd's LAUNCHD_MONDAY is the same choice).
WINDOWS_WEEKLY_DAY = "Monday"

DEFAULT_TIME = "20:00"
_TIME_OF_DAY = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# A job name is free text and ends up in the task's description. XML 1.0 cannot
# carry most control characters or a lone surrogate (a Windows file name can
# hold one, and `encode("utf-16")` refuses it), so those are replaced, not
# escaped: escaping them is not legal XML either. Tab, newline and return
# become a space.
_NOT_XML = re.compile("[^\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
MAX_DESCRIPTION_NAME = 120


def _xml_text(text: str) -> str:
    """`text` made safe to put in an XML text node (ElementTree does the
    `& < >` escaping; this removes what no escape can express)."""
    return _NOT_XML.sub(lambda m: " " if m.group() in "\t\n\r" else "?", text)


def task_xml(job: Dict, now: Optional[datetime] = None) -> Optional[str]:
    """The Task Scheduler definition for `job` as XML text, or None for a
    manual job. Raises ValueError if the job's time is not HH:MM.

    **Why XML and not `schtasks /create /sc DAILY /st HH:MM`:** that command
    line cannot set the task's Settings, so the task got Windows' defaults,
    verified on 2026-11-13 by reading one back: it did not start on battery,
    was killed when the charger came out, and a start missed because the PC was
    off or asleep was skipped for good. Only a task XML (or the COM API) can
    change those, and the owner's use ("I start my machine and can be assured it
    works") needs all three reversed. Built here, without touching the
    scheduler, so the definition is testable on every OS.

    `now` fixes the date the schedule starts from (today, as `/create` used);
    only the time of day matters to when the task runs.
    """
    schedule = job.get("schedule", "manual")
    if schedule not in ("daily", "weekly"):
        return None
    at = job.get("at") or DEFAULT_TIME
    found = _TIME_OF_DAY.match(at)
    if not found:
        raise ValueError(f'"{at}" is not a time of day; use HH:MM, for example {DEFAULT_TIME}.')
    start = f"{(now or datetime.now()).date().isoformat()}T{int(found.group(1)):02d}:{found.group(2)}:00"

    task = ET.Element("Task", {"version": TASK_XML_VERSION, "xmlns": TASK_XML_NS})

    def add(parent, tag, text=None):
        """Append `<tag>text</tag>` under `parent`."""
        child = ET.SubElement(parent, tag)
        if text is not None:
            child.text = text
        return child

    name = _xml_text(job.get("name") or job["id"])
    if len(name) > MAX_DESCRIPTION_NAME:
        name = name[:MAX_DESCRIPTION_NAME - 3] + "..."
    add(add(task, "RegistrationInfo"), "Description", f"Safekeep backup: {name}")

    trigger = add(add(task, "Triggers"), "CalendarTrigger")
    add(trigger, "StartBoundary", start)   # local time: no zone suffix
    add(trigger, "Enabled", "true")
    if schedule == "weekly":
        week = add(trigger, "ScheduleByWeek")
        add(week, "WeeksInterval", "1")
        add(add(week, "DaysOfWeek"), WINDOWS_WEEKLY_DAY)
    else:
        add(add(trigger, "ScheduleByDay"), "DaysInterval", "1")

    # Least privilege, no stored password: run as the user who registers the
    # task, only while that user is signed in (same as the old default, and
    # the right trade for a backup of that user's own files).
    principal = ET.SubElement(add(task, "Principals"), "Principal", {"id": "Author"})
    add(principal, "LogonType", "InteractiveToken")
    add(principal, "RunLevel", "LeastPrivilege")

    settings = add(task, "Settings")
    add(settings, "MultipleInstancesPolicy", "IgnoreNew")   # the per-job run lock backs this up
    add(settings, "DisallowStartIfOnBatteries", "false")    # run on battery
    add(settings, "StopIfGoingOnBatteries", "false")        # and survive the charger coming out
    add(settings, "AllowHardTerminate", "true")
    add(settings, "StartWhenAvailable", "true")             # a missed start runs when the PC is back
    add(settings, "RunOnlyIfNetworkAvailable", "false")     # nothing here uses a network
    add(settings, "Enabled", "true")
    add(settings, "Hidden", "false")
    # Deliberately do not wake the PC: a backup that powers on a sleeping
    # laptop in a bag is worse than one that waits (StartWhenAvailable above).
    add(settings, "WakeToRun", "false")
    # PT0S = no limit. The default is 72 hours, which would kill a very large
    # first backup partway through the copy.
    add(settings, "ExecutionTimeLimit", "PT0S")

    command, arguments = job_command_parts(job["id"])
    action = add(ET.SubElement(task, "Actions", {"Context": "Author"}), "Exec")
    add(action, "Command", command)
    add(action, "Arguments", arguments)

    ET.indent(task, space="  ")
    return ('<?xml version="1.0" encoding="UTF-16"?>\n'
            + ET.tostring(task, encoding="unicode") + "\n")


# ------------------------------
# macOS (launchd)
# ------------------------------
# A launchd label has to be unique per user and is conventionally reverse-DNS.
# The legacy prefix is the pre-rename label, used only by the migration.
LAUNCHD_PREFIX = "com.techcabana.safekeep.backup"
LEGACY_LAUNCHD_PREFIX = "com.techcabana.utilitytool.backup"

# launchd's own weekday numbering: 0 and 7 are both Sunday, 1 is Monday. The
# Windows path pins a weekly job to Monday, so this does too -- the two
# platforms must not disagree about which day "weekly" means.
LAUNCHD_MONDAY = 1


def launchd_label(job_id: str, legacy: bool = False) -> str:
    """The launchd label for `job_id`; `legacy=True` gives the pre-rename one."""
    return f"{LEGACY_LAUNCHD_PREFIX if legacy else LAUNCHD_PREFIX}.{job_id}"


def launchd_plist_path(job_id: str, legacy: bool = False) -> str:
    """Where the agent's plist lives. Per-user, so no admin rights needed."""
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents",
                        f"{launchd_label(job_id, legacy)}.plist")


def launchd_plist(job: Dict) -> Optional[str]:
    """The plist XML for `job`, or None when the job has no schedule.

    Separated from the call that installs it for the same reason
    `task_xml` is: the interesting edge cases are in what gets written,
    and that part can be tested on any machine. Installing it cannot.
    """
    schedule = job.get("schedule", "manual")
    if schedule not in ("daily", "weekly"):
        return None

    at = job.get("at") or "20:00"
    try:
        hour, minute = (int(part) for part in at.split(":", 1))
    except ValueError:
        hour, minute = 20, 0

    interval = [("Hour", hour), ("Minute", minute)]
    if schedule == "weekly":
        interval.append(("Weekday", LAUNCHD_MONDAY))

    arguments = "".join(f"        <string>{_xml_escape(part)}</string>\n"
                        for part in job_argv(job["id"]))
    calendar = "".join(f"        <key>{key}</key><integer>{value}</integer>\n"
                       for key, value in interval)

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        f"    <key>Label</key>\n    <string>{launchd_label(job['id'])}</string>\n"
        f"    <key>ProgramArguments</key>\n    <array>\n{arguments}    </array>\n"
        f"    <key>StartCalendarInterval</key>\n    <dict>\n{calendar}    </dict>\n"
        # The app must not be held open by the scheduler, and a backup that
        # fails should not be respawned in a loop.
        "    <key>RunAtLoad</key>\n    <false/>\n"
        "</dict>\n"
        "</plist>\n"
    )


def _xml_escape(text: str) -> str:
    """Escape `text` for a plist <string> element."""
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;"))


def _launchd_register(job: Dict) -> Tuple[bool, str]:
    """Write the plist and ask launchd to load it."""
    path = launchd_plist_path(job["id"])
    body = launchd_plist(job)
    if body is None:
        _launchd_unregister(job["id"])
        return True, "No schedule: this job runs only when you press Run Now."
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
    except OSError as exc:
        return False, f"Could not write the launchd job at {path}: {exc}"

    # bootout first so a changed schedule replaces the running agent rather
    # than failing with "service already loaded".
    _launchctl(["bootout", _launchd_domain(), launchd_label(job["id"])])
    ok, output = _launchctl(["bootstrap", _launchd_domain(), path])
    if ok:
        return True, f"Scheduled with launchd ({launchd_label(job['id'])})."
    return False, output or "launchctl refused to load the job."


def _launchd_domain() -> str:
    """The per-user launchd domain the agents are loaded into."""
    return f"gui/{os.getuid()}" if hasattr(os, "getuid") else "gui/501"


def _launchd_unregister(job_id: str, legacy: bool = False) -> Tuple[bool, str]:
    """Unload the launchd agent for `job_id` and delete its plist."""
    ok, output = _launchctl(["bootout", _launchd_domain(), launchd_label(job_id, legacy)])
    try:
        os.remove(launchd_plist_path(job_id, legacy))
    except OSError:
        pass  # never registered, or already gone
    return ok, output


def _launchd_exists(job_id: str, legacy: bool = False) -> bool:
    """Whether a plist for `job_id` is installed."""
    return os.path.isfile(launchd_plist_path(job_id, legacy))


def _launchctl(args: List[str]) -> Tuple[bool, str]:
    """Run launchctl, never raising. Same contract as `_run` for schtasks."""
    try:
        completed = subprocess.run(["launchctl"] + args,
                                   capture_output=True, text=True)
    except (OSError, ValueError) as exc:
        return False, f"Could not call launchctl: {exc}"
    output = (completed.stdout or "").strip() or (completed.stderr or "").strip()
    return completed.returncode == 0, output


def _run(args: List[str]) -> Tuple[bool, str]:
    """Run a schtasks command, returning `(ok, output)`.

    Never raises: a machine without schtasks (macOS, Linux) or a policy that
    blocks it must leave the job configured and runnable by hand, not break
    the screen.
    """
    if os.name != "nt":
        return False, ("Windows Task Scheduler is not available on this "
                       "platform. Run this job manually with Run Now.")
    try:
        completed = subprocess.run(args, capture_output=True, text=True,
                                   creationflags=_NO_WINDOW)
    except (OSError, ValueError) as exc:
        return False, f"Could not call schtasks: {exc}"
    output = (completed.stdout or "").strip() or (completed.stderr or "").strip()
    return completed.returncode == 0, output


def register_task(job: Dict) -> Tuple[bool, str]:
    """Create or replace the OS scheduled task for `job`.

    A job whose schedule is "manual" has no task, so any existing one is
    removed -- switching a job to manual has to actually stop it running.
    """
    if sys.platform == "darwin":
        return _launchd_register(job)
    if sys.platform != "win32":
        return False, ("Scheduling is implemented for Windows and macOS only. "
                       "This job still runs when you press Run Now.")
    try:
        xml = task_xml(job)
    except ValueError as exc:
        return False, f"Could not schedule this job: {exc}"
    if xml is None:
        unregister_task(job["id"])
        return True, "No schedule: this job runs only when you press Run Now."
    return _register_xml(job["id"], xml)


def _register_xml(job_id: str, xml: str) -> Tuple[bool, str]:
    """Create or replace the task `job_id` from the XML text `xml`.

    schtasks reads the definition from a file, and is happiest with UTF-16 and
    a byte-order mark (what Task Scheduler itself exports). The file lives
    only for the call: whatever happens, including `_run` raising, it is
    deleted. `/f` replaces a task of the same name, as before.
    """
    try:
        handle, path = tempfile.mkstemp(prefix="safekeep-task-", suffix=".xml")
    except OSError as exc:
        return False, f"Could not write the task definition: {exc}"
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(xml.encode("utf-16"))
        return _run(["schtasks", "/create", "/xml", path,
                     "/tn", task_name(job_id), "/f"])
    except OSError as exc:
        return False, f"Could not write the task definition: {exc}"
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def unregister_task(job_id: str, legacy: bool = False) -> Tuple[bool, str]:
    """Delete the OS scheduled task for `job_id`. A job that never had one
    reports failure from schtasks, which the caller treats as "nothing to
    remove" rather than an error. `legacy=True` targets the pre-rename task."""
    if sys.platform == "darwin":
        return _launchd_unregister(job_id, legacy)
    return _run(["schtasks", "/delete", "/tn", task_name(job_id, legacy), "/f"])


def task_exists(job_id: str, legacy: bool = False) -> bool:
    """Whether the OS scheduler holds a task for `job_id` (or, with
    `legacy=True`, one under the pre-rename name)."""
    if sys.platform == "darwin":
        return _launchd_exists(job_id, legacy)
    ok, _ = _run(["schtasks", "/query", "/tn", task_name(job_id, legacy)])
    return ok


def list_scheduled_tasks() -> Tuple[List[str], str]:
    """Every OS scheduler entry this app owns, as `(names, error)`.

    Matched by naming prefix (current and pre-rename), so it works when the
    jobs file is unreadable and the job ids are unknown. Read-only: nothing is
    created, changed or removed. Never raises -- if the scheduler cannot be
    asked, `names` is empty and `error` says why ("" otherwise), so a caller
    can tell "none" from "could not list".

    The macOS branch lists the LaunchAgents plists and has never been run on a
    Mac.
    """
    if sys.platform == "darwin":
        folder = os.path.dirname(launchd_plist_path("x"))
        try:
            files = sorted(os.listdir(folder))
        except FileNotFoundError:
            return [], ""   # no LaunchAgents folder, so no agents
        except OSError as exc:
            return [], f"Could not list scheduled tasks: {exc}"
        return [name[:-len(".plist")] for name in files
                if name.endswith(".plist")
                and name.startswith((LAUNCHD_PREFIX, LEGACY_LAUNCHD_PREFIX))], ""
    ok, output = _run(["schtasks", "/query", "/fo", "csv", "/nh"])
    if not ok:
        return [], f"Could not list scheduled tasks: {output or 'schtasks failed.'}"
    names = []
    try:
        for row in csv.reader(io.StringIO(output)):
            # First column is the full task path, e.g. "\Safekeep_Backup_ab12cd34";
            # the same task can be listed once per trigger, so de-duplicate.
            name = row[0].lstrip("\\") if row else ""
            if name.startswith((TASK_PREFIX, LEGACY_TASK_PREFIX)) and name not in names:
                names.append(name)
    except csv.Error as exc:
        return [], f"Could not list scheduled tasks: {exc}"
    return names, ""


def scheduler_name() -> str:
    """What the OS calls its scheduler, for user-facing copy.

    The Backup screen used to say "Windows Task Scheduler" on every platform,
    including the one where that is not what happens.
    """
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform == "win32":
        return "Windows Task Scheduler"
    return "the system scheduler"


# What a Windows task now does that its owner cannot see anywhere else; said
# once, on the save line, because the app used to say only "Registered".
WINDOWS_TASK_NOTE = ("It also runs if the computer was off at the time, "
                     "and it keeps running on battery.")


def registered_sentence() -> str:
    """The sentence the Backup tab adds after a job's task registered.

    The behaviour note is Windows-only: launchd runs a missed calendar start
    on wake by itself, and the other platforms have no task at all.
    """
    sentence = f"Registered with {scheduler_name()}."
    if sys.platform == "win32":
        sentence += f" {WINDOWS_TASK_NOTE}"
    return sentence


def schedule_label(job: Dict) -> str:
    """How a job's schedule reads in the jobs table."""
    schedule = job.get("schedule", "manual")
    if schedule == "daily":
        return f"Daily at {job.get('at', '20:00')}"
    if schedule == "weekly":
        return f"Weekly, Mon at {job.get('at', '20:00')}"
    return "Manual only"


def sync_task(job: Dict) -> Tuple[bool, str]:
    """Bring the OS scheduler in line with the job as stored. The one entry
    point the UI calls after any add or edit."""
    return register_task(job)
