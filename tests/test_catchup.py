# tests/test_catchup.py
# Card 2YDbtx5z: the sign-in catch-up (`main.py --catch-up`, `utils/catchup.py`).
# Four things are shown here, each against REAL job files, trees and locks under
# tmp_path (conftest redirects the app-data, locks and logs folders):
#   * WHICH jobs it selects: exactly the overdue scheduled ones, by the status
#     card's own rule (`status.is_overdue`, grace included), never a manual one
#   * WHAT it does with them: runs each through `run_job` and `record_run` with the
#     run-log trigger "catchup", skips a busy job or a missing drive WITHOUT
#     recording a failure, never lets one job stop the next
#   * the exit codes (0 / 1 / 3 / 4, and 2 for stray arguments) and the one-at-a-time lock
#   * one real `python main.py --catch-up` subprocess, end to end
# The scheduler is not involved here (see tests/test_catchup_task.py).
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from helpers import app_data_dir
from utils import backup_utils, catchup, jobs_store, locks, runlog, status, versions
from utils.jobs_store import FINISHED_UTC_FORMAT

REPO = Path(__file__).resolve().parent.parent
UTC = timezone.utc
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
H, D = timedelta(hours=1), timedelta(days=1)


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


# --- building jobs ---------------------------------------------------------------------

def finished(age, now=NOW):
    """`age` before `now` as the `last_finished_utc` text a job carries."""
    return (now - age).strftime(FINISHED_UTC_FORMAT)


def dict_job(job_id="j1", age=10 * D, schedule="daily", **fields):
    """A plain scheduled job dict whose last good backup is `age` before NOW
    (no tree behind it: `select_catchup_jobs` only needs the record)."""
    job = {"id": job_id, "name": f"Job {job_id}", "source": "S", "target": "T",
           "schedule": schedule, "at": "20:00", "last_run": "2026-11-01T20:00:00",
           "last_result": "ok", "last_finished_utc": finished(age)}
    job.update(fields)
    return job


def ids(jobs):
    """The ids of `jobs`, in order."""
    return [job["id"] for job in jobs]


# --- (a) which jobs --------------------------------------------------------------------

@pytest.mark.parametrize("label, job, expected", [
    ("daily, 10 days old", dict_job(age=10 * D), True),
    ("daily, 2 hours old", dict_job(age=2 * H), False),
    ("daily, 26 hours: inside the grace", dict_job(age=26 * H), False),
    ("daily, 30 hours", dict_job(age=30 * H), True),
    ("weekly, 8 days", dict_job(age=8 * D, schedule="weekly"), True),
    ("weekly, 6 days", dict_job(age=6 * D, schedule="weekly"), False),
    ("manual, 100 days old", dict_job(age=100 * D, schedule="manual"), False),
    ("scheduled, never run", dict_job(last_run="", last_result="", last_finished_utc=""), True),
    ("manual, never run", dict_job(schedule="manual", last_run="", last_result="",
                                   last_finished_utc=""), False),
    ("a schedule nobody registers a task for", dict_job(schedule="hourly"), False),
    ("no schedule at all", {k: v for k, v in dict_job().items() if k != "schedule"}, False),
    ("schedule is not text", dict_job(schedule=7), False),
    ("schedule null", dict_job(schedule=None), False),
])
def test_the_selection_table(label, job, expected):
    assert (job in catchup.select_catchup_jobs([job], NOW)) is expected, label


def test_failed_last_night_with_a_fresh_good_backup_is_not_selected_but_with_a_stale_one_is():
    fresh = dict_job("fresh", age=2 * H, last_result="failed: boom", last_cause="no_space")
    stale = dict_job("stale", age=10 * D, last_result="failed: boom", last_cause="no_space")
    assert status.job_status(fresh, NOW).state == "failed"           # the labels are what we think
    assert status.job_status(stale, NOW).state == "failed"
    assert ids(catchup.select_catchup_jobs([fresh, stale], NOW)) == ["stale"]


def test_a_scheduled_job_that_never_succeeded_and_failed_is_left_to_its_calendar_run():
    """No last good backup AND the attempt failed: a real fault the person must act
    on. Retrying it at every sign-in would only repeat it."""
    job = dict_job(last_finished_utc="", last_run="2026-12-01T20:00:00",
                   last_result="failed: Not enough free space", last_cause="no_space")
    assert status.job_status(job, NOW).state == "failed"
    assert catchup.select_catchup_jobs([job], NOW) == []


