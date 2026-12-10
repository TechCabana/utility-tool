# tests/test_notify.py
# Card QEKju5pw, part 1: a failed or leaky unattended run raises one desktop
# notification, a quiet one raises none, and the notifier can never change what a run
# prints or exits with. NO test here raises a real notification: tests/conftest.py sets
# SAFEKEEP_NO_NOTIFY for the whole session (child processes inherit it) and replaces the
# one process-spawning seam, `utils.notify._run_process`, with a function that fails the
# test; the mechanism tests below swap in a recorder and switch the kill switch off for
# that one test only. The toast script is NEVER run whole: it is parsed (syntax only), and
# its first half -- which builds the toast XML and touches no notification API -- is run to
# prove hostile text comes out as inert text.
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pytest

from utils import backup_utils, catchup, jobs_store, notify, runlog, status
from utils.jobs_store import FINISHED_UTC_FORMAT

# The real seam, taken at import time: the autouse guard in conftest.py replaces
# `notify._run_process` for every test, so this is the only way to test the real one
# (and only with `subprocess.run` itself faked).
REAL_RUN_PROCESS = notify._run_process

UTC = timezone.utc
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
D = timedelta(days=1)

HOSTILE_NAMES = [
    'Photos "quoted" and \'single\'',
    "$(Get-Date) ${env:APPDATA} $env:SAFEKEEP_TOAST_TEXT",
    "back`tick `$(calc)",
    "a; calc.exe; b",
    "a & calc | b && c || d",
    "<script>alert(1)</script> <b>bold</b> &amp;",
    "greater > than < less",
    "%PATH% %APPDATA% %SystemRoot%",
    "line one\nline two\r\nline three\ttab",
    "N" * 10000,
    "Fotos \u00fc\u00f1\u00ee\u00e7\u00f8d\u00e9 \u65e5\u672c\u8a9e \U0001f600 \u202eevil",
    "",
    "-Command",
    "-EncodedCommand ZQBjAGgAbwA=",
    "../../..\\..\\windows\\system32",
]


@pytest.fixture(autouse=True)
def isolated_jobs_file(tmp_path, monkeypatch):
    """The jobs file under tmp_path, and the machine's zone pinned to UTC."""
    monkeypatch.setattr(jobs_store, "JOBS_FILE", str(tmp_path / "backup_jobs.json"))
    monkeypatch.setattr(status, "_LOCAL_TZ", UTC)


@pytest.fixture
def cli():
    """main.py's functions (imports PySide6 but builds no QApplication)."""
    import main
    return main


@pytest.fixture
def toasts(monkeypatch):
    """Replace the notifier itself: a list of `(title, message)` it was asked for."""
    calls = []

    def fake(title, message):
        calls.append((title, message))
        return True
    monkeypatch.setattr(notify, "notify", fake)
    return calls


@pytest.fixture
def spawned(monkeypatch):
    """The mechanism under test with the process seam recorded: the kill switch is
    off, the platform is Windows, and `_run_process` records `(argv, env, timeout)`
    and exits 0. Anything but the recorder reaching a real process would be the
    conftest guard's failure."""
    monkeypatch.delenv(notify.NO_NOTIFY_ENV, raising=False)
    monkeypatch.setattr(notify.sys, "platform", "win32")
    calls = []

    def record(argv, env, timeout):
        calls.append((list(argv), dict(env) if env is not None else None, timeout))
        return 0
    monkeypatch.setattr(notify, "_run_process", record)
    return calls


# --- building jobs and results ----------------------------------------------------------

def make_job(name="Nightly", schedule="daily", **fields):
    """A saved job whose last good backup is 2 hours old; `fields` override."""
    job = backup_utils.new_job(name, "S", "T", schedule=schedule)
    job.update(last_run="2026-12-05T10:00:00", last_result="ok",
               last_finished_utc=(NOW - timedelta(hours=2)).strftime(FINISHED_UTC_FORMAT),
               last_precheck={"problems": 0})
    job.update(fields)
    backup_utils.save_job(job)
    return job


def stub_run(monkeypatch, *results):
    """Make `run_job` return each of `results` in turn (the last one repeats), and
    return the list of job ids it was handed."""
    seen, queue = [], list(results)

    def run_job(job, *args, **kwargs):
        seen.append(job["id"])
        return dict(queue.pop(0) if len(queue) > 1 else queue[0])
    monkeypatch.setattr(backup_utils, "run_job", run_job)
    return seen


