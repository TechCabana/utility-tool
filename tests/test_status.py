# tests/test_status.py
# Card yKqZkEXM: one status per backup job (`utils/status.py`). Everything here is
# platform-neutral and runs from FIXED job dicts and a FIXED `now`; the version
# listing is passed in (`versions=`), so no disk is read except in the few
# end-to-end tests at the bottom, which use a real backup in a temp folder.
#
# The machine's own time zone is replaced with a fixed one for the whole module
# (`status._LOCAL_TZ`), because a machine-local conversion cannot be pinned.
import os
import tempfile
from datetime import datetime, timedelta, timezone, tzinfo

import pytest

from utils import backup_utils, jobs_store, locks, preflight, runner, status
from utils.jobs_store import FINISHED_UTC_FORMAT

UTC = timezone.utc
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
H, D, M, S = timedelta(hours=1), timedelta(days=1), timedelta(minutes=1), timedelta(seconds=1)


@pytest.fixture(autouse=True)
def fixed_zone(monkeypatch):
    """UTC as the machine's zone, so a local `last_run` means one moment."""
    monkeypatch.setattr(status, "_LOCAL_TZ", UTC)


def when(age):
    """The aware UTC moment `age` before NOW."""
    return NOW - age


def finished(age):
    """`age` before NOW as the `finished_utc` text a trailer and a job carry."""
    return when(age).strftime(FINISHED_UTC_FORMAT)


def local(age):
    """`age` before NOW as the local ISO text `last_run` holds (zone fixed to UTC)."""
    return when(age).strftime("%Y-%m-%dT%H:%M:%S")


def version(age, verified=True, verify=None):
    """A `(stamp, trailer summary)` entry for a backup that finished `age` ago."""
    mode = verify or ("full" if verified else "off")
    return (when(age).strftime("%Y%m%d-%H%M%S"),
            {"type": "end", "verify": mode, "verified": mode != "off",
             "finished_utc": finished(age)})


def make_job(age=2 * H, **fields):
    """A scheduled, verified, last-run-ok job whose last good backup is `age` old."""
    job = {"id": "ab12cd34", "name": "Docs", "source": "S", "target": "T",
           "schedule": "daily", "at": "20:00", "verify": "full",
           "last_run": local(age), "last_result": "ok",
           "last_finished_utc": finished(age)}
    job.update(fields)
    return job


def state(job, age=None, versions=None, now=NOW):
    """`job_status(job, now)` with the version list given (an entry for `age`)."""
    if versions is None:
        versions = [version(age)] if age is not None else []
    return status.job_status(job, now, versions=versions)


# --- protected / overdue / the card's example ---------------------------------------------

def test_a_daily_job_last_good_ten_days_ago_reads_overdue_and_says_by_how_long():
    """The card's example: it used to show a green OK."""
    job = make_job(10 * D)
    result = state(job, 10 * D)
    assert (result.state, result.label, result.severity) == ("overdue", "Overdue", "warn")
    assert result.needs_attention is True
    assert result.overdue_by == 9 * D and result.age == 10 * D
    assert result.last_good == when(10 * D)
    assert "Overdue by 9 days" in result.reason and "10 days ago" in result.reason
    assert "25 Nov" in result.reason                      # the date of the last good backup


def test_a_daily_job_last_good_two_hours_ago_is_protected_and_says_checked():
    result = state(make_job(2 * H), 2 * H)
    assert (result.state, result.label, result.severity) == ("protected", "Protected", "ok")
    assert result.reason == "Last backup 2 hours ago, checked."
    assert result.needs_attention is False and result.overdue_by is None and result.manual is False


def test_a_daily_job_23_hours_old_is_protected():
    assert state(make_job(23 * H), 23 * H).state == "protected"


INTERVAL_DAILY = D
GRACE_DAILY = timedelta(hours=2, minutes=24)             # 10% of a day beats the 2 h floor