def test_a_job_that_is_running_now_is_not_selected_but_the_same_job_idle_is(monkeypatch):
    # `since` from the REAL clock, as test_status's twin does: an owner with no
    # recorded start time is judged by the marker's age against the real now, so a
    # fixed date passed on the day it was written and failed 24 h later.
    marker = {"since": datetime.now().isoformat(timespec="seconds"), "pid": os.getpid(),
              "start_time": None, "stamp": None, "token": "t"}
    running = dict_job(running=marker)
    assert status.job_status(running, NOW).state == "running"
    assert catchup.select_catchup_jobs([running], NOW) == []
    assert ids(catchup.select_catchup_jobs([dict_job()], NOW)) == ["j1"]   # positive control


def test_the_selection_is_the_status_cards_rule_not_a_second_one(monkeypatch):
    """Whatever `is_overdue` says, the catch-up follows: change the grace and the
    selection moves with it (a private 24 h rule could not)."""
    job = dict_job(age=26 * H)                       # inside the real grace
    assert catchup.select_catchup_jobs([job], NOW) == []
    monkeypatch.setattr(status, "MIN_GRACE", timedelta(0))
    monkeypatch.setattr(status, "GRACE_FRACTION", 0)
    assert catchup.select_catchup_jobs([job], NOW) == [job]


def test_the_order_is_the_jobs_files_order():
    jobs = [dict_job("c"), dict_job("p", age=H), dict_job("a"), dict_job("w", age=9 * D, schedule="weekly")]
    assert ids(catchup.select_catchup_jobs(jobs, NOW)) == ["c", "a", "w"]


def test_junk_never_raises_and_is_left_out():
    junk = [None, "text", 5, [], {}, {"schedule": "daily"}, {"id": "", "schedule": "daily"},
            {"id": 7, "schedule": "daily"},
            dict_job("badtime", last_finished_utc=12345, last_run=None, last_result=None),
            dict_job("badmarker", running="nope", last_cause=[1]), dict_job("good")]
    assert "good" in ids([j for j in catchup.select_catchup_jobs(junk, NOW)])
    assert catchup.select_catchup_jobs(None, NOW) == []
    assert catchup.select_catchup_jobs("jobs", NOW) == []
    assert catchup.select_catchup_jobs({"a": 1}, NOW) == []


def test_a_waiting_for_drive_job_is_selected_here_but_skipped_when_it_would_run(monkeypatch):
    """Both halves: the status says waiting, the selection still picks it (its last
    good backup is stale), and at run time the missing drive means no run at all."""
    job = dict_job("wd", age=10 * D, last_result="failed: The target drive is not available",
                   last_cause="target_unavailable", target=os.path.join("Q:\\", "gone", "x"))
    assert status.job_status(job, NOW).state == "waiting_for_drive"
    assert ids(catchup.select_catchup_jobs([job], NOW)) == ["wd"]

    monkeypatch.setattr(catchup, "nearest_existing_ancestor", lambda path: None)   # no such drive
    ran, said = [], []
    code = catchup.catch_up([job], NOW, lambda j: ran.append(j) or (0, ""), said.append)
    assert code == 0 and ran == []
    assert said == ["Skipped (drive not connected): Job wd",
                    "Catch-up finished: 0 caught up, 1 skipped, 0 failed."]


# --- the loop, with run_one faked -----------------------------------------------------------

def test_the_loop_runs_each_selected_job_once_in_order_and_says_so():
    jobs = [dict_job("a"), dict_job("m", schedule="manual"), dict_job("b")]
    ran, said = [], []
    code = catchup.catch_up(jobs, NOW, lambda j: ran.append(j["id"]) or (0, "ok"), said.append)
    assert code == 0 and ran == ["a", "b"]
    assert said == ["Caught up: Job a", "Caught up: Job b",
                    "Catch-up finished: 2 caught up, 0 skipped, 0 failed."]


def test_nothing_due_is_a_quiet_zero():
    said = []
    assert catchup.catch_up([dict_job(age=H), dict_job("m", schedule="manual")], NOW,
                            lambda j: pytest.fail("nothing was due"), said.append) == 0
    assert said == ["Nothing to catch up."]


def test_a_failing_job_does_not_stop_the_others_and_makes_the_exit_code_1():
    def run_one(job):
        return (1, "disk full") if job["id"] == "bad" else (0, "ok")
    said = []
    code = catchup.catch_up([dict_job("bad"), dict_job("next")], NOW, run_one, said.append)
    assert code == 1
    assert said[:2] == ["Failed: Job bad: disk full", "Caught up: Job next"]
    assert said[-1] == "Catch-up finished: 1 caught up, 0 skipped, 1 failed."