FAILED = {"ok": False, "message": "Backup failed: The disk is full. Nothing was pruned.",
          "cause": "no_space"}
OK = {"ok": True, "message": "Backed up 2 files.", "files": 2,
      "finished_utc": NOW.strftime(FINISHED_UTC_FORMAT)}


def ok_with(**extra):
    """A finished ok result carrying `extra` (what the run left behind)."""
    return dict(OK, **extra)


# --- (1) the Done-when: a failed scheduled run notifies, a good one does not -------------

def test_a_failed_scheduled_run_notifies_with_the_job_name_and_the_reason(cli, toasts, monkeypatch, capsys):
    job = make_job("Family photos")
    stub_run(monkeypatch, FAILED)
    assert cli.run_backup_job_cli(job["id"]) == 1
    ((title, message),) = toasts
    assert title == "Safekeep: Family photos needs attention"
    assert message.startswith("The last backup failed: The disk is full.")
    assert "\n" not in message and len(message) <= notify.MESSAGE_MAX


def test_a_successful_scheduled_run_notifies_nothing(cli, toasts, monkeypatch):
    job = make_job()
    stub_run(monkeypatch, OK)
    assert cli.run_backup_job_cli(job["id"]) == 0
    assert toasts == []


def test_a_real_failed_run_notifies_and_the_real_good_run_after_it_does_not(tmp_path, cli, toasts):
    """Through the real engine, not a stubbed result: a source that is gone fails
    the run, the notification names it, and fixing the source makes the next run quiet."""
    source, target = tmp_path / "src", tmp_path / "dst"
    target.mkdir()
    job = backup_utils.new_job("Docs", str(source), str(target), schedule="daily")
    job["last_precheck"] = {"problems": 0}
    backup_utils.save_job(job)
    assert cli.run_backup_job_cli(job["id"]) == 1                       # no source folder
    assert len(toasts) == 1 and toasts[0][0] == "Safekeep: Docs needs attention"
    assert "The last backup failed" in toasts[0][1]
    source.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    assert cli.run_backup_job_cli(job["id"]) == 0
    assert len(toasts) == 1                                             # still just the first one


def test_one_job_through_status_notify_banner_and_catch_up_with_the_real_engine(
        tmp_path, cli, toasts, monkeypatch):
    """Review gate, batch 8: cards 64, 65 and 66 read one status; follow ONE daily job
    through real scheduled runs and check every reader agrees at each step."""
    from utils import attention, preflight
    if os.name != "nt":
        # A POSIX root always exists, so an unplugged drive cannot be told apart by
        # its path there; stand in for one (both modules that ask are pointed at it).
        real = preflight.nearest_existing_ancestor
        fake = lambda path: None if str(path).startswith("/nonexistent-gate8") else real(path)
        monkeypatch.setattr(preflight, "nearest_existing_ancestor", fake)
        monkeypatch.setattr(catchup, "nearest_existing_ancestor", fake)
    source, target = tmp_path / "src", tmp_path / "dst"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    job = backup_utils.new_job("Docs", str(source), str(target), schedule="daily")
    job["last_precheck"] = {"problems": 0}
    backup_utils.save_job(job)

    def readers(now):
        """(state, banner labels, catch-up picks) for the job as stored, at `now`."""
        stored = backup_utils.get_job(job["id"])
        return (status.job_status(stored, now).state,
                [item.label for item in attention.attention_items([stored], now)],
                [picked["id"] for picked in catchup.select_catchup_jobs([stored], now)])

    # 1. a good scheduled run: protected everywhere, nothing said
    assert cli.run_backup_job_cli(job["id"]) == 0
    now = datetime.now(UTC)
    assert readers(now) == ("protected", [], []) and toasts == []

    # 2. the source vanishes: one toast, the banner shows it, the catch-up leaves it
    #    to the next calendar run (its last good backup is fresh)
    (source / "a.txt").unlink()
    source.rmdir()
    assert cli.run_backup_job_cli(job["id"]) == 1
    assert [title for title, _ in toasts] == ["Safekeep: Docs needs attention"]
    assert os.sep not in toasts[0][1] and "src" in toasts[0][1]       # the folder's name, not its path
    assert readers(now) == ("failed", ["Failed"], [])

    # 3. the source is back but the backup drive is unplugged: waiting, quiet
    source.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    stored = backup_utils.get_job(job["id"])
    stored["target"] = "Q:\\gate8-not-a-drive\\dst" if os.name == "nt" else "/nonexistent-gate8/dst"
    backup_utils.save_job(stored)
    assert cli.run_backup_job_cli(job["id"]) == 1
    assert len(toasts) == 1                                           # no second toast
    assert readers(now) == ("waiting_for_drive", [], [])

    # 4. ten days later the drive is still away: the banner says so, the catch-up
    #    picks the job but skips it without writing a result
    later = now + 10 * D
    state, labels, picked = readers(later)
    assert state == "waiting_for_drive" and picked == [job["id"]]
    assert labels == ["Overdue by 9 days, drive not connected"]
    before = json.dumps(backup_utils.get_job(job["id"]), sort_keys=True)
    said = []
    assert catchup.catch_up(backup_utils.load_jobs(), later,
                            lambda j: pytest.fail("ran a job whose drive is away"), said.append) == 0
    assert said[0].startswith("Skipped (drive not connected)")
    assert json.dumps(backup_utils.get_job(job["id"]), sort_keys=True) == before


