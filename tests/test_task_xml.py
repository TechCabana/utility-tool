# tests/test_task_xml.py
# Card 9ey0qHdM: a scheduled backup must run on battery, catch up a start it
# missed because the PC was off, and not be killed when the charger comes out.
# `schtasks /create /sc DAILY /st HH:MM` cannot set any of that, so the task is
# now registered from an XML definition (`schtasks /create /xml`).
#
# Everything here is platform-neutral: the definition is a pure function, parsed
# back with ElementTree, and `register_task` is driven with `utils.scheduler._run`
# (the OWNING module, not the backup_utils facade) replaced by a recorder that
# fails the test if it is asked for anything but the one `/create /xml` call.
# `scheduler.sys` is swapped for a stand-in so the Windows branch is the one
# taken on every OS. No real scheduler, no real app data.
import os
import sys
import tempfile
import types
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import pytest

from utils import backup_utils, scheduler

NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
NOW = datetime(2026, 12, 5, 9, 15)
PYTHON = "C:\\Program Files\\Py\\python.exe"
ENTRY = "C:\\app\\main.py"


@pytest.fixture(autouse=True)
def pinned(monkeypatch):
    """A known command line and a known 'today', whatever machine runs this."""
    monkeypatch.setattr(scheduler, "job_argv",
                        lambda job_id: [PYTHON, ENTRY, "--run-backup-job", job_id])

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(scheduler, "datetime", Fixed)


def job(schedule="daily", at="07:30", name="Photos", job_id="ab12cd34"):
    """A job dict with only the fields the scheduler reads."""
    return {"id": job_id, "name": name, "schedule": schedule, "at": at}


def parse(xml_text):
    """The definition parsed back; the root is the <Task> element."""
    return ET.fromstring(xml_text)


def settings_of(xml_text):
    """The <Settings> children as {tag: text}."""
    return {child.tag.replace(NS, ""): child.text
            for child in parse(xml_text).find(f"{NS}Settings")}


# --- the Done-when test ------------------------------------------------------------

def test_the_definition_starts_a_missed_run_and_allows_battery():
    """THE card's condition: StartWhenAvailable true, both battery restrictions false."""
    settings = settings_of(scheduler.task_xml(job()))
    assert settings["StartWhenAvailable"] == "true"
    assert settings["DisallowStartIfOnBatteries"] == "false"
    assert settings["StopIfGoingOnBatteries"] == "false"


def test_the_whole_settings_table():
    assert settings_of(scheduler.task_xml(job())) == {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "AllowHardTerminate": "true",
        "StartWhenAvailable": "true",
        "RunOnlyIfNetworkAvailable": "false",
        "Enabled": "true",
        "Hidden": "false",
        "WakeToRun": "false",              # deliberate: never wake the PC
        "ExecutionTimeLimit": "PT0S",      # no 72-hour kill on a huge first backup
    }


def test_the_definition_is_a_version_1_2_task_in_the_task_namespace():
    root = parse(scheduler.task_xml(job()))
    assert root.tag == f"{NS}Task" and root.get("version") == "1.2"


# --- triggers ------------------------------------------------------------------------

@pytest.mark.parametrize("at, expected", [
    # NOW is 09:15: an earlier time of day starts tomorrow, a later one today
    ("00:00", "2026-12-06T00:00:00"), ("23:59", "2026-12-05T23:59:00"),
    ("07:30", "2026-12-06T07:30:00"), ("7:05", "2026-12-06T07:05:00"),
    ("20:00", "2026-12-05T20:00:00"),
])
def test_a_daily_trigger_runs_every_day_at_the_jobs_time(at, expected):
    root = parse(scheduler.task_xml(job("daily", at)))
    triggers = root.find(f"{NS}Triggers")
    assert [t.tag for t in triggers] == [f"{NS}CalendarTrigger"]      # exactly one
    trigger = triggers[0]
    start = trigger.find(f"{NS}StartBoundary").text
    assert start == expected
    assert datetime.fromisoformat(start)                               # a real local datetime
    assert trigger.find(f"{NS}Enabled").text == "true"
    assert trigger.find(f"{NS}ScheduleByDay/{NS}DaysInterval").text == "1"
    assert trigger.find(f"{NS}ScheduleByWeek") is None


@pytest.mark.parametrize("at", [None, ""])
def test_a_job_without_a_time_runs_at_the_default_20_00(at):
    start = parse(scheduler.task_xml(job("daily", at))).find(
        f"{NS}Triggers/{NS}CalendarTrigger/{NS}StartBoundary").text
    assert start == "2026-12-05T20:00:00"