@pytest.mark.parametrize("age, expected", [
    (INTERVAL_DAILY + GRACE_DAILY - S, "protected"),      # 1 s before the threshold
    (INTERVAL_DAILY + GRACE_DAILY, "protected"),          # exactly at it: not late
    (INTERVAL_DAILY + GRACE_DAILY + S, "overdue"),        # 1 s after
    (26 * H, "protected"),                                # inside the grace
    (27 * H, "overdue"),
])
def test_the_daily_threshold_is_the_interval_plus_grace_and_its_boundaries(age, expected):
    job = make_job(age)
    assert state(job, age).state == expected
    assert status.is_overdue(job, NOW, when(age))[0] is (expected == "overdue")


def test_the_grace_rule_is_the_larger_of_two_hours_and_a_tenth_of_the_interval():
    assert status.overdue_grace(D) == GRACE_DAILY
    assert status.overdue_grace(7 * D) == timedelta(hours=16, minutes=48)
    assert status.overdue_grace(timedelta(hours=6)) == 2 * H        # the floor wins for a short interval


def test_a_daily_job_that_ran_at_20_00_is_not_overdue_at_20_01_next_day():
    """The reason grace exists."""
    job = make_job(24 * H + M)
    assert state(job, 24 * H + M).state == "protected"


@pytest.mark.parametrize("age, expected, by", [
    (6 * D, "protected", None),
    (7 * D + 16 * H, "protected", None),                  # inside 7 d + 16 h 48 min
    (7 * D + 17 * H, "overdue", 17 * H),
    (8 * D, "overdue", 1 * D),
    (15 * D, "overdue", 8 * D),
])
def test_a_weekly_job_6_8_and_15_days_old(age, expected, by):
    job = make_job(age, schedule="weekly")
    result = state(job, age)
    assert result.state == expected and result.overdue_by == by


def test_the_interval_helper_reads_the_schedule_the_way_the_scheduler_does():
    assert status.schedule_interval({"schedule": "daily"}) == D
    assert status.schedule_interval({"schedule": "weekly"}) == 7 * D
    for schedule in ("manual", "monthly", "", None, 7, ["daily"]):
        assert status.schedule_interval({"schedule": schedule}) is None
    assert status.schedule_interval({}) is None and status.schedule_interval(None) is None


def test_is_overdue_returns_how_far_past_due_and_never_for_manual_or_no_backup():
    job = make_job()
    assert status.is_overdue(job, NOW, when(10 * D)) == (True, 9 * D)
    assert status.is_overdue(job, NOW, when(2 * H)) == (False, timedelta(0))
    assert status.is_overdue(job, NOW, None) == (False, timedelta(0))
    assert status.is_overdue(make_job(schedule="manual"), NOW, when(400 * D)) == (False, timedelta(0))
    assert status.is_overdue(job, NOW, NOW + 3 * D) == (False, timedelta(0))   # clock skew: the future


# --- manual jobs -------------------------------------------------------------------------------

def test_a_manual_job_is_never_overdue_and_says_how_old_its_backup_is():
    job = make_job(30 * D, schedule="manual")
    result = state(job, 30 * D)
    assert result.state == "protected" and result.manual is True
    assert result.severity == "info"                      # nobody scheduled it: not green
    assert result.overdue_by is None and result.needs_attention is False
    assert result.reason == "Last backup about 4 weeks ago (manual backups are run by you)."


@pytest.mark.parametrize("schedule", ["manual", "monthly", "", None, 3, {}, ["daily"]])
def test_a_missing_or_unknown_schedule_is_manual(schedule):
    result = state(make_job(400 * D, schedule=schedule), 400 * D)
    assert result.manual is True and result.state == "protected"


def test_a_manual_job_that_is_not_verified_is_still_not_verified():
    job = make_job(3 * D, schedule="manual")
    assert state(job, versions=[version(3 * D, verified=False)]).state == "not_verified"


# --- not verified --------------------------------------------------------------------------

def test_a_newest_version_made_with_verification_off_is_not_verified():
    job = make_job(1 * H, verify="off")
    result = state(job, versions=[version(1 * H, verified=False)])
    assert (result.state, result.severity, result.needs_attention) == ("not_verified", "warn", True)
    assert "turned off" in result.reason and "1 hour ago" in result.reason