# --- (2) the table of outcomes -----------------------------------------------------------

@pytest.mark.parametrize("label, result, title_end", [
    ("failed", FAILED, "needs attention"),
    ("ok_skipped", ok_with(errors=["x/a.txt: locked", "b.txt: locked"], not_copied=2), "finished with a note"),
    ("ok", OK, None),
    ("ok_changed", ok_with(changed=1, changed_sample=["a.txt"]), None),
    ("ok_links", ok_with(links_skipped=1, links_sample=["link"]), None),
    ("ok_pruning_held", ok_with(pruning_held=True, baseline_files=10, files=2), None),
    ("cancelled", {"ok": False, "cancelled": True, "message": "Backup cancelled"}, None),
    ("waiting_for_drive", {"ok": False, "cause": "target_unavailable",
                           "message": "The target drive is not available."}, None),
])
def test_what_notifies_and_what_does_not(label, result, title_end, cli, toasts, monkeypatch):
    job = make_job("Table")
    stub_run(monkeypatch, result)
    cli.run_backup_job_cli(job["id"])
    if title_end is None:
        assert toasts == [], label
    else:
        ((title, _message),) = toasts
        assert title == f"Safekeep: Table {title_end}", label


def test_a_skipped_files_run_says_how_many_and_names_the_files_only(cli, toasts, monkeypatch):
    job = make_job("Skippy")
    errors = [f"deep/folder/f{i}.txt: locked" for i in range(7)]
    stub_run(monkeypatch, ok_with(errors=errors, not_copied=7))
    assert cli.run_backup_job_cli(job["id"]) == 0
    ((title, message),) = toasts
    assert title == "Safekeep: Skippy finished with a note"
    assert message == "7 files were not copied: f0.txt, f1.txt, f2.txt, f3.txt, f4.txt and 2 more."
    assert "deep" not in message and "locked" not in message          # a name, never a path or OS text


def test_one_skipped_file_reads_in_the_singular(cli, toasts, monkeypatch):
    job = make_job()
    stub_run(monkeypatch, ok_with(errors=["a.txt: locked"], not_copied=1))
    cli.run_backup_job_cli(job["id"])
    assert toasts[0][1] == "1 file was not copied: a.txt."


def test_a_run_refused_as_busy_notifies_nothing_and_exits_4(cli, toasts, monkeypatch):
    job = make_job()
    stub_run(monkeypatch, {"ok": False, "busy": True, "message": "Already running."})
    assert cli.run_backup_job_cli(job["id"]) == 4
    assert toasts == []


def test_a_busy_result_never_notifies_even_when_the_stored_job_reads_as_failed(toasts):
    """`_run_headless_job` returns before judging a busy run; the judge refuses it too,
    so a caller that forgot would still not announce a run that never happened."""
    job = make_job(last_result="failed: The disk is full.", last_cause="no_space")
    busy = {"ok": False, "busy": True, "message": "Already running."}
    assert notify.notify_run(backup_utils.get_job(job["id"]), busy, NOW, "scheduled") is False
    assert toasts == []
    assert notify.notify_run(backup_utils.get_job(job["id"]), FAILED, NOW, "scheduled") is True