@pytest.mark.parametrize("at, expected", [("00:00", "T00:00:00"), ("23:59", "T23:59:00"),
                                          ("06:45", "T06:45:00")])
def test_a_weekly_trigger_runs_on_monday_as_the_old_task_did(at, expected):
    trigger = parse(scheduler.task_xml(job("weekly", at))).find(
        f"{NS}Triggers/{NS}CalendarTrigger")
    assert trigger.find(f"{NS}StartBoundary").text.endswith(expected)
    week = trigger.find(f"{NS}ScheduleByWeek")
    assert week.find(f"{NS}WeeksInterval").text == "1"
    # `/d MON` before; the one day the app ever offered. launchd pins Monday too.
    assert [d.tag.replace(NS, "") for d in week.find(f"{NS}DaysOfWeek")] == ["Monday"]
    assert scheduler.WINDOWS_WEEKLY_DAY == "Monday" and scheduler.LAUNCHD_MONDAY == 1
    assert trigger.find(f"{NS}ScheduleByDay") is None


@pytest.mark.parametrize("schedule", ["manual", "", "monthly"])
def test_a_job_without_a_daily_or_weekly_schedule_has_no_definition(schedule):
    assert scheduler.task_xml(job(schedule)) is None
    assert scheduler.task_xml({"id": "ab12cd34"}) is None


@pytest.mark.parametrize("at", ["25:00", "12:60", "7:5", "abc", "20.00", "20:00:00", "-1:00"])
def test_a_time_that_is_not_hh_mm_is_refused_not_guessed(at):
    with pytest.raises(ValueError, match="HH:MM"):
        scheduler.task_xml(job("daily", at))


# --- the first start is always in the future ------------------------------------------------
# A boundary earlier than "now" plus StartWhenAvailable could read as a missed start
# and run the backup the moment the job is saved. 2026-12-07 is a Monday.

BOUNDARIES = [
    # schedule, now, at, first start
    ("daily", "2026-12-07T08:00:00", "09:00", "2026-12-07T09:00:00"),    # still ahead: today
    ("daily", "2026-12-07T08:59:59", "09:00", "2026-12-07T09:00:00"),
    ("daily", "2026-12-07T09:00:00", "09:00", "2026-12-08T09:00:00"),    # equal counts as passed
    ("daily", "2026-12-07T09:00:30", "09:00", "2026-12-08T09:00:00"),
    ("daily", "2026-12-07T10:00:00", "09:00", "2026-12-08T09:00:00"),    # passed: tomorrow
    ("daily", "2026-12-07T00:00:00", "00:00", "2026-12-08T00:00:00"),
    ("daily", "2026-12-07T23:59:00", "00:00", "2026-12-08T00:00:00"),
    ("daily", "2026-12-07T23:58:00", "23:59", "2026-12-07T23:59:00"),
    ("daily", "2026-12-07T23:59:00", "23:59", "2026-12-08T23:59:00"),
    ("daily", "2026-11-30T21:00:00", "20:00", "2026-12-01T20:00:00"),    # month rollover
    ("daily", "2026-12-31T21:00:00", "20:00", "2027-01-01T20:00:00"),    # year rollover
    # weekly, every weekday, with the time still ahead: only Monday itself is today
    ("weekly", "2026-12-07T12:00:00", "20:00", "2026-12-07T20:00:00"),   # Mon
    ("weekly", "2026-12-08T12:00:00", "20:00", "2026-12-14T20:00:00"),   # Tue
    ("weekly", "2026-12-09T12:00:00", "20:00", "2026-12-14T20:00:00"),
    ("weekly", "2026-12-10T12:00:00", "20:00", "2026-12-14T20:00:00"),
    ("weekly", "2026-12-11T12:00:00", "20:00", "2026-12-14T20:00:00"),
    ("weekly", "2026-12-12T12:00:00", "20:00", "2026-12-14T20:00:00"),
    ("weekly", "2026-12-13T12:00:00", "20:00", "2026-12-14T20:00:00"),   # Sun
    # weekly, every weekday, with the time already passed that day
    ("weekly", "2026-12-07T12:00:00", "08:00", "2026-12-14T08:00:00"),
    ("weekly", "2026-12-08T12:00:00", "08:00", "2026-12-14T08:00:00"),
    ("weekly", "2026-12-09T12:00:00", "08:00", "2026-12-14T08:00:00"),
    ("weekly", "2026-12-10T12:00:00", "08:00", "2026-12-14T08:00:00"),
    ("weekly", "2026-12-11T12:00:00", "08:00", "2026-12-14T08:00:00"),
    ("weekly", "2026-12-12T12:00:00", "08:00", "2026-12-14T08:00:00"),
    ("weekly", "2026-12-13T12:00:00", "08:00", "2026-12-14T08:00:00"),
    ("weekly", "2026-12-07T20:00:00", "20:00", "2026-12-14T20:00:00"),   # Mon, equal
    ("weekly", "2026-12-06T23:59:00", "00:00", "2026-12-07T00:00:00"),
    ("weekly", "2026-12-07T00:00:00", "00:00", "2026-12-14T00:00:00"),
    ("weekly", "2026-12-07T23:58:00", "23:59", "2026-12-07T23:59:00"),
    ("weekly", "2026-09-29T12:00:00", "20:00", "2026-10-05T20:00:00"),   # month rollover
    ("weekly", "2026-12-29T12:00:00", "20:00", "2027-01-04T20:00:00"),   # year rollover
]