def test_a_legacy_version_without_a_manifest_is_not_verified():
    result = state(make_job(1 * H), versions=[("20261205-110000", None)])
    assert result.state == "not_verified" and "no completed check" in result.reason


def test_an_older_verified_version_does_not_rescue_an_unverified_newest_one():
    result = state(make_job(1 * H), versions=[version(3 * D), version(1 * H, verified=False)])
    assert result.state == "not_verified"


def test_a_quick_verified_version_counts_as_verified():
    job = make_job(1 * H, verify="quick")
    assert state(job, versions=[version(1 * H, verify="quick")]).state == "protected"


def test_not_verified_beats_overdue_but_the_reason_still_says_overdue():
    job = make_job(10 * D, verify="off")
    result = state(job, versions=[version(10 * D, verified=False)])
    assert result.state == "not_verified" and "also overdue by 9 days" in result.reason
    assert result.overdue_by == 9 * D


def test_with_no_listing_a_recent_ok_run_is_judged_from_the_job_record():
    """An unplugged drive lists empty: that is no evidence the backup is gone."""
    job = make_job(2 * H)
    assert state(job, versions=[]).state == "protected"
    assert state(make_job(2 * H, verify="off"), versions=[]).state == "not_verified"


# --- failed / waiting for drive --------------------------------------------------------------

def test_a_failure_because_the_drive_is_not_connected_reads_waiting_for_drive_in_amber():
    job = make_job(3 * D, last_result="failed: The target drive is not available, so nothing "
                                      "was backed up: E:\\Backups", last_cause="target_unavailable")
    result = state(job, 3 * D)
    assert (result.state, result.label, result.severity) == ("waiting_for_drive", "Waiting for drive", "warn")
    assert result.needs_attention is False and result.cause == "target_unavailable"
    assert result.reason.startswith("Waiting for the backup drive to be connected.")
    assert "3 days ago" in result.reason                  # the last good backup is still named
    assert result.overdue_by == 2 * D                     # the fact is there for a notification to use


def test_a_full_disk_is_a_real_failure_with_the_plain_reason():
    job = make_job(3 * H, last_result="failed: Backup failed: The backup drive is full (failed on a.txt). "
                                      "Nothing was saved or pruned and earlier backups are untouched; "
                                      "the incomplete copy was removed.", last_cause="no_space")
    result = state(job, 3 * H)
    assert (result.state, result.label, result.severity) == ("failed", "Failed", "error")
    assert result.needs_attention is True and result.cause == "no_space"
    assert result.reason.startswith("The last backup failed: The backup drive is full (failed on a.txt).")
    assert "Nothing was saved" not in result.reason       # one sentence, not the bookkeeping
    assert "The last good backup was 3 hours ago." in result.reason


@pytest.mark.parametrize("cause", ["no_space", "path_too_long", "file_too_large", "no_permission",
                                   "target_write_failed", "source_unavailable", "source_incomplete",
                                   None])
def test_only_the_drive_cause_is_waiting_for_drive(cause):
    job = make_job(1 * H, last_result="failed: something went wrong", last_cause=cause)
    assert state(job, 1 * H).state == "failed"


def test_a_failed_run_with_an_older_good_backup_still_knows_it():
    result = state(make_job(5 * D, last_result="failed: boom"), 5 * D)
    assert result.state == "failed" and result.last_good == when(5 * D)
    assert result.overdue_by == 4 * D


def test_a_first_run_that_failed_has_no_good_backup():
    job = make_job(last_result="failed: Source folder not found: S", last_finished_utc="")
    result = state(job, versions=[])
    assert result.state == "failed" and result.last_good is None and result.age is None
    assert "No backup has finished yet." in result.reason


def test_a_long_failure_message_is_cut_to_one_sentence_of_bounded_length():
    result = state(make_job(last_result="failed: " + "x" * 500 + ". more", last_cause="x_y"), versions=[])
    assert len(result.reason) < 400 and "more" not in result.reason and "..." in result.reason


def test_a_bare_failed_still_says_something_from_the_cause():
    result = state(make_job(last_result="failed: ", last_cause="no_space"), versions=[])
    assert "The backup drive is full" in result.reason
    assert "did not finish" in state(make_job(last_result="failed:", last_cause=None), versions=[]).reason