def test_a_catch_up_skip_for_a_missing_drive_notifies_nothing(tmp_path, cli, toasts, monkeypatch):
    job = make_job("Gone", last_finished_utc=(NOW - 10 * D).strftime(FINISHED_UTC_FORMAT))
    seen = stub_run(monkeypatch, FAILED)
    monkeypatch.setattr(catchup, "nearest_existing_ancestor", lambda path: None)
    assert cli.catch_up_cli() == 0
    assert seen == [] and toasts == []                                  # never ran, never told


def test_only_scheduled_and_catchup_runs_notify_a_manual_run_does_not(toasts):
    job = make_job(last_result="failed: The disk is full.", last_cause="no_space")
    stored = backup_utils.get_job(job["id"])
    for trigger in ("manual", "cli", "recovery", "auto", ""):
        assert notify.notify_run(stored, FAILED, NOW, trigger) is False
    assert toasts == []
    for trigger in ("scheduled", "catchup"):
        assert notify.notify_run(stored, FAILED, NOW, trigger) is True
    assert len(toasts) == 2                                             # positive control: they did


# --- (3) an interrupted run reads from the status --------------------------------------------

def test_a_job_the_status_reads_as_interrupted_notifies_with_the_status_reason(toasts):
    job = make_job("Crashy", last_run="2026-12-05T09:00:00",
                   last_result="interrupted: started 2026-12-05T09:00:00 and never finished")
    assert notify.notify_run(backup_utils.get_job(job["id"]), FAILED, NOW, "scheduled") is True
    ((title, message),) = toasts
    assert title == "Safekeep: Crashy needs attention"
    assert message.startswith("The last backup was interrupted (started ")
    assert "never finished" in message


def test_a_previous_interrupted_run_that_this_run_replaced_with_a_good_backup_is_quiet(
        cli, toasts, monkeypatch, capsys):
    """The status after the record is Protected, and the run already warned on stderr
    and wrote the run-log line: no toast for a job that is safe again."""
    job = make_job("Phoenix", last_result="interrupted: started 2026-12-04T20:00:00 and never finished",
                   last_run="2026-12-04T20:00:00")
    stub_run(monkeypatch, OK)
    assert cli.run_backup_job_cli(job["id"]) == 0
    assert "interrupted" in capsys.readouterr().err.lower()
    assert toasts == []


def test_an_interrupted_previous_run_followed_by_a_failing_one_notifies_once_for_the_failure(
        cli, toasts, monkeypatch):
    job = make_job("Twice", last_result="interrupted: started 2026-12-04T20:00:00 and never finished",
                   last_run="2026-12-04T20:00:00")
    stub_run(monkeypatch, FAILED)
    assert cli.run_backup_job_cli(job["id"]) == 1
    ((title, message),) = toasts
    assert title == "Safekeep: Twice needs attention" and "disk is full" in message


# --- (4) a catch-up: per job, then at most three, the rest folded --------------------------

def old_jobs(count):
    """`count` daily jobs whose last good backup is 10 days old."""
    return [make_job(f"Job {i}", last_finished_utc=(datetime.now(UTC) - 10 * D).strftime(FINISHED_UTC_FORMAT))
            for i in range(count)]


def test_a_catch_up_notifies_per_failed_job_and_not_for_the_ones_that_worked(cli, toasts, monkeypatch):
    jobs = old_jobs(3)
    stub_run(monkeypatch, FAILED, OK, FAILED)
    assert cli.catch_up_cli() == 1
    assert [title for title, _ in toasts] == ["Safekeep: Job 0 needs attention",
                                              "Safekeep: Job 2 needs attention"]


def test_a_catch_up_raises_three_toasts_and_folds_the_rest_into_one(cli, toasts, monkeypatch):
    old_jobs(5)
    stub_run(monkeypatch, FAILED)
    assert cli.catch_up_cli() == 1
    titles = [title for title, _ in toasts]
    assert titles == ["Safekeep: Job 0 needs attention", "Safekeep: Job 1 needs attention",
                      "Safekeep: Job 2 needs attention", "Safekeep: 2 more backups need attention"]


def test_exactly_three_failures_are_all_named_and_nothing_is_folded(cli, toasts, monkeypatch):
    old_jobs(3)
    stub_run(monkeypatch, FAILED)
    cli.catch_up_cli()
    assert len(toasts) == 3 and not any("more backups" in title for title, _ in toasts)


