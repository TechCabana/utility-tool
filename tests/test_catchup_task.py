# tests/test_catchup_task.py
# Card 2YDbtx5z, the OS side: the ONE per-user task that runs `main.py --catch-up`
# when the user signs in. Platform-neutral: the definition is a pure function parsed
# back with ElementTree, and `sync_catchup_task` is driven with
# `utils.scheduler._run` / `._launchctl` (the OWNING module, not the facade) replaced
# by recorders, and `scheduler.sys` swapped so a branch is taken on every OS. No real
# scheduler, no real app data, no real LaunchAgents folder.
#
# The real scheduler is asked exactly once by hand (not here): that `schtasks /create
# /xml` accepts this very definition, and what it reads back; see the commit message.
import os
import plistlib
import sys
import tempfile
import types
import xml.etree.ElementTree as ET

import pytest

from utils import backup_utils, jobs_store, scheduler

NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
PYTHON = "C:\\Program Files\\Py\\python.exe"
ENTRY = "C:\\app\\main.py"
USER = "DESKTOP-ABC\\ankhit"


@pytest.fixture(autouse=True)
def pinned(monkeypatch):
    """A known command line, whatever machine runs this."""
    monkeypatch.setattr(scheduler, "_base_argv", lambda: [PYTHON, ENTRY])


def parse(text):
    """The definition parsed back; the root is the <Task> element."""
    return ET.fromstring(text)


def settings_of(text):
    """The <Settings> children as {tag: text}."""
    return {child.tag.replace(NS, ""): child.text for child in parse(text).find(f"{NS}Settings")}


DAILY = {"id": "ab12cd34", "name": "Photos", "schedule": "daily", "at": "07:30"}
WEEKLY = {"id": "ef56ab78", "name": "Docs", "schedule": "weekly", "at": "21:00"}
MANUAL = {"id": "cd90ef12", "name": "By hand", "schedule": "manual"}


# --- the definition -------------------------------------------------------------------

def test_the_done_when_a_logon_trigger_for_the_current_user():
    """THE card's condition on the definition."""
    root = parse(scheduler.catchup_task_xml(USER))
    triggers = root.find(f"{NS}Triggers")
    assert [t.tag for t in triggers] == [f"{NS}LogonTrigger"]           # exactly one, and a logon one
    trigger = triggers[0]
    assert trigger.find(f"{NS}UserId").text == USER
    assert trigger.find(f"{NS}Enabled").text == "true"
    assert trigger.find(f"{NS}Delay").text == "PT2M"                    # so it does not race startup
    assert scheduler.CATCHUP_DELAY == "PT2M"
    assert root.find(f"{NS}Triggers/{NS}CalendarTrigger") is None


def test_the_trigger_names_the_user_so_another_accounts_logon_does_not_fire_it():
    xml = scheduler.catchup_task_xml(USER)
    assert "<UserId>DESKTOP-ABC\\ankhit</UserId>" in xml


def test_the_user_is_escaped_in_the_xml():
    xml = scheduler.catchup_task_xml("R&D <lab>\\o'neil & co")
    assert "R&amp;D &lt;lab&gt;" in xml and "R&D" not in xml
    assert parse(xml).find(f"{NS}Triggers/{NS}LogonTrigger/{NS}UserId").text == "R&D <lab>\\o'neil & co"
    xml.encode("utf-16")                                                # what registration writes


def test_the_current_user_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("USERDOMAIN", "WORKGROUP-PC")
    monkeypatch.setenv("USERNAME", "sam")
    assert scheduler.current_user_id() == "WORKGROUP-PC\\sam"
    assert parse(scheduler.catchup_task_xml()).find(
        f"{NS}Triggers/{NS}LogonTrigger/{NS}UserId").text == "WORKGROUP-PC\\sam"
    monkeypatch.delenv("USERDOMAIN")
    assert scheduler.current_user_id() == "sam"                         # no domain known
    monkeypatch.delenv("USERNAME")
    monkeypatch.setattr(scheduler.getpass, "getuser", lambda: "fallback")
    assert scheduler.current_user_id() == "fallback"