# Old jobs (before `last_cause` existed): only the engine's own two drive-not-connected
# sentences count, and nothing else is ever relabelled by a guess.
def test_an_old_job_whose_message_is_the_engines_drive_missing_text_is_waiting_for_drive():
    preflight_text = "failed: " + preflight.TARGET_MISSING_PREFIX + ", so nothing was backed up: E:\\B"
    midcopy_text = ("failed: Backup failed: The backup drive was disconnected or became unavailable "
                    "(failed on a.txt). Nothing was saved or pruned.")
    for text in (preflight_text, midcopy_text):
        assert state(make_job(last_result=text), versions=[]).state == "waiting_for_drive"


@pytest.mark.parametrize("text", [
    "failed: Source folder not found: E:\\Docs",
    "failed: Backup failed: The source folder became unavailable during the backup (it was disconnected, "
    "moved or can no longer be read), so only 1 of 9 file(s) were copied",
    "failed: Not enough free space on the target drive: the backup needs about 1 GB but only 1 MB is free.",
    "failed: The backup drive is not the same drive as before. Connect the original drive or edit the job.",
    "failed: Backup failed: The backup drive is full (failed on a.txt).",
    "failed: Target folder is not writable: access is denied",
])
def test_an_old_job_with_any_other_message_stays_failed(text):
    assert state(make_job(last_result=text), versions=[]).state == "failed"


def test_a_stored_cause_wins_over_the_message_text():
    job = make_job(last_result="failed: Backup failed: The backup drive was disconnected or became "
                               "unavailable (failed on a).", last_cause="no_space")
    assert state(job, versions=[]).state == "failed"


# --- interrupted / running -------------------------------------------------------------------

def test_a_settled_interrupted_run_is_failed_with_the_interrupted_cause():
    job = make_job(1 * D, last_run="2026-12-05T01:00:00",
                   last_result="interrupted: started 2026-12-05T01:00:00 and never finished")
    result = state(job, 1 * D)
    assert (result.state, result.cause, result.severity) == ("failed", "interrupted", "error")
    assert "interrupted" in result.reason and "never finished" in result.reason
    assert "The last good backup was 1 day ago." in result.reason


def test_an_unsettled_marker_whose_owner_is_gone_is_interrupted(monkeypatch):
    monkeypatch.setattr(locks, "pid_alive", lambda pid: False)
    marker = {"since": "2026-12-05T11:00:00", "pid": 4242, "start_time": None, "stamp": None, "token": "t"}
    result = state(make_job(2 * H, running=marker), 2 * H)
    assert result.state == "failed" and result.cause == "interrupted"


def test_a_running_marker_with_a_live_owner_is_running():
    marker = {"since": datetime.now().isoformat(timespec="seconds"), "pid": os.getpid(),
              "start_time": None, "stamp": None, "token": "t"}
    result = state(make_job(10 * D, running=marker), 10 * D)
    assert (result.state, result.label, result.severity) == ("running", "Running", "info")
    assert result.needs_attention is False
    assert result.last_good == when(10 * D)               # the facts are still there


def test_a_junk_running_marker_is_ignored():
    for junk in ("yes", 7, {"pid": "x"}, {"since": "nope", "pid": 4}, {"since": "2026-12-05T01:00:00", "pid": 0}):
        assert state(make_job(2 * H, running=junk), 2 * H).state == "protected"


# --- cancelled is neither a failure nor a success ----------------------------------------------

def test_a_cancelled_attempt_after_a_good_backup_is_protected_plus_a_sentence():
    result = state(make_job(2 * H, last_result="cancelled", last_run=local(10 * M)), 2 * H)
    assert result.state == "protected" and result.severity == "ok" and result.needs_attention is False
    assert result.reason.endswith("The last attempt was cancelled.")
    assert result.last_good == when(2 * H)                # the cancelled run did not refresh it