@pytest.mark.parametrize("schedule, now, at, expected", BOUNDARIES)
def test_the_first_start_is_the_next_future_time(schedule, now, at, expected):
    now = datetime.fromisoformat(now)
    start = parse(scheduler.task_xml(job(schedule, at), now=now)).find(
        f"{NS}Triggers/{NS}CalendarTrigger/{NS}StartBoundary").text
    assert start == expected
    start = datetime.fromisoformat(start)
    assert timedelta(0) < start - now <= timedelta(days=7 if schedule == "weekly" else 1)
    assert schedule == "daily" or start.strftime("%A") == scheduler.WINDOWS_WEEKLY_DAY


# --- who it runs as, and what it runs ----------------------------------------------------

def test_the_task_runs_as_the_signed_in_user_with_no_password_and_no_elevation():
    xml = scheduler.task_xml(job())
    principal = parse(xml).find(f"{NS}Principals/{NS}Principal")
    assert principal.find(f"{NS}LogonType").text == "InteractiveToken"
    assert principal.find(f"{NS}RunLevel").text == "LeastPrivilege"
    assert [child.tag.replace(NS, "") for child in principal] == ["LogonType", "RunLevel"]
    for forbidden in ("HighestAvailable", "Password", "S4U", "UserId"):
        assert forbidden not in xml


@pytest.mark.parametrize("python, entry", [
    ("C:\\Python\\python.exe", "C:\\app\\main.py"),                           # no spaces: unquoted
    ("C:\\Program Files\\Python\\python.exe", "C:\\My App\\main.py"),         # spaces: quoted
    ("C:\\Tom & Jerry\\python.exe", "C:\\R&D <x>\\main.py"),                  # XML specials
])
def test_the_action_is_exactly_job_commands_command_line(monkeypatch, python, entry):
    monkeypatch.setattr(scheduler, "job_argv",
                        lambda job_id: [python, entry, "--run-backup-job", job_id])
    exec_ = parse(scheduler.task_xml(job())).find(f"{NS}Actions/{NS}Exec")
    command, arguments = exec_.find(f"{NS}Command").text, exec_.find(f"{NS}Arguments").text
    # Round trip through the XML parser: what Task Scheduler will read back is what
    # `job_command` has always handed `/tr`.
    assert f"{command} {arguments}" == scheduler.job_command("ab12cd34")
    assert command == (f'"{python}"' if " " in python else python)
    assert arguments.endswith("--run-backup-job ab12cd34")
    assert [e.tag.replace(NS, "") for e in exec_] == ["Command", "Arguments"]   # no WorkingDirectory


def test_the_quoting_rule_is_job_commands_not_a_copy(monkeypatch):
    """Changing the one quoting function changes the task XML as well."""
    monkeypatch.setattr(scheduler, "_quote", lambda part: f"<<{part}>>")
    exec_ = parse(scheduler.task_xml(job())).find(f"{NS}Actions/{NS}Exec")
    assert exec_.find(f"{NS}Command").text == f"<<{PYTHON}>>"
    assert exec_.find(f"{NS}Arguments").text.startswith(f"<<{ENTRY}>> <<--run-backup-job>>")
    assert scheduler.job_command("ab12cd34").startswith(f"<<{PYTHON}>>")


def test_job_command_parts_join_back_to_job_command():
    command, arguments = scheduler.job_command_parts("ab12cd34")
    assert f"{command} {arguments}" == scheduler.job_command("ab12cd34")


# --- a job name can never produce malformed XML ------------------------------------------