def test_the_principal_and_settings_are_exactly_the_job_tasks():
    """Same least-privilege principal, same battery / missed-start behaviour, and one
    definition of both: the table here equals `task_xml`'s."""
    catchup, job_task = scheduler.catchup_task_xml(USER), scheduler.task_xml(DAILY)
    assert settings_of(catchup) == settings_of(job_task) == {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "AllowHardTerminate": "true",
        "StartWhenAvailable": "true",
        "RunOnlyIfNetworkAvailable": "false",
        "Enabled": "true",
        "Hidden": "false",
        "WakeToRun": "false",
        "ExecutionTimeLimit": "PT0S",      # a catch-up runs several backups: no 72-hour kill
    }
    principal = parse(catchup).find(f"{NS}Principals/{NS}Principal")
    assert principal.find(f"{NS}LogonType").text == "InteractiveToken"
    assert principal.find(f"{NS}RunLevel").text == "LeastPrivilege"
    assert [c.tag.replace(NS, "") for c in principal] == ["LogonType", "RunLevel"]
    assert ET.tostring(parse(catchup).find(f"{NS}Principals")) == \
        ET.tostring(parse(job_task).find(f"{NS}Principals"))
    for forbidden in ("HighestAvailable", "Password", "S4U"):
        assert forbidden not in catchup


def test_the_description_says_what_it_is():
    assert parse(scheduler.catchup_task_xml(USER)).find(
        f"{NS}RegistrationInfo/{NS}Description").text == "Safekeep: catch up missed backups at sign-in"


@pytest.mark.parametrize("python, entry", [
    ("C:\\Python\\python.exe", "C:\\app\\main.py"),                       # no spaces: unquoted
    ("C:\\Program Files\\Python\\python.exe", "C:\\My App\\main.py"),     # spaces: quoted
    ("C:\\Tom & Jerry\\python.exe", "C:\\R&D <x>\\main.py"),              # XML specials
])
def test_the_action_is_the_apps_command_line_plus_catch_up(monkeypatch, python, entry):
    monkeypatch.setattr(scheduler, "_base_argv", lambda: [python, entry])
    exec_ = parse(scheduler.catchup_task_xml(USER)).find(f"{NS}Actions/{NS}Exec")
    command, arguments = exec_.find(f"{NS}Command").text, exec_.find(f"{NS}Arguments").text
    quote = scheduler._quote
    assert command == (f'"{python}"' if " " in python else python)
    assert arguments == f"{quote(entry)} --catch-up"
    assert f"{command} {arguments}" == " ".join(quote(p) for p in scheduler.catchup_argv())
    assert "--run-backup-job" not in arguments
    assert [e.tag.replace(NS, "") for e in exec_] == ["Command", "Arguments"]


def test_a_packaged_build_runs_its_own_executable_with_catch_up(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(
        frozen=True, platform="win32", executable="C:\\Safekeep\\Safekeep.exe"))
    assert scheduler.catchup_argv() == ["C:\\Safekeep\\Safekeep.exe", "--catch-up"]
    assert scheduler.job_argv("x") == ["C:\\Safekeep\\Safekeep.exe", "--run-backup-job", "x"]


def test_the_quoting_rule_is_the_one_shared_function_not_a_copy(monkeypatch):
    monkeypatch.setattr(scheduler, "_quote", lambda part: f"<<{part}>>")
    exec_ = parse(scheduler.catchup_task_xml(USER)).find(f"{NS}Actions/{NS}Exec")
    assert exec_.find(f"{NS}Command").text == f"<<{PYTHON}>>"
    assert exec_.find(f"{NS}Arguments").text == f"<<{ENTRY}>> <<--catch-up>>"
    # and the job tasks change with it: one rule for both
    job_exec = parse(scheduler.task_xml(DAILY)).find(f"{NS}Actions/{NS}Exec")
    assert job_exec.find(f"{NS}Command").text == f"<<{PYTHON}>>"


GOLDEN = r"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Safekeep: catch up missed backups at sign-in</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>DESKTOP-ABC\ankhit</UserId>
      <Delay>PT2M</Delay>
    </LogonTrigger>
  </Triggers>
  <Principals>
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
      <Arguments>C:\app\main.py --catch-up</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def test_golden_catch_up_definition():
    assert scheduler.catchup_task_xml(USER) == GOLDEN


# --- sync_catchup_task on Windows ---------------------------------------------------------

