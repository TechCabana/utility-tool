# tests/test_attention.py
# Card QEKju5pw, part 2's logic (Qt-free): which backups put the banner up, and its words.
# The rule is `status.job_status`'s -- these tests also pin that no second rule or second
# source of words crept in. The widget and the window are tested in test_ui_attention.py.
from datetime import datetime, timedelta, timezone

import pytest

from utils import attention, status
from utils.jobs_store import FINISHED_UTC_FORMAT

UTC = timezone.utc
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
H, D = timedelta(hours=1), timedelta(days=1)


@pytest.fixture(autouse=True)
def zone(monkeypatch):
    """The machine's zone pinned to UTC, so the status's dates are the same everywhere."""
    monkeypatch.setattr(status, "_LOCAL_TZ", UTC)


def job(job_id="j1", name=None, age=2 * H, schedule="daily", **fields):
    """A plain job whose last good backup is `age` before NOW."""
    record = {"id": job_id, "name": name or f"Job {job_id}", "source": "S", "target": "T",
              "schedule": schedule, "at": "20:00", "last_run": "2026-12-05T10:00:00",
              "last_result": "ok", "last_finished_utc": (NOW - age).strftime(FINISHED_UTC_FORMAT)}
    record.update(fields)
    return record


def failed(job_id="j1", **fields):
    """A job whose last run failed for a reason the person can act on."""
    return job(job_id, last_result="failed: Backup failed: The drive is full. Nothing was pruned.",
               last_cause="no_space", **fields)


def ids(items):
    """The job ids of `items`, in order."""
    return [item.job_id for item in items]


# --- which backups -------------------------------------------------------------------------

@pytest.mark.parametrize("label, record, expected", [
    ("failed", failed(), "Failed"),
    ("interrupted", job(last_result="interrupted: started 2026-12-05T09:00:00 and never finished"),
     "Interrupted"),
    ("overdue", job(age=4 * D), "Overdue by 3 days"),
    ("protected", job(), None),
    ("waiting for drive", job(last_result="failed: The target drive is not available.",
                              last_cause="target_unavailable"), None),
    ("never run", job(last_run="", last_result="", last_finished_utc=""), None),
    ("cancelled with a fresh good backup", job(last_result="cancelled"), None),
    ("not verified only", job(last_finished_utc="", last_run="2026-12-05T10:00:00"), None),
    ("manual and old", job(schedule="manual", age=300 * D), None),
])
def test_which_states_show_the_banner(label, record, expected):
    items = attention.attention_items([record], NOW)
    assert [item.label for item in items] == ([expected] if expected else []), label


def test_a_drive_missing_past_interval_and_grace_shows_as_overdue_not_silently():
    """Review gate, batch 8: the status keeps `waiting_for_drive` however long the
    drive is away, so the banner must read `overdue_by` or a drive unplugged for ten
    days shows nothing but an amber chip. Inside the grace it stays quiet."""
    unplugged = dict(last_result="failed: The target drive is not available.",
                     last_cause="target_unavailable")
    late = job("late", name="USB", age=10 * D, **unplugged)
    in_grace = job("fresh", age=26 * H, **unplugged)
    assert status.job_status(late, NOW, versions=[]).state == status.WAITING_FOR_DRIVE
    items = attention.attention_items([in_grace, late], NOW)
    assert [(item.job_id, item.label) for item in items] == [
        ("late", "Overdue by 9 days, drive not connected")]
    banner = attention.banner_for(items)
    assert banner.severity == "warn"
    assert banner.text.startswith("USB needs attention: Waiting for the backup drive")


def test_a_cancelled_job_that_is_otherwise_overdue_still_shows_as_overdue():
    items = attention.attention_items([job(age=4 * D, last_result="cancelled")], NOW)
    assert [item.label for item in items] == ["Overdue by 3 days"]


def test_a_running_job_does_not_show(monkeypatch):
    live = job(running={"since": "2026-12-05T11:59:00", "stamp": "x", "pid": 1})
    monkeypatch.setattr(status.runner, "job_interrupted", lambda j: None)
    assert status.job_status(live, NOW).state == status.RUNNING
    assert attention.attention_items([live], NOW) == []