def test_the_batch_limit_does_not_leak_into_a_later_scheduled_run(cli, toasts, monkeypatch):
    old_jobs(4)
    stub_run(monkeypatch, FAILED)
    cli.catch_up_cli()
    toasts.clear()
    job = make_job("Later")
    assert cli.run_backup_job_cli(job["id"]) == 1
    assert [title for title, _ in toasts] == ["Safekeep: Later needs attention"]


# --- (4b) review gate, batch 8: a run that ends with nothing stored is not silent ------------

def damage_jobs_file():
    """Truncate the jobs file mid-JSON, as a crash or a full disk would."""
    with open(jobs_store.JOBS_FILE, "w", encoding="utf-8") as handle:
        handle.write('[{"id": "ab')


def test_a_scheduled_run_that_finds_the_jobs_file_damaged_notifies_with_constant_text(cli, toasts, capsys):
    job = make_job("Family photos")
    damage_jobs_file()
    assert cli.run_backup_job_cli(job["id"]) == 3
    assert toasts == [(notify.JOBS_DAMAGED_TITLE, notify.JOBS_DAMAGED_TEXT)]
    assert "[ERROR]" in capsys.readouterr().err                 # the run's own line is unchanged


def test_a_catch_up_that_finds_the_jobs_file_damaged_notifies_once(cli, toasts, monkeypatch):
    old_jobs(2)
    damage_jobs_file()
    stub_run(monkeypatch, OK)
    assert cli.catch_up_cli() == 3
    assert toasts == [(notify.JOBS_DAMAGED_TITLE, notify.JOBS_DAMAGED_TEXT)]


def test_a_result_that_cannot_be_recorded_because_the_file_broke_notifies_damaged(cli, toasts, monkeypatch):
    job = make_job("Docs")
    stub_run(monkeypatch, FAILED)

    def broken(*_args, **_kwargs):
        raise jobs_store.JobsFileCorrupt("damaged meanwhile")
    monkeypatch.setattr(backup_utils, "record_run", broken)
    assert cli.run_backup_job_cli(job["id"]) == 3
    assert toasts == [(notify.JOBS_DAMAGED_TITLE, notify.JOBS_DAMAGED_TEXT)]


@pytest.mark.parametrize("result, expected", [
    (FAILED, ["Safekeep: Docs needs attention"]),
    (OK, []),
    ({"ok": False, "cancelled": True, "message": "Cancelled."}, []),
])
def test_a_failed_run_whose_result_cannot_be_recorded_still_notifies(cli, toasts, monkeypatch, result, expected):
    """The jobs-file lock timed out: the stored job still reads its PREVIOUS (good)
    outcome, so judging the stored status would stay quiet about a real failure."""
    job = make_job("Docs")
    stub_run(monkeypatch, result)

    def locked(*_args, **_kwargs):
        raise OSError("the jobs file lock timed out")
    monkeypatch.setattr(backup_utils, "record_run", locked)
    assert cli.run_backup_job_cli(job["id"]) == (0 if result.get("ok") else 1)
    assert [title for title, _ in toasts] == expected
    if expected:
        assert toasts[0][1].startswith("Backup failed: The disk is full.")


def test_a_manual_trigger_never_notifies_for_a_damaged_file_or_an_unrecorded_run(toasts):
    assert notify.notify_jobs_damaged("manual") is False
    assert notify.notify_unrecorded({"name": "x"}, FAILED, "manual") is False
    assert toasts == []


# --- (5) the notifier can never change a run ------------------------------------------------

def run_and_capture(cli, job_id, capsys):
    """Run the job as the scheduled task does; return (exit code, stdout, stderr)."""
    code = cli.run_backup_job_cli(job_id)
    out, err = capsys.readouterr()
    return code, out, err