def test_a_job_that_raises_is_a_failure_and_the_next_one_still_runs():
    def run_one(job):
        if job["id"] == "boom":
            raise RuntimeError("kaput")
        return 0, "ok"
    said = []
    assert catchup.catch_up([dict_job("boom"), dict_job("next")], NOW, run_one, said.append) == 1
    assert said[0] == "Failed: Job boom: RuntimeError: kaput" and said[1] == "Caught up: Job next"


def test_a_busy_job_is_skipped_and_is_not_a_failure():
    said = []
    code = catchup.catch_up([dict_job("busy"), dict_job("next")], NOW,
                            lambda j: (4, "running") if j["id"] == "busy" else (0, "ok"), said.append)
    assert code == 0
    assert said[:2] == ["Skipped (already running): Job busy", "Caught up: Job next"]


def test_a_damaged_jobs_file_stops_the_walk_with_3():
    ran = []

    def run_one(job):
        ran.append(job["id"])
        return 3, "damaged"
    said = []
    assert catchup.catch_up([dict_job("a"), dict_job("b")], NOW, run_one, said.append) == 3
    assert ran == ["a"]


# --- (b) through the real run path, in this process ----------------------------------------------

def tree_job(tmp_path, name, schedule="daily", age=10 * D, **fields):
    """A saved job over a real 2-file source and an empty target, whose last good
    backup (as the job records it) is `age` old by the real clock."""
    base = tmp_path / name
    source, target = base / "src", base / "dst"
    source.mkdir(parents=True)
    target.mkdir()
    (source / "a.txt").write_text(f"alpha {name}", encoding="utf-8")
    (source / "b.txt").write_text(f"beta {name}", encoding="utf-8")
    job = backup_utils.new_job(name, str(source), str(target), schedule=schedule)
    then = datetime.now(UTC) - age
    job.update(last_run=then.astimezone().strftime("%Y-%m-%dT%H:%M:%S"), last_result="ok",
               last_finished_utc=then.strftime(FINISHED_UTC_FORMAT), last_precheck={"problems": 0})
    job.update(fields)
    backup_utils.save_job(job)
    return job


def stored(job):
    """The job as the jobs file holds it now."""
    return backup_utils.get_job(job["id"])


def log_lines(job):
    """The job's run-log lines that are backup runs (not the test restore's)."""
    return [line for line in map(json.loads, runlog_text(job))
            if not line["outcome"].startswith("restore_test")]


def runlog_text(job):
    """The raw lines of the job's run log ([] when there is none)."""
    path = runlog.log_path(job["id"])
    return open(path, encoding="utf-8").read().splitlines() if os.path.exists(path) else []


def spy_run_job(monkeypatch):
    """Record every job `main` hands to `run_job` (patched on the facade `main`
    calls it through), and still run it for real. Returns the list of job ids."""
    seen = []
    real = backup_utils.run_job

    def run_job(job, *args, **kwargs):
        seen.append(job["id"])
        return real(job, *args, **kwargs)
    monkeypatch.setattr(backup_utils, "run_job", run_job)
    return seen


def test_the_overdue_scheduled_jobs_are_run_in_order_and_each_result_is_recorded(
        tmp_path, cli, capsys, monkeypatch):
    first = tree_job(tmp_path, "first", "daily", 10 * D)
    manual = tree_job(tmp_path, "manual", "manual", 100 * D)
    fresh = tree_job(tmp_path, "fresh", "daily", 2 * H)
    second = tree_job(tmp_path, "second", "weekly", 8 * D)
    before = {job["id"]: stored(job) for job in (manual, fresh)}
    seen = spy_run_job(monkeypatch)

    assert cli.catch_up_cli() == 0

    out = capsys.readouterr().out
    assert seen == [first["id"], second["id"]]                         # in the file's order, only these
    assert out.index("Caught up: first") < out.index("Caught up: second")
    assert "Catch-up finished: 2 caught up, 0 skipped, 0 failed." in out
    for job in (first, second):
        now_job = stored(job)
        assert now_job["last_result"] == "ok"                          # recorded through record_run
        assert now_job["last_finished_utc"] > job["last_finished_utc"]
        (line,) = log_lines(job)
        assert line["trigger"] == "catchup" and line["outcome"] == "ok" and line["files"] == 2
    for job in (manual, fresh):
        assert stored(job) == before[job["id"]]                        # untouched
        assert runlog_text(job) == []
    assert not locks.is_held(catchup.lock_path())                      # the catch-up lock is released