def test_a_cancelled_attempt_when_overdue_is_overdue_plus_a_sentence():
    result = state(make_job(10 * D, last_result="cancelled", last_run=local(1 * H)), 10 * D)
    assert result.state == "overdue" and result.reason.endswith("The last attempt was cancelled.")


def test_a_cancelled_attempt_on_an_unverified_backup_is_still_not_verified():
    job = make_job(1 * H, last_result="cancelled", last_run=local(10 * M))
    result = state(job, versions=[version(1 * H, verified=False)])
    assert result.state == "not_verified" and "cancelled" in result.reason


def test_the_legacy_failed_backup_cancelled_text_is_read_as_cancelled():
    for text in ("failed: Backup cancelled", "failed: Backup cancelled. Cleaned up 1 abandoned leftover(s)."):
        result = state(make_job(2 * H, last_result=text), 2 * H)
        assert result.state == "protected" and "cancelled" in result.reason


def test_a_cancelled_first_run_is_never_run_not_failed():
    job = make_job(last_result="cancelled", last_finished_utc="", last_run=local(10 * M))
    result = state(job, versions=[])
    assert result.state == "never_run" and result.reason.endswith("The last attempt was cancelled.")


# --- never run -------------------------------------------------------------------------------

def test_a_job_that_has_never_run():
    job = jobs_store.new_job("n", "S", "T")
    result = state(job, versions=[])
    assert (result.state, result.label, result.severity) == ("never_run", "Never run", "info")
    assert result.reason == "Never run yet." and result.needs_attention is False
    assert result.last_good is None and result.age is None and result.overdue_by is None


def test_a_job_with_a_run_but_no_known_result_and_no_versions_has_no_finished_backup():
    result = state(make_job(last_result="", last_finished_utc=""), versions=[])
    assert result.state == "never_run" and result.reason == "No backup has finished yet."


# --- legacy and junk -------------------------------------------------------------------------

def test_a_legacy_job_with_only_last_run_and_an_ok_result_reads_from_last_run():
    job = {"id": "ab12cd34", "name": "Old", "schedule": "daily", "last_run": local(3 * H),
           "last_result": "ok"}
    result = state(job, versions=[version(3 * H)])
    assert result.state == "protected" and result.last_good == when(3 * H)
    # With no listing it cannot be called checked: a legacy job predates manifests.
    assert state(job, versions=[]).state == "not_verified"


def test_a_legacy_version_is_dated_from_its_name_when_its_trailer_has_no_time():
    job = {"id": "x", "schedule": "daily", "last_result": "ok"}
    result = state(job, versions=[("20261205-100000", {"type": "end", "verify": "full", "verified": True})])
    assert result.last_good == datetime(2026, 12, 5, 10, 0, tzinfo=UTC) and result.state == "protected"


def test_a_last_good_in_the_future_reads_protected_with_age_zero():
    job = make_job(2 * H, last_finished_utc=finished(-3 * D))
    result = state(job, versions=[version(2 * H)])
    assert result.state == "protected" and result.age == timedelta(0)
    assert result.reason == "Last backup less than a minute ago, checked."


def test_a_finish_time_before_last_run_is_the_normal_case():
    job = make_job(2 * H, last_run=local(1 * H))          # recorded an hour after it finished
    assert state(job, 2 * H).age == 2 * H


def test_the_job_finish_time_outranks_the_version_and_last_run():
    job = make_job(2 * H, last_run=local(30 * M))
    result = state(job, versions=[version(5 * H)])
    assert result.last_good == when(2 * H)
    # ...and the version's own trailer outranks last_run when the job has none.
    bare = make_job(2 * H, last_run=local(30 * M), last_finished_utc=None)
    assert state(bare, versions=[version(5 * H)]).last_good == when(5 * H)
    # ...and last_run only counts when the last result was ok.
    failed = make_job(2 * H, last_run=local(30 * M), last_finished_utc=None, last_result="failed: x")
    assert state(failed, versions=[]).last_good is None


JUNK = [None, "", "nonsense", 42, -1, 3.5, True, [], {}, ["a"], {"a": 1}, "2026-13-45T99:99:99Z",
        "2026-12-05T12:00:00", "2026-12-05T12:00:00+01:00", "9999-12-31T23:59:59Z", "0001-01-01T00:00:00Z"]