@pytest.mark.parametrize("make_result", [FAILED, OK, ok_with(errors=["a.txt: locked"], not_copied=1)])
def test_a_broken_notifier_changes_neither_the_exit_code_nor_one_printed_line(
        make_result, cli, monkeypatch, capsys):
    job = make_job("Same")
    stub_run(monkeypatch, make_result)
    monkeypatch.setattr(notify, "notify", lambda title, message: False)
    baseline = run_and_capture(cli, job["id"], capsys)

    for label, behaviour in {
            "returns False": lambda title, message: False,
            "raises": lambda title, message: (_ for _ in ()).throw(RuntimeError("boom")),
            "times out": lambda title, message: (_ for _ in ()).throw(
                subprocess.TimeoutExpired("powershell", 15)),
    }.items():
        monkeypatch.setattr(notify, "notify", behaviour)
        assert run_and_capture(cli, job["id"], capsys) == baseline, label

    # and the judgement itself failing (not just the delivery) is swallowed too
    monkeypatch.setattr(notify, "notify_run", lambda *a: (_ for _ in ()).throw(ValueError("judged badly")))
    assert run_and_capture(cli, job["id"], capsys) == baseline


def test_a_real_notifier_failing_inside_notify_never_escapes_and_prints_nothing(
        spawned, monkeypatch, capsys):
    """The seam raising every kind of error: `notify` returns False, prints nothing,
    and leaves one name-free line in notify.log."""
    for error in (OSError("no powershell"), subprocess.TimeoutExpired("powershell", 15),
                  ValueError("embedded null"), RuntimeError("anything")):
        def explode(argv, env, timeout, error=error):
            raise error
        monkeypatch.setattr(notify, "_run_process", explode)
        assert notify.notify("Safekeep: Secret Name needs attention", "reason") is False
    assert capsys.readouterr() == ("", "")
    log = open(os.path.join(runlog._logs_dir(), notify.LOG_NAME), encoding="utf-8").read()
    assert log.count("\n") == 4 and "Secret Name" not in log
    assert "TimeoutExpired" in log


def test_a_non_zero_exit_is_false_and_logged(spawned, monkeypatch):
    monkeypatch.setattr(notify, "_run_process", lambda argv, env, timeout: 1)
    assert notify.notify("t", "m") is False
    assert "code 1" in open(os.path.join(runlog._logs_dir(), notify.LOG_NAME), encoding="utf-8").read()


def test_the_log_is_trimmed_and_never_raises_on_an_unwritable_folder(monkeypatch, tmp_path):
    folder = tmp_path / "logs"
    monkeypatch.setattr(runlog, "_logs_dir", lambda: str(folder))
    for i in range(1500):
        notify._log(f"line {i} " + "x" * 50)
    path = folder / notify.LOG_NAME
    assert path.stat().st_size <= notify.LOG_MAX_BYTES + 400
    assert len(path.read_text(encoding="utf-8").splitlines()) <= 600
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(runlog, "_logs_dir", lambda: str(blocker / "logs"))   # cannot be a folder
    notify._log("must not raise")


# --- (6) the mechanism: text only ever in the environment --------------------------------

def test_the_command_line_is_one_constant_and_holds_no_user_text(spawned):
    expected = notify.toast_command()
    assert expected[1:7] == ["-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", notify.TOAST_SCRIPT]
    assert expected[0].lower().endswith("powershell.exe")
    assert expected == notify.toast_command()                           # same every call
    for name in HOSTILE_NAMES:
        assert notify.notify(f"Safekeep: {name} needs attention", f"The last backup failed: {name}") is True
    assert len(spawned) == len(HOSTILE_NAMES)
    for argv, env, timeout in spawned:
        assert argv == expected and timeout == notify.TOAST_TIMEOUT == 15
    # No script text ever varied with the name: the whole script is a module constant.
    assert "Safekeep:" not in notify.TOAST_SCRIPT


def test_the_text_travels_in_exactly_two_environment_variables_cleaned_and_capped(spawned):
    for name in HOSTILE_NAMES:
        title, message = f"Safekeep: {name} needs attention", f"The last backup failed: {name}"
        assert notify.notify(title, message) is True
        _argv, env, _timeout = spawned[-1]
        added = {key: value for key, value in env.items() if os.environ.get(key) != value}
        assert set(added) == {notify.TITLE_ENV, notify.TEXT_ENV}
        for value in added.values():
            assert value and "\n" not in value and "\r" not in value and "\t" not in value
            assert all(ch.isprintable() for ch in value)
        assert len(added[notify.TITLE_ENV]) <= notify.TITLE_MAX
        assert len(added[notify.TEXT_ENV]) <= notify.MESSAGE_MAX
    short = spawned[0][1]                                              # 'Photos "quoted" and ...'
    assert 'Photos "quoted" and \'single\'' in short[notify.TITLE_ENV]  # verbatim: nothing was "escaped" in Python
    dollar = spawned[1][1]
    assert "$(Get-Date) ${env:APPDATA}" in dollar[notify.TITLE_ENV]    # still inert text, not mangled
    assert spawned[11][1][notify.TITLE_ENV] == "Safekeep:  needs attention".replace("  ", " ")