def test_a_failing_job_is_recorded_as_failed_and_the_next_still_runs(tmp_path, cli, capsys, monkeypatch):
    bad = tree_job(tmp_path, "bad", age=10 * D)
    good = tree_job(tmp_path, "good", age=10 * D)
    real = backup_utils.run_job

    def run_job(job, *args, **kwargs):
        if job["id"] == bad["id"]:
            runlog.append_run(job, {"ok": False, "message": "boom"}, kwargs["trigger"], datetime.now())
            return {"ok": False, "message": "boom"}
        return real(job, *args, **kwargs)
    monkeypatch.setattr(backup_utils, "run_job", run_job)

    assert cli.catch_up_cli() == 1
    out = capsys.readouterr().out
    assert "Failed: bad: boom" in out and "Caught up: good" in out
    assert stored(bad)["last_result"] == "failed: boom"                # recorded, not dropped
    assert stored(good)["last_result"] == "ok"
    assert log_lines(bad)[0]["trigger"] == "catchup"


def test_a_job_whose_run_lock_is_held_is_skipped_untouched_and_is_not_a_failure(
        tmp_path, cli, capsys):
    held = tree_job(tmp_path, "held", age=10 * D)
    other = tree_job(tmp_path, "other", age=10 * D)
    before = stored(held)
    with locks.acquire(backup_utils._job_lock_path(held), "someone else"):
        assert cli.catch_up_cli() == 0                                 # skipping is not failing
    out, err = capsys.readouterr()
    assert "Skipped (already running): held" in out and "Caught up: other" in out
    assert "already running" in err                                    # the shared body's own [SKIPPED] line
    assert stored(held) == before                                      # last result NOT overwritten
    assert stored(other)["last_finished_utc"] > other["last_finished_utc"]


def test_a_missing_drive_is_skipped_without_running_and_without_touching_the_job(
        tmp_path, cli, capsys, monkeypatch):
    gone = tree_job(tmp_path, "gone", age=10 * D,
                    last_result="failed: The target drive is not available",
                    last_cause="target_unavailable")
    bytes_before = Path(jobs_store.JOBS_FILE).read_bytes()
    seen = spy_run_job(monkeypatch)
    real = catchup.nearest_existing_ancestor
    monkeypatch.setattr(catchup, "nearest_existing_ancestor",
                        lambda path: None if path == gone["target"] else real(path))

    assert cli.catch_up_cli() == 0
    out = capsys.readouterr().out
    assert "Skipped (drive not connected): gone" in out
    assert seen == []                                                  # run_job was never called ...
    assert Path(jobs_store.JOBS_FILE).read_bytes() == bytes_before     # ... and nothing was written
    assert runlog_text(gone) == []

    # Positive control: with the drive back, the same job IS run.
    monkeypatch.undo()
    monkeypatch.setattr(jobs_store, "JOBS_FILE", str(tmp_path / "backup_jobs.json"))
    seen = spy_run_job(monkeypatch)
    assert cli.catch_up_cli() == 0 and seen == [gone["id"]]


def test_nothing_due_prints_so_and_exits_0(tmp_path, cli, capsys):
    tree_job(tmp_path, "fresh", age=2 * H)
    tree_job(tmp_path, "manual", "manual", 100 * D)
    assert cli.catch_up_cli() == 0
    assert "Nothing to catch up." in capsys.readouterr().out


def test_no_jobs_file_at_all_is_nothing_to_do(cli, capsys):
    assert not os.path.exists(jobs_store.JOBS_FILE)
    assert cli.catch_up_cli() == 0
    assert "Nothing to catch up." in capsys.readouterr().out


def test_a_damaged_jobs_file_exits_3_changes_nothing_and_logs_it_with_trigger_catchup(
        tmp_path, cli, capsys):
    Path(jobs_store.JOBS_FILE).write_text('[{"id": "abc"', encoding="utf-8")
    before = Path(jobs_store.JOBS_FILE).read_bytes()
    assert cli.catch_up_cli() == 3
    assert "damaged" in capsys.readouterr().err
    assert Path(jobs_store.JOBS_FILE).read_bytes() == before
    (line,) = [json.loads(t) for t in open(runlog.log_path(None), encoding="utf-8").read().splitlines()]
    assert (line["trigger"], line["outcome"], line["cause"]) == ("catchup", "failed", "jobs_file_damaged")
    assert not locks.is_held(catchup.lock_path())


def test_a_second_catch_up_exits_4_runs_nothing_and_leaves_the_first_lock_alone(
        tmp_path, cli, capsys, monkeypatch):
    job = tree_job(tmp_path, "j", age=10 * D)
    seen = spy_run_job(monkeypatch)
    with locks.acquire(catchup.lock_path(), "catch-up"):
        assert cli.catch_up_cli() == 4
        assert locks.is_held(catchup.lock_path())                      # not released by the loser
    assert "A catch-up is already running." in capsys.readouterr().err
    assert seen == [] and stored(job)["last_finished_utc"] == job["last_finished_utc"]
    assert cli.catch_up_cli() == 0 and seen == [job["id"]]             # free again: it runs