@pytest.fixture
def windows(monkeypatch, tmp_path):
    """The Windows branch on every OS, `_run` a recorder that keeps what the XML file
    held at call time. The temp folder is tmp_path so a leaked file is visible."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="win32",
                                                                 executable=sys.executable))
    seen = types.SimpleNamespace(calls=[], xmls=[], result=(True, "SUCCESS"), raises=None,
                                 delete_result=(False, "ERROR: The system cannot find the file."))

    def fake_run(args):
        seen.calls.append(list(args))
        if args[:2] == ["schtasks", "/create"]:
            assert args[2] == "/xml"
            with open(args[3], "rb") as handle:
                seen.xmls.append(handle.read().decode("utf-16"))
            if seen.raises:
                raise seen.raises
            return seen.result
        assert args[:2] == ["schtasks", "/delete"], f"unexpected scheduler call: {args}"
        return seen.delete_result
    monkeypatch.setattr(scheduler, "_run", fake_run)
    monkeypatch.setattr(scheduler, "current_user_id", lambda: USER)
    return seen


CREATE = ["schtasks", "/create", "/xml", None, "/tn", "Safekeep_CatchUp", "/f"]
DELETE = ["schtasks", "/delete", "/tn", "Safekeep_CatchUp", "/f"]


def shape(calls):
    """Calls with the temp file's own path blanked, so they compare to CREATE."""
    return [[None if i == 3 and c[:2] == ["schtasks", "/create"] else a for i, a in enumerate(c)]
            for c in calls]


def test_the_first_scheduled_job_registers_the_task_from_a_logon_xml(windows):
    assert scheduler.sync_catchup_task([DAILY]) == (True, "SUCCESS")
    assert shape(windows.calls) == [CREATE]
    assert windows.xmls == [scheduler.catchup_task_xml(USER)]            # held the definition at call time
    assert os.listdir(tempfile.gettempdir()) == []                       # temp file removed
    assert windows.calls[0][3].endswith(".xml")


def test_a_second_sync_just_registers_again_with_force_and_never_anything_else(windows):
    scheduler.sync_catchup_task([DAILY])
    scheduler.sync_catchup_task([DAILY, WEEKLY, MANUAL])
    assert shape(windows.calls) == [CREATE, CREATE]                       # /f replaces: idempotent
    assert windows.xmls[0] == windows.xmls[1]


@pytest.mark.parametrize("jobs", [[], [MANUAL], [{"id": "x", "schedule": "hourly"}], [None, "junk"]])
def test_with_no_scheduled_job_the_task_is_removed_and_none_is_created(windows, jobs):
    assert scheduler.sync_catchup_task(jobs) == (True, "")               # "not there" is not an error
    assert windows.calls == [DELETE]


def test_deleting_the_last_scheduled_job_or_switching_it_to_manual_removes_the_task(windows):
    assert scheduler.sync_catchup_task([DAILY, MANUAL])[0] is True
    assert scheduler.sync_catchup_task([MANUAL])[0] is True              # the last one switched to manual
    assert scheduler.sync_catchup_task([])[0] is True                    # ... or deleted
    assert shape(windows.calls) == [CREATE, DELETE, DELETE]


def test_sync_never_touches_a_jobs_own_task(windows):
    scheduler.sync_catchup_task([DAILY, WEEKLY])
    scheduler.sync_catchup_task([MANUAL])
    assert not any(scheduler.TASK_PREFIX in " ".join(c) or scheduler.LEGACY_TASK_PREFIX in " ".join(c)
                   for c in windows.calls)


def test_a_refusal_comes_back_as_a_failure_and_the_temp_file_is_gone(windows):
    windows.result = (False, "ERROR: Access is denied.")
    assert scheduler.sync_catchup_task([DAILY]) == (False, "ERROR: Access is denied.")
    assert os.listdir(tempfile.gettempdir()) == []


@pytest.mark.parametrize("error", [RuntimeError("boom"), OSError("disk gone")])
def test_a_scheduler_that_raises_never_escapes_and_leaves_no_file(windows, error):
    windows.raises = error
    ok, message = scheduler.sync_catchup_task([DAILY])
    assert ok is False and "boom" in message or "disk gone" in message
    assert os.listdir(tempfile.gettempdir()) == []


def test_a_temp_file_that_cannot_be_made_is_a_failure_not_a_crash(windows, monkeypatch):
    monkeypatch.setattr(scheduler.tempfile, "mkstemp",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError("no temp")))
    ok, message = scheduler.sync_catchup_task([DAILY])
    assert ok is False and "no temp" in message and windows.calls == []