FIELDS = ["id", "name", "source", "target", "schedule", "at", "verify", "last_run", "last_result",
          "last_finished_utc", "last_cause", "running", "last_skipped", "last_pruning_held",
          "retention", "last_files"]


@pytest.mark.parametrize("field", FIELDS)
def test_junk_in_any_field_never_raises_and_gives_a_sane_state(field):
    for value in JUNK:
        for versions in ([], [version(2 * H)]):
            result = status.job_status(make_job(2 * H, **{field: value}), NOW, versions=versions)
            assert result.state in status._STATE_INFO
            assert result.label == status._STATE_INFO[result.state][0]
            assert result.reason and isinstance(result.reason, str)
            assert result.age is None or result.age >= timedelta(0)


@pytest.mark.parametrize("junk", [None, "job", 7, [], ["a", "b"]])
def test_a_job_that_is_not_a_dict_reads_as_never_run(junk):
    assert status.job_status(junk, NOW, versions=[]).state == "never_run"


@pytest.mark.parametrize("junk", ["x", 5, [1], [("a",)], [(1, 2)], [("20261205-100000", "bad")],
                                  [("a", {}, "x")], object()])
def test_junk_version_data_never_raises(junk):
    assert status.job_status(make_job(2 * H), NOW, versions=junk).state in status._STATE_INFO


def test_a_naive_now_is_taken_as_utc():
    naive = NOW.replace(tzinfo=None)
    assert status.job_status(make_job(2 * H), naive, versions=[version(2 * H)]).age == 2 * H


def test_the_status_never_reads_the_clock(monkeypatch):
    """`now` is an argument: the module must not call `datetime.now()`."""
    class NoClock(datetime):
        @classmethod
        def now(cls, tz=None):
            raise AssertionError("job_status read the clock")

        @classmethod
        def utcnow(cls):
            raise AssertionError("job_status read the clock")

    monkeypatch.setattr(status, "datetime", NoClock)
    for job in (make_job(2 * H), make_job(10 * D), make_job(last_result="failed: x"),
                make_job(last_result="cancelled"), jobs_store.new_job("n", "S", "T"),
                make_job(last_result="interrupted: started 2026-12-05T01:00:00 and never finished")):
        assert status.job_status(job, NOW, versions=[version(2 * H)]).state in status._STATE_INFO


# --- DST -------------------------------------------------------------------------------------

class London(tzinfo):
    """Europe/London for 2026 only, written out so no tz database is needed:
    clocks go forward at 01:00 UTC on 29 March and back at 01:00 UTC on 25 October."""
    ZERO = timedelta(0)

    def utcoffset(self, moment):
        wall = moment.replace(tzinfo=None)
        summer = datetime(2026, 3, 29, 2, 0) <= wall < datetime(2026, 10, 25, 2, 0)
        if datetime(2026, 10, 25, 1, 0) <= wall < datetime(2026, 10, 25, 2, 0):
            summer = moment.fold == 0                     # the repeated hour: first reading is BST
        return timedelta(hours=1) if summer else self.ZERO

    def dst(self, moment):
        return self.utcoffset(moment)

    def tzname(self, moment):
        return "BST" if self.utcoffset(moment) else "GMT"


def test_a_local_last_run_is_converted_with_the_zone_in_force_on_that_day(monkeypatch):
    monkeypatch.setattr(status, "_LOCAL_TZ", London())
    assert status._parse_local("2026-07-01T12:00:00") == datetime(2026, 7, 1, 11, 0, tzinfo=UTC)   # BST
    assert status._parse_local("2026-12-01T12:00:00") == datetime(2026, 12, 1, 12, 0, tzinfo=UTC)  # GMT
    assert status._parse_local("2026-10-25T01:30:00") == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)  # repeated hour, first
    assert status._parse_local("2026-03-29T01:30:00") is not None                                    # skipped hour: no raise