NAMES = [
    pytest.param("Tom & Jerry", "Tom & Jerry", id="ampersand"),
    pytest.param("a < b > c", "a < b > c", id="angle-brackets"),
    pytest.param('say "hi" it\'s', 'say "hi" it\'s', id="quotes"),
    pytest.param("&amp; <script>", "&amp; <script>", id="already-escaped-looking"),
    pytest.param("Резервная копия 日本語 \U0001f642", "Резервная копия 日本語 \U0001f642", id="unicode"),
    pytest.param("a\x00b\x01c\x1fd", "a?b?c?d", id="control-characters"),
    pytest.param("lone\ud800surrogate", "lone?surrogate", id="lone-surrogate"),
    pytest.param("two\nlines\tand\rreturn", "two lines and return", id="whitespace-controls"),
    pytest.param("x" * 5000, "x" * 117 + "...", id="very-long"),
]


@pytest.mark.parametrize("name, shown", NAMES)
def test_any_job_name_gives_well_formed_xml_that_says_the_same_name(name, shown):
    xml = scheduler.task_xml(job(name=name))
    description = parse(xml).find(f"{NS}RegistrationInfo/{NS}Description").text
    assert description == f"Safekeep backup: {shown}"
    xml.encode("utf-16")                          # what register_task writes: must not raise


def test_the_special_characters_are_escaped_in_the_text():
    xml = scheduler.task_xml(job(name='A&B <C> "D"'))
    assert "A&amp;B &lt;C&gt;" in xml and "A&B" not in xml


def test_a_job_with_no_name_is_described_by_its_id():
    assert "Safekeep backup: ab12cd34" in scheduler.task_xml({"id": "ab12cd34", "schedule": "daily"})


# --- golden files: an accidental change shows as a diff --------------------------------------

GOLDEN_COMMON_TAIL = r"""  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>"C:\Program Files\Py\python.exe"</Command>
      <Arguments>C:\app\main.py --run-backup-job ab12cd34</Arguments>
    </Exec>
  </Actions>
</Task>
"""

GOLDEN_DAILY = r"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Safekeep backup: Photos &amp; Docs</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-12-06T07:30:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
""" + GOLDEN_COMMON_TAIL

GOLDEN_WEEKLY = r"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Safekeep backup: Weekly</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-12-07T23:59:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByWeek>
        <WeeksInterval>1</WeeksInterval>
        <DaysOfWeek>
          <Monday />
        </DaysOfWeek>
      </ScheduleByWeek>
    </CalendarTrigger>
  </Triggers>
""" + GOLDEN_COMMON_TAIL


def test_golden_daily_definition():
    assert scheduler.task_xml(job("daily", "07:30", "Photos & Docs")) == GOLDEN_DAILY


def test_golden_weekly_definition():
    assert scheduler.task_xml(job("weekly", "23:59", "Weekly")) == GOLDEN_WEEKLY


# --- register_task ------------------------------------------------------------------------