def test_reading_the_jobs_file_is_the_default_and_a_damaged_one_touches_nothing(
        windows, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_store, "JOBS_FILE", str(tmp_path / "backup_jobs.json"))
    assert scheduler.sync_catchup_task() == (True, "")                    # no file: no jobs: remove
    assert windows.calls == [DELETE]
    windows.calls.clear()
    backup_utils.save_job(dict(DAILY, source="S", target="T"))
    assert scheduler.sync_catchup_task()[0] is True
    assert shape(windows.calls) == [CREATE]                               # positive control: it did read it
    windows.calls.clear()
    (tmp_path / "backup_jobs.json").write_text('[{"id": "abc"', encoding="utf-8")
    ok, message = scheduler.sync_catchup_task()
    assert ok is False and "left as it was" in message and "damaged" in message
    assert windows.calls == []                                            # NOT read as "no jobs"


def test_linux_has_no_scheduler_and_sync_is_a_quiet_success(monkeypatch):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="linux"))
    monkeypatch.setattr(scheduler, "_run", lambda a: pytest.fail(f"asked schtasks: {a}"))
    monkeypatch.setattr(scheduler, "_launchctl", lambda a: pytest.fail(f"asked launchctl: {a}"))
    assert scheduler.sync_catchup_task([DAILY]) == (True, "")
    assert scheduler.sync_catchup_task([]) == (True, "")
    ok, message = scheduler.register_catchup_task()
    assert ok is False and "Windows and macOS" in message


# --- macOS: written, never run on a Mac -----------------------------------------------------

@pytest.fixture
def mac(monkeypatch, tmp_path):
    """The macOS branch on every OS: the plist goes under tmp_path and `launchctl`
    is a recorder."""
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="darwin",
                                                                 executable=sys.executable))
    path = tmp_path / "LaunchAgents" / f"{scheduler.LAUNCHD_CATCHUP_LABEL}.plist"
    monkeypatch.setattr(scheduler, "launchd_catchup_plist_path", lambda: str(path))
    monkeypatch.setattr(scheduler, "_run", lambda a: pytest.fail(f"macOS asked schtasks: {a}"))
    calls = []
    monkeypatch.setattr(scheduler, "_launchctl", lambda args: calls.append(list(args)) or (True, ""))
    return types.SimpleNamespace(path=path, calls=calls)


def test_a_forced_macos_branch_writes_its_plists_away_from_the_real_home(monkeypatch):
    """conftest's guard, on every OS: nothing but the platform and launchctl is
    stubbed here, which is how plist files once reached the real home on Windows."""
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="darwin",
                                                                 executable=sys.executable))
    monkeypatch.setattr(scheduler, "_launchctl", lambda args: (True, ""))
    paths = [scheduler.launchd_plist_path(DAILY["id"]), scheduler.launchd_catchup_plist_path()]
    real_library = os.path.normcase(os.path.join(os.path.expanduser("~"), "Library") + os.sep)
    for path in paths:        # checked BEFORE anything is written
        assert not os.path.normcase(path).startswith(real_library), path
    assert scheduler.register_task(DAILY)[0] and scheduler.register_catchup_task()[0]
    assert all(os.path.isfile(path) for path in paths)
    scheduler.unregister_task(DAILY["id"])
    scheduler.unregister_catchup_task()
    assert not any(os.path.exists(path) for path in paths)


def test_the_launchd_catch_up_plist_runs_at_load_with_the_same_command_plus_catch_up():
    plist = plistlib.loads(scheduler.launchd_catchup_plist().encode("utf-8"))
    assert plist["Label"] == "com.techcabana.safekeep.catchup"
    assert plist["ProgramArguments"] == [PYTHON, ENTRY, "--catch-up"] == scheduler.catchup_argv()
    assert plist["RunAtLoad"] is True
    assert "StartCalendarInterval" not in plist
    # the job agents' plists are unchanged by the refactor: RunAtLoad false, a calendar
    job_plist = plistlib.loads(scheduler.launchd_plist(DAILY).encode("utf-8"))
    assert job_plist["RunAtLoad"] is False and job_plist["StartCalendarInterval"] == {"Hour": 7, "Minute": 30}


def test_the_label_is_owned_by_the_app_but_is_not_a_job_label():
    assert scheduler.LAUNCHD_CATCHUP_LABEL.startswith("com.techcabana.safekeep.")
    assert not scheduler.LAUNCHD_CATCHUP_LABEL.startswith(scheduler.LAUNCHD_PREFIX)