def test_a_job_across_the_autumn_clock_change_uses_real_elapsed_time_not_wall_time(monkeypatch):
    """Last run 20:00 BST on 24 Oct = 19:00 UTC. At 21:30 UTC on 25 Oct, 26 h 30 min have passed
    (overdue). Subtracting wall clocks would say 25 h 30 min (protected)."""
    monkeypatch.setattr(status, "_LOCAL_TZ", London())
    job = {"id": "x", "schedule": "daily", "last_run": "2026-10-24T20:00:00", "last_result": "ok"}
    now = datetime(2026, 10, 25, 21, 30, tzinfo=UTC)
    result = status.job_status(job, now, versions=[])
    assert result.age == timedelta(hours=26, minutes=30)
    assert status.is_overdue(job, now, result.last_good)[0] is True


# --- human_duration ----------------------------------------------------------------------------

@pytest.mark.parametrize("span, text", [
    (timedelta(0), "less than a minute"), (timedelta(seconds=-5), "less than a minute"),
    (timedelta(seconds=59), "less than a minute"), (M, "1 minute"), (5 * M, "5 minutes"),
    (59 * M + 59 * S, "59 minutes"), (H, "1 hour"), (2 * H, "2 hours"), (3 * H + 59 * M, "3 hours"),
    (23 * H + 59 * M, "23 hours"), (D, "1 day"), (2 * D, "2 days"), (10 * D, "10 days"),
    (13 * D + 23 * H, "13 days"), (14 * D, "about 2 weeks"), (20 * D, "about 3 weeks"),
    (59 * D, "about 8 weeks"), (60 * D, "about 2 months"), (200 * D, "about 7 months"),
    (729 * D, "about 24 months"), (730 * D, "about 2 years"), (1500 * D, "about 4 years"),
])
def test_human_duration_table_and_boundaries(span, text):
    assert status.human_duration(span) == text


# --- severity and needs_attention for every state ---------------------------------------------

def test_severity_and_needs_attention_for_each_state():
    marker = {"since": datetime.now().isoformat(timespec="seconds"), "pid": os.getpid(),
              "start_time": None, "stamp": None, "token": "t"}
    cases = {
        "protected": (state(make_job(2 * H), 2 * H), "ok", False),
        "overdue": (state(make_job(10 * D), 10 * D), "warn", True),
        "failed": (state(make_job(last_result="failed: x"), 2 * H), "error", True),
        "not_verified": (state(make_job(), versions=[version(2 * H, verified=False)]), "warn", True),
        "never_run": (state(jobs_store.new_job("n", "S", "T"), versions=[]), "info", False),
        "waiting_for_drive": (state(make_job(last_result="failed: x", last_cause="target_unavailable"),
                                    2 * H), "warn", False),
        "running": (state(make_job(running=marker), 2 * H), "info", False),
    }
    assert set(cases) == set(status._STATE_INFO)
    for name, (result, severity, attention) in cases.items():
        assert (result.state, result.severity, result.needs_attention) == (name, severity, attention), name


def test_a_status_is_immutable():
    result = state(make_job(2 * H), 2 * H)
    with pytest.raises(Exception):
        result.state = "failed"


# --- `last_cause` is stored by record_run and cleared by any other run --------------------

@pytest.fixture
def stored_job(tmp_path, monkeypatch):
    """A saved job in an isolated jobs file."""
    monkeypatch.setattr(jobs_store, "JOBS_FILE", str(tmp_path / "backup_jobs.json"))
    job = backup_utils.new_job("Docs", str(tmp_path / "src"), str(tmp_path / "dst"))
    backup_utils.save_job(job)
    return job


def test_a_failed_run_stores_its_cause_and_a_later_ok_or_cancelled_run_clears_it(stored_job):
    failed = {"ok": False, "cause": "target_unavailable", "message": "gone"}
    assert backup_utils.record_run(stored_job["id"], failed)["last_cause"] == "target_unavailable"
    assert backup_utils.get_job(stored_job["id"])["last_cause"] == "target_unavailable"
    assert jobs_store.job_cause(backup_utils.get_job(stored_job["id"])) == "target_unavailable"

    # A cancelled result that (wrongly) carries a cause must still store none: the person
    # stopped it, so "the drive was not connected" would be a false reason.
    cancelled = {"ok": False, "cancelled": True, "cause": "target_unavailable", "message": "Backup cancelled"}
    assert backup_utils.record_run(stored_job["id"], cancelled)["last_cause"] == ""
    backup_utils.record_run(stored_job["id"], failed)
    assert backup_utils.record_run(stored_job["id"], {"ok": True, "message": "done", "files": 1})["last_cause"] == ""