@pytest.fixture
def windows(monkeypatch, tmp_path):
    """Take the Windows branch on every OS, with `_run` a recorder that only
    accepts the one `/create /xml` call and keeps what the file held at call time.
    The temp folder is tmp_path, so a leaked definition file is visible (and cannot
    outlive the test in the real temp folder)."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="win32",
                                                                 executable=sys.executable))
    seen = types.SimpleNamespace(calls=[], xml=None, existed=None, raw=None,
                                 result=(True, "SUCCESS"), raises=None)

    def fake_run(args):
        seen.calls.append(list(args))
        assert args[:3] == ["schtasks", "/create", "/xml"], f"unexpected scheduler call: {args}"
        path = args[3]
        seen.existed = os.path.isfile(path)
        with open(path, "rb") as handle:
            seen.raw = handle.read()
        seen.xml = seen.raw.decode("utf-16")
        if seen.raises:
            raise seen.raises
        return seen.result
    monkeypatch.setattr(scheduler, "_run", fake_run)
    return seen


def test_register_task_creates_the_task_from_an_xml_file(windows):
    the_job = job()
    ok, message = scheduler.register_task(the_job)
    assert (ok, message) == (True, "SUCCESS")
    (args,) = windows.calls
    assert args == ["schtasks", "/create", "/xml", args[3], "/tn",
                    scheduler.task_name("ab12cd34"), "/f"]
    assert "/sc" not in args and "/st" not in args and "/tr" not in args and "/d" not in args
    assert os.path.dirname(args[3]) == tempfile.gettempdir()      # tmp_path, see the fixture
    # the file held the definition when schtasks was asked to read it ...
    assert windows.existed is True
    assert windows.xml == scheduler.task_xml(the_job)
    assert windows.raw[:2] in (b"\xff\xfe", b"\xfe\xff")           # UTF-16 with a byte-order mark
    # ... and is gone afterwards
    assert not os.path.exists(args[3]) and os.listdir(tempfile.gettempdir()) == []


def test_the_temp_file_is_deleted_when_schtasks_fails(windows):
    windows.result = (False, "ERROR: Access is denied.")
    assert scheduler.register_task(job()) == (False, "ERROR: Access is denied.")
    assert windows.existed is True and os.listdir(tempfile.gettempdir()) == []


def test_the_temp_file_is_deleted_when_the_call_raises(windows):
    windows.raises = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        scheduler.register_task(job())
    assert windows.existed is True and os.listdir(tempfile.gettempdir()) == []


def test_a_temp_file_that_cannot_be_made_is_a_failure_not_a_crash(windows, monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError("no temp for you")
    monkeypatch.setattr(scheduler.tempfile, "mkstemp", refuse)
    ok, message = scheduler.register_task(job())
    assert ok is False and "no temp for you" in message
    assert windows.calls == []


def test_a_time_that_is_not_hh_mm_reports_failure_and_asks_nothing_of_schtasks(windows):
    ok, message = scheduler.register_task(job("daily", "25:99"))
    assert ok is False and "HH:MM" in message
    assert windows.calls == []


def test_a_manual_job_removes_any_task_and_creates_none(monkeypatch):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="win32",
                                                                 executable=sys.executable))
    calls = []

    def fake_run(args):
        calls.append(list(args))
        assert args[:2] == ["schtasks", "/delete"], f"unexpected scheduler call: {args}"
        return False, "ERROR: The system cannot find the file specified."
    monkeypatch.setattr(scheduler, "_run", fake_run)
    ok, message = scheduler.register_task(job("manual"))
    assert ok is True and "Run Now" in message
    assert calls == [["schtasks", "/delete", "/tn", "Safekeep_Backup_ab12cd34", "/f"]]


def test_a_platform_with_no_scheduler_reports_failure_and_runs_nothing(monkeypatch):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="linux",
                                                                 executable=sys.executable))
    monkeypatch.setattr(scheduler, "_run", lambda args: pytest.fail(f"asked schtasks: {args}"))
    ok, message = scheduler.register_task(job())
    assert ok is False and "Run Now" in message and "Windows and macOS" in message


def test_macos_registration_is_launchd_and_never_builds_a_task(monkeypatch):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="darwin",
                                                                 executable=sys.executable))
    monkeypatch.setattr(scheduler, "_run", lambda args: pytest.fail(f"asked schtasks: {args}"))
    monkeypatch.setattr(scheduler, "task_xml",
                        lambda *a, **k: pytest.fail("macOS must not build a task XML"))
    monkeypatch.setattr(scheduler.tempfile, "mkstemp",
                        lambda *a, **k: pytest.fail("macOS must not write a temp file"))
    registered = []
    monkeypatch.setattr(scheduler, "_launchd_register",
                        lambda j: registered.append(j["id"]) or (True, "Scheduled with launchd (x)."))
    assert scheduler.register_task(job()) == (True, "Scheduled with launchd (x).")
    assert registered == ["ab12cd34"]


# --- what the Backup tab says -------------------------------------------------------------------

def test_the_save_line_tells_the_truth_about_a_windows_task(monkeypatch):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="win32"))
    assert scheduler.registered_sentence() == (
        "Registered with Windows Task Scheduler. It also runs if the computer was off at "
        "the time, and it keeps running on battery.")


@pytest.mark.parametrize("platform, expected", [
    ("darwin", "Registered with launchd."),                  # unchanged: launchd catches up itself
    ("linux", "Registered with the system scheduler."),
])
def test_the_save_line_is_unchanged_off_windows(monkeypatch, platform, expected):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform=platform))
    assert scheduler.registered_sentence() == expected


def test_the_tab_builds_its_message_from_registered_sentence():
    """tabs/ has no Qt-free test, so pin the one line that wires the sentence in."""
    with open(os.path.join(os.path.dirname(__file__), os.pardir, "tabs", "backup_tab.py"),
              encoding="utf-8") as handle:
        source = handle.read()
    assert 'message += f" {backup_utils.registered_sentence()}"' in source
    assert backup_utils.registered_sentence is scheduler.registered_sentence