def test_toast_env_never_passes_an_empty_value_and_strips_what_is_not_text():
    env = notify.toast_env("", "")
    assert env == {notify.TITLE_ENV: "Safekeep", notify.TEXT_ENV: "Safekeep needs your attention."}
    env = notify.toast_env("a\nb\x00c\u202ed\ud800e", "x" * 500)
    assert env[notify.TITLE_ENV] == "a b c d e"
    assert env[notify.TEXT_ENV].endswith("...") and len(env[notify.TEXT_ENV]) == notify.MESSAGE_MAX


def test_the_real_process_seam_is_called_hidden_with_a_timeout_and_a_closed_stdin(monkeypatch):
    seen = {}

    class Done:
        returncode = 0

    def fake_run(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return Done()
    monkeypatch.setattr(notify.subprocess, "run", fake_run)
    assert REAL_RUN_PROCESS(["x"], {"A": "1"}, 15) == 0
    assert seen["argv"] == ["x"] and seen["env"] == {"A": "1"} and seen["timeout"] == 15
    assert seen["capture_output"] is True and seen["stdin"] == subprocess.DEVNULL
    assert seen["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)


def test_the_kill_switch_stops_everything_before_a_process_is_built(spawned, monkeypatch):
    monkeypatch.setenv(notify.NO_NOTIFY_ENV, "1")
    assert notify.notify("t", "m") is False
    assert spawned == []


# --- (7) the other platforms --------------------------------------------------------------------

def test_macos_passes_the_text_as_argv_items_never_inside_the_script(spawned, monkeypatch):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    for name in HOSTILE_NAMES:
        assert notify.notify(f"Safekeep: {name}", f'reason "{name}" \\ \'') is True
    constant = notify.mac_command("T", "M")[:-2]
    for argv, env, _timeout in spawned:
        assert argv[:-2] == constant and env is None
        script = " ".join(argv[:-2])
        assert "Safekeep" not in script and "reason" not in script
        assert argv[-2].startswith("Safekeep") and argv[-1].startswith("reason")
    assert constant == ["osascript", "-e", "on run argv",
                        "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                        "-e", "end run"]


def test_linux_and_other_platforms_do_nothing_and_say_false(spawned, monkeypatch):
    for platform in ("linux", "freebsd13", "cygwin"):
        monkeypatch.setattr(notify.sys, "platform", platform)
        assert notify.notify("t", "m") is False
    assert spawned == []


# --- (8) the words ------------------------------------------------------------------------------------

def test_absolute_paths_in_a_reason_are_reduced_to_their_last_name():
    text = ("The last backup failed: Cannot write C:\\Users\\Me\\Backups\\Photos\\a.jpg. "
            "Also //server/share/x/y.txt, /home/me/docs/b.txt and \\\\nas\\share\\c.txt!")
    cleaned = notify.scrub_paths(text)
    assert "Users" not in cleaned and "home" not in cleaned and "share" not in cleaned
    assert cleaned == ("The last backup failed: Cannot write a.jpg. "
                       "Also y.txt, b.txt and c.txt!")
    assert notify.scrub_paths("one/two and 5/10 and a.b/c") == "one/two and 5/10 and a.b/c"


@pytest.mark.parametrize("text, expected", [
    ("Source folder not found: C:\\Users\\Jane Doe\\AppData\\Local\\Temp\\x y\\src. The last good",
     "Source folder not found: src. The last good"),
    ("Cannot read \\\\nas\\Family Photos\\2024\\a.jpg, skipped", "Cannot read a.jpg, skipped"),
    ("/Users/Jane Doe/Documents/report.pdf could not be read", "report.pdf could not be read"),
    ("C:\\One Two\\a.txt and D:\\Three Four\\b.txt", "a.txt and b.txt"),
])
def test_a_path_with_spaces_in_its_folders_is_reduced_to_its_last_name(text, expected):
    """Review gate, batch 8: the match used to stop at the first space, so a profile
    folder like "Jane Doe" put the rest of the tree (and the user's name) in the toast."""
    cleaned = notify.scrub_paths(text)
    assert cleaned == expected
    assert "Jane" not in cleaned and "Doe" not in cleaned and "Photos" not in cleaned


def test_a_failure_reason_with_a_path_reaches_the_toast_without_it(toasts):
    job = make_job("Pathy", last_result="failed: Cannot write D:\\Backups\\Pathy\\x.bin. Nothing pruned.",
                   last_cause="target_write_failed")
    assert notify.notify_run(backup_utils.get_job(job["id"]), FAILED, NOW, "scheduled")
    assert "D:" not in toasts[0][1] and "Backups" not in toasts[0][1] and "x.bin" in toasts[0][1]


def test_a_long_name_and_a_long_reason_are_capped_to_one_line(toasts):
    job = make_job("N" * 500, last_result="failed: " + "word " * 200, last_cause="target_write_failed")
    assert notify.notify_run(backup_utils.get_job(job["id"]), FAILED, NOW, "scheduled")
    ((title, message),) = toasts
    assert len(title) <= len("Safekeep:  needs attention") + notify.NAME_MAX
    assert len(message) <= notify.MESSAGE_MAX and message.endswith("...") and "\n" not in message


def test_a_nameless_job_is_called_a_backup_and_junk_never_raises(toasts):
    assert notify.notify_run({"id": "x", "name": 12345, "last_result": "failed: boom"}, FAILED, NOW, "scheduled")
    assert toasts[0][0] == "Safekeep: 12345 needs attention"
    for junk in (None, [], "text", {"last_result": 5}):
        notify.notify_run(junk, FAILED, NOW, "scheduled")
        notify.notify_run({"id": "y"}, junk, NOW, "scheduled")
    assert notify.notify_run({"id": "z", "name": "\n\t"}, None, NOW, "scheduled") is False


# --- (9) the PowerShell script, parsed and its first half run (Windows only) ---------------------------

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell only")


def powershell(script, env=None):
    """Run `script` in Windows PowerShell hidden; (exit code, stdout)."""
    done = subprocess.run([notify.powershell_path(), "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, env=env, timeout=120, stdin=subprocess.DEVNULL)
    return done.returncode, done.stdout.decode("utf-8", errors="replace")


PARSE = ("$errs = $null; $tokens = $null; "
         "[void][System.Management.Automation.Language.Parser]::ParseInput($env:SCRIPT_TEXT, [ref]$tokens, [ref]$errs); "
         "if ($errs) { $errs | ForEach-Object { [Console]::Error.WriteLine($_.Message) } }; "
         "exit @($errs).Count")


@windows_only
def test_the_toast_script_parses_with_no_errors_and_a_broken_one_does_not():
    """SYNTAX ONLY: the parser never runs the script, so no notification is raised."""
    env = dict(os.environ, SCRIPT_TEXT=notify.TOAST_SCRIPT)
    code, _out = powershell(PARSE, env)
    assert code == 0
    bad = powershell(PARSE, dict(os.environ, SCRIPT_TEXT="if ($x -eq ( { "))[0]     # positive control
    assert bad != 0


@windows_only
def test_hostile_text_becomes_inert_toast_text_in_the_xml_the_script_builds():
    """Runs the BUILD half only (escape + build the XML; no notification type is even
    loaded) and reads the XML back: every hostile string must come out as the text of the
    two <text> elements, with no markup, attribute or element injected."""
    assert "ToastNotification" not in notify._BUILD and "Show" not in notify._BUILD
    prefix = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    for name in HOSTILE_NAMES:
        title, message = f"Safekeep: {name} needs attention", f"The last backup failed: {name} </text><x/>"
        text = notify.toast_env(title, message)
        code, out = powershell(prefix + notify._BUILD + "[Console]::Out.Write($xml.GetXml())",
                               dict(os.environ, **text))
        assert code == 0, (name, out)
        root = ET.fromstring(out)
        assert root.tag == "toast" and [el.tag for el in root.iter()] == ["toast", "visual", "binding", "text", "text"]
        texts = [el.text or "" for el in root.iter("text")]
        assert texts == [text[notify.TITLE_ENV], text[notify.TEXT_ENV]], name
        assert root.find("visual/binding").attrib == {"template": "ToastGeneric"}