def test_the_catch_up_lock_is_released_even_when_the_walk_blows_up(tmp_path, cli, monkeypatch):
    tree_job(tmp_path, "j", age=10 * D)

    def explode(*args, **kwargs):
        raise MemoryError("not caught by the loop")
    monkeypatch.setattr(catchup, "catch_up", explode)
    with pytest.raises(MemoryError):
        cli.catch_up_cli()
    assert not locks.is_held(catchup.lock_path())


def test_the_shared_body_keeps_scheduled_runs_scheduled(tmp_path, cli, capsys):
    """`--run-backup-job` goes through the same body with its own trigger."""
    job = tree_job(tmp_path, "sched", age=10 * D)
    assert cli.run_backup_job_cli(job["id"]) == 0
    (line,) = log_lines(job)
    assert line["trigger"] == "scheduled"


def test_catch_up_is_listed_in_the_usage_with_its_exit_codes(cli):
    usage = cli.HEADLESS_USAGE
    assert "--catch-up" in usage and "4 a catch-up is already running" in usage
    assert "2 is not used" in usage


# --- (b) one real process ------------------------------------------------------------------------

def run_main(appdata, *args):
    """Run `main.py` as the scheduled task does, in a fresh app-data folder."""
    env = dict(os.environ, APPDATA=str(appdata), HOME=str(appdata),
               USERPROFILE=str(appdata), QT_QPA_PLATFORM="offscreen")
    return subprocess.run([sys.executable, str(REPO / "main.py"), *args],
                          cwd=str(REPO), env=env, capture_output=True, text=True, timeout=180)


def test_a_real_catch_up_process_backs_up_an_overdue_job_once_and_then_has_nothing_to_do(tmp_path):
    appdata = tmp_path / "appdata"
    data = app_data_dir(appdata)
    data.mkdir(parents=True)
    source, target = tmp_path / "src", tmp_path / "dst"
    source.mkdir()
    target.mkdir()
    for i in range(3):
        (source / f"f{i}.txt").write_text(f"file {i}", encoding="utf-8")
    job = backup_utils.new_job("Real", str(source), str(target), schedule="daily")
    old = datetime.now(UTC) - 10 * D
    job.update(last_run=old.astimezone().strftime("%Y-%m-%dT%H:%M:%S"), last_result="ok",
               last_finished_utc=old.strftime(FINISHED_UTC_FORMAT))
    jobs_file = data / "backup_jobs.json"
    jobs_file.write_text(json.dumps([job]), encoding="utf-8")
    assert str(appdata) not in {os.environ.get("APPDATA"), os.environ.get("HOME")}   # not the real ones

    first = run_main(appdata, "--catch-up")
    assert first.returncode == 0, (first.stdout, first.stderr)
    assert "Caught up: Real" in first.stdout
    stamp = versions.latest_version(job)
    assert stamp and versions.is_verified(job, stamp), "no verified version was made"
    after = json.loads(jobs_file.read_text(encoding="utf-8"))[0]
    assert after["last_result"] == "ok" and after["last_finished_utc"] > job["last_finished_utc"]
    lines = [json.loads(t) for t in (data / "logs" / f"{job['id']}.jsonl").read_text(
        encoding="utf-8").splitlines()]
    runs = [line for line in lines if not line["outcome"].startswith("restore_test")]
    assert [(r["trigger"], r["outcome"], r["files"]) for r in runs] == [("catchup", "ok", 3)]

    second = run_main(appdata, "--catch-up")
    assert second.returncode == 0, (second.stdout, second.stderr)
    assert "Nothing to catch up." in second.stdout
    again = [json.loads(t) for t in (data / "logs" / f"{job['id']}.jsonl").read_text(
        encoding="utf-8").splitlines()]
    assert again == lines                                              # no second run, no new line


def test_a_catch_up_with_stray_arguments_prints_the_usage_and_exits_2(tmp_path):
    appdata = tmp_path / "appdata"
    app_data_dir(appdata).mkdir(parents=True)
    for args in (["--catch-up", "extra"], ["--catch-up", "--run-backup-job", "x"]):
        done = run_main(appdata, *args)
        assert done.returncode == 2, (args, done.stdout, done.stderr)
        assert "--catch-up" in done.stdout and "usage:" in done.stdout
    assert not (app_data_dir(appdata) / "backup_jobs.json").exists()   # nothing ran