def test_failures_come_first_then_each_group_in_the_files_order():
    jobs = [job("o1", age=5 * D), failed("f1"), job("ok"), job("o2", age=9 * D), failed("f2")]
    assert ids(attention.attention_items(jobs, NOW)) == ["f1", "f2", "o1", "o2"]


def test_no_disk_is_read_and_the_cached_versions_are_what_the_status_judges(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the banner must never list a job's target")
    monkeypatch.setattr(status, "ordered_summaries", refuse)
    monkeypatch.setattr(status, "_read_versions", refuse)
    asked = []

    def versions_for(job_id):
        asked.append(job_id)
        return []
    assert attention.attention_items([failed()], NOW, versions_for)
    assert attention.attention_items([failed()], NOW)                     # no cache at all: still none read
    assert asked == ["j1"]


def test_the_state_comes_from_job_status_and_not_a_second_rule(monkeypatch):
    seen = []
    real = status.job_status

    def spy(record, now, *, versions=None):
        seen.append((record["id"], versions))
        return real(record, now, versions=versions)
    monkeypatch.setattr(attention, "job_status", spy)
    attention.attention_items([failed("a"), job("b")], NOW, lambda job_id: [("v", None)])
    assert seen == [("a", [("v", None)]), ("b", [("v", None)])]


def test_junk_never_raises_and_is_left_out():
    jobs = [None, "x", 5, {}, {"id": ""}, {"id": 7}, {"id": "k", "schedule": 3, "last_result": ["x"]},
            failed("good")]
    assert ids(attention.attention_items(jobs, NOW)) == ["good"]
    assert attention.attention_items(None, NOW) == [] and attention.attention_items("text", NOW) == []


# --- the words ------------------------------------------------------------------------------------

def test_one_backup_reads_name_needs_attention_with_the_status_reason_verbatim():
    record = failed("a", name="Family photos")
    items = attention.attention_items([record], NOW)
    banner = attention.banner_for(items)
    reason = status.job_status(record, NOW, versions=[]).reason
    assert banner.text == f"Family photos needs attention: {reason}"
    assert banner.severity == "error" and banner.details == [f"Family photos: {reason}"]


def test_an_overdue_only_banner_is_a_warning_and_a_failed_one_an_error():
    assert attention.banner_for(attention.attention_items([job(age=4 * D)], NOW)).severity == "warn"
    mixed = attention.banner_for(attention.attention_items([job("o", age=4 * D), failed("f")], NOW))
    assert mixed.severity == "error"


def test_two_backups_are_joined_with_and():
    banner = attention.banner_for(attention.attention_items(
        [failed("a", name="A"), job("b", name="B", age=4 * D)], NOW))
    assert banner.text == "2 backups need attention: A (Failed) and B (Overdue by 3 days)"


def test_three_backups_are_all_named_and_more_than_three_are_capped_with_a_count():
    three = attention.attention_items([failed("a", name="A"), failed("b", name="B"), failed("c", name="C")], NOW)
    assert attention.banner_for(three).text == "3 backups need attention: A (Failed), B (Failed), and C (Failed)"
    five = attention.attention_items([failed(x, name=x.upper()) for x in "abcde"], NOW)
    banner = attention.banner_for(five)
    assert banner.text == "5 backups need attention: A (Failed), B (Failed), C (Failed), and 2 more"
    assert len(banner.details) == 5                                      # the tooltip names every one
    assert "D" not in banner.text.replace("need", "").replace("attention", "")


def test_nothing_to_say_is_none():
    assert attention.banner_for([]) is None


def test_a_name_is_one_capped_line_and_markup_is_left_as_text():
    record = failed("a", name="<b>x</b>\nline two " + "N" * 200)
    (item,) = attention.attention_items([record], NOW)
    assert "\n" not in item.name and len(item.name) <= attention.NAME_MAX and item.name.startswith("<b>x</b> line two")
    nameless = attention.attention_items([dict(failed("zzz"), name="")], NOW)
    assert nameless[0].name == "zzz"                                     # the id when there is no name