def test_a_failed_run_without_a_cause_stores_none_and_junk_causes_are_dropped(stored_job):
    assert backup_utils.record_run(stored_job["id"], {"ok": False, "message": "x"})["last_cause"] == ""
    for junk in (42, ["a"], "Not A Code", "x" * 50, None, "", "../etc"):
        stored = backup_utils.record_run(stored_job["id"], {"ok": False, "cause": junk, "message": "x"})
        assert stored["last_cause"] == "" and jobs_store.job_cause(stored) is None


def test_a_job_without_the_field_has_no_cause_and_a_settings_save_cannot_roll_it_back(stored_job):
    assert jobs_store.job_cause(backup_utils.get_job(stored_job["id"])) is None   # legacy: absent
    backup_utils.record_run(stored_job["id"], {"ok": False, "cause": "no_space", "message": "full"})
    assert "last_cause" not in jobs_store.SETTINGS_KEYS
    edited = dict(stored_job, name="Renamed")             # the form's copy, from before the run
    backup_utils.save_job_settings(edited)
    after = backup_utils.get_job(stored_job["id"])
    assert after["name"] == "Renamed" and after["last_cause"] == "no_space"


def test_an_unplugged_target_fails_with_the_drive_cause_end_to_end(tmp_path, monkeypatch):
    """run_job -> record_run -> job_status: the real path from a missing drive to the chip."""
    monkeypatch.setattr(jobs_store, "JOBS_FILE", str(tmp_path / "backup_jobs.json"))
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_text("a")
    job = backup_utils.new_job("Docs", str(source), str(tmp_path / "dst"), schedule="daily")
    backup_utils.save_job(job)
    monkeypatch.setattr(preflight, "nearest_existing_ancestor", lambda path: None)   # the drive is gone
    result = backup_utils.run_job(job)
    assert result["ok"] is False and result["cause"] == "target_unavailable"
    stored = backup_utils.record_run(job["id"], result)
    assert stored["last_cause"] == "target_unavailable"
    chip = status.job_status(stored, datetime.now(UTC), versions=[])
    assert chip.state == "waiting_for_drive" and chip.severity == "warn"


def test_other_preflight_refusals_carry_no_drive_cause(tmp_path):
    source = tmp_path / "empty"
    source.mkdir()
    result = backup_utils.run_job(backup_utils.new_job("Docs", str(source), str(tmp_path / "dst")))
    assert result["ok"] is False and "cause" not in result


# --- a real backup on disk, read with versions=None ------------------------------------------

def test_a_real_backup_reads_protected_and_with_verification_off_not_verified(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs_store, "JOBS_FILE", str(tmp_path / "backup_jobs.json"))
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_text("hello")
    for mode, expected in (("full", "protected"), ("off", "not_verified")):
        job = backup_utils.new_job(f"J{mode}", str(source), str(tmp_path / f"dst-{mode}"),
                                   schedule="daily", verify=mode)
        backup_utils.save_job(job)
        result = backup_utils.run_job(job)
        assert result["ok"], result
        stored = backup_utils.record_run(job["id"], result)
        now = datetime.now(UTC)
        from_disk = status.job_status(stored, now)                       # versions=None: reads the disk
        listed = status.job_status(stored, now, versions=backup_utils.ordered_summaries(stored))
        assert from_disk == listed and from_disk.state == expected, (mode, from_disk)
        # ...and ten days later the same real job is overdue.
        assert status.job_status(stored, now + 10 * D).state in ("overdue", "not_verified")
    # an unreachable target lists empty and the job record carries the verdict
    gone = dict(stored, target=str(tmp_path / "unplugged"))
    assert status.job_status(gone, datetime.now(UTC)).last_good is not None