def test_macos_sync_registers_with_launchctl_and_removes_with_the_last_scheduled_job(mac):
    ok, message = scheduler.sync_catchup_task([DAILY])
    assert ok is True and scheduler.LAUNCHD_CATCHUP_LABEL in message
    domain = scheduler._launchd_domain()
    assert mac.calls == [["bootout", domain, scheduler.LAUNCHD_CATCHUP_LABEL],     # replace a loaded one
                         ["bootstrap", domain, str(mac.path)]]
    assert plistlib.loads(mac.path.read_bytes())["RunAtLoad"] is True
    mac.calls.clear()
    assert scheduler.sync_catchup_task([MANUAL]) == (True, "")
    assert mac.calls == [["bootout", domain, scheduler.LAUNCHD_CATCHUP_LABEL]]
    assert not mac.path.exists()                                                    # the plist is gone


def test_macos_launchctl_refusing_is_reported_not_swallowed(mac, monkeypatch):
    monkeypatch.setattr(scheduler, "_launchctl",
                        lambda args: (False, "Bootstrap failed: 5") if args[0] == "bootstrap" else (True, ""))
    assert scheduler.sync_catchup_task([DAILY]) == (False, "Bootstrap failed: 5")


# --- the task is owned: listing, quarantine --------------------------------------------------

CSV = ('"\\Safekeep_Backup_ab12cd34","N/A","Ready"\r\n'
       '"\\Safekeep_CatchUp","At log on of DESKTOP-ABC\\ankhit","Ready"\r\n'
       '"\\Safekeep_CatchUp","At log on of DESKTOP-ABC\\ankhit","Ready"\r\n'   # listed once per trigger
       '"\\UtilityTool_Backup_99","N/A","Ready"\r\n'
       '"\\Safekeep_CatchUpX","N/A","Ready"\r\n'                                 # a lookalike is not ours
       '"\\Microsoft\\Windows\\Other","N/A","Ready"\r\n')


def test_the_listing_of_owned_tasks_includes_the_catch_up_task_exactly_once(monkeypatch):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(scheduler, "_run", lambda args: (True, CSV))
    names, error = scheduler.list_scheduled_tasks()
    assert error == ""
    assert names == ["Safekeep_Backup_ab12cd34", "Safekeep_CatchUp", "UtilityTool_Backup_99"]


def test_the_macos_listing_includes_the_catch_up_agent(monkeypatch, tmp_path):
    monkeypatch.setattr(scheduler, "sys", types.SimpleNamespace(platform="darwin"))
    folder = tmp_path / "Library" / "LaunchAgents"
    folder.mkdir(parents=True)
    for name in (f"{scheduler.LAUNCHD_PREFIX}.ab12.plist", "com.techcabana.safekeep.catchup.plist",
                 "com.techcabana.safekeep.catchupx.plist", "com.apple.other.plist"):
        (folder / name).write_text("x")
    monkeypatch.setattr(scheduler, "launchd_plist_path", lambda job_id, legacy=False: str(folder / "x.plist"))
    names, error = scheduler.list_scheduled_tasks()
    assert error == "" and names == [f"{scheduler.LAUNCHD_PREFIX}.ab12", "com.techcabana.safekeep.catchup"]


# --- the call sites ----------------------------------------------------------------------------

def test_the_facade_exports_the_catch_up_functions():
    for name in ("sync_catchup_task", "register_catchup_task", "unregister_catchup_task",
                 "catchup_task_xml", "CATCHUP_TASK_NAME"):
        assert getattr(backup_utils, name) is getattr(scheduler, name)


def test_the_gui_start_syncs_once_and_says_so_when_it_cannot(monkeypatch, capsys):
    import main
    calls = []
    monkeypatch.setattr(scheduler, "sync_catchup_task", lambda *a: calls.append(a) or (True, ""))
    monkeypatch.setattr(backup_utils, "sync_catchup_task", scheduler.sync_catchup_task)
    main.sync_catchup_at_startup()
    assert calls == [()] and capsys.readouterr().out == ""
    monkeypatch.setattr(backup_utils, "sync_catchup_task", lambda: (False, "denied"))
    main.sync_catchup_at_startup()
    assert "[WARN] denied" in capsys.readouterr().out


def test_main_syncs_the_catch_up_right_after_the_task_migration():
    """`main()` is the GUI start: migration re-registers each job's own task, then the
    catch-up is synced once (this also gives jobs scheduled BEFORE this card their task).
    The UI smoke tests (tests/test_ui_catchup.py) watch the real call; this pins the order."""
    import inspect
    import main
    body = inspect.getsource(main.main)
    assert body.index("migrate_tasks()") < body.index("sync_catchup_at_startup()")
