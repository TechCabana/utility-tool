# tests/test_ui_catchup.py
# Card 2YDbtx5z through the REAL app (the `ui` fixture of tests/ui_harness.py): the
# one sign-in catch-up task must exist exactly while a scheduled job does, and every
# place that changes the job list must keep it so, exactly once per change:
#   * the app's own start (`main.main()`) syncs it (jobs scheduled before this card
#     get their task; the one-time migration of each job's task is followed by it)
#   * saving a scheduled job (Add dialog) registers the job's own task AND the catch-up
#   * saving a manual job registers no catch-up task
#   * editing the last scheduled job to manual removes it; deleting a job removes it with
#     the last one, and keeps it while another scheduled job remains
#   * a failed catch-up registration never fails the save: the job is stored and the
#     message gets one sentence
#   * restoring the jobs file from its backup copy touches no task (as today)
# The harness's scheduler recorder allows the catch-up task only while the jobs file
# holds a scheduled job (create) or none (delete): see `UiSession._catchup_allowed`
# and `_launchd_catchup_allowed`.
# Every flow runs twice on every machine, once per scheduler shape (`scheduler_os`
# pins it): schtasks and launchd. Linux has no scheduler, checked at the app's start.
import os

import pytest

from ui_harness import SchedulerViolation, require_qapp, scheduler_os, ui  # noqa: F401

APP = require_qapp()

from PySide6 import QtWidgets  # noqa: E402

from tabs import backup_tab  # noqa: E402
from test_ui_smoke import fill_add_dialog, make_folders  # noqa: E402
from utils import backup_utils, scheduler  # noqa: E402


def logical_ops(ui, schtasks_name_is_ours, launchd_label):
    """One task's calls so far as "create" | "delete", the same words for both
    schedulers. launchd registers as `bootout` then `bootstrap`: that pair is one
    "create", and a `bootstrap` without its `bootout` first fails here (launchd
    refuses to load a label that is already loaded)."""
    ops, previous = [], None
    for kind, args in ui.scheduler_calls:
        if kind == "schtasks" and args[1] in ("/create", "/delete") \
                and schtasks_name_is_ours(args[args.index("/tn") + 1]):
            ops.append(args[1].lstrip("/"))
        elif kind == "launchctl" and args[0] == "bootout" and args[2] == launchd_label:
            ops.append("delete")
            previous = args[0]
        elif kind == "launchctl" and args[0] == "bootstrap" and args[2].endswith(launchd_label + ".plist"):
            assert previous == "bootout", f"bootstrap without a bootout first: {ui.scheduler_calls}"
            ops[-1] = "create"
            previous = args[0]
    return ops


def catchup_ops(ui):
    """The catch-up task's calls so far."""
    return logical_ops(ui, lambda name: name == scheduler.CATCHUP_TASK_NAME,
                       scheduler.LAUNCHD_CATCHUP_LABEL)


def own_ops(ui, job_id):
    """The job's own task's calls so far (not the catch-up's)."""
    return logical_ops(ui, lambda name: name == scheduler.task_name(job_id),
                       scheduler.launchd_label(job_id))


@pytest.mark.parametrize("scheduler_os", ["win32", "darwin", "linux"], indirect=True)
def test_booting_with_no_jobs_never_creates_the_catch_up_and_removes_a_stale_one(ui, scheduler_os):
    expected = [] if scheduler_os == "linux" else ["delete"]     # Linux: no scheduler call at all

    def scenario(ui):
        ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        assert catchup_ops(ui) == expected
    ui.run(scenario)
    assert catchup_ops(ui) == expected
    assert {kind for kind, _ in ui.scheduler_calls} <= {"launchctl" if scheduler_os == "darwin" else "schtasks"}


def test_adding_a_scheduled_job_registers_its_task_and_the_catch_up_and_deleting_it_removes_both(
        ui, scheduler_os, tmp_path, monkeypatch):
    source, target = make_folders(tmp_path)
    fill_add_dialog(monkeypatch, "Nightly", source, target, schedule_index=1)      # daily
    monkeypatch.setattr(backup_tab.ConfirmDialog, "ask", staticmethod(lambda *a, **k: True))

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        boot = list(catchup_ops(ui))                         # what the app's own start did
        assert "create" not in boot

        tab.job_add_btn.click()
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None,
                       "the saved job's row and its pre-check")
        job = tab.jobs[0]
        assert own_ops(ui, job["id"]) == ["create"]                          # the job's own task, once
        assert catchup_ops(ui) == boot + ["create"]                          # and the catch-up, once
        assert "catch-up" not in tab.backup_status.text()                    # success says nothing extra

        before = list(ui.scheduler_calls)
        tab.remove_backup_job(job)                                           # the last scheduled job
        yield ui.until(lambda: len(tab.jobs) == 0 and tab.backup_thread is None, "the removal")
        assert own_ops(ui, job["id"]) == ["create", "delete"]                # its task deleted ...
        assert catchup_ops(ui) == boot + ["create", "delete"]                # ... and the catch-up with it
        assert len(ui.scheduler_calls) > len(before)
    ui.run(scenario)


def test_a_manual_job_registers_no_catch_up_task(ui, scheduler_os, tmp_path, monkeypatch):
    source, target = make_folders(tmp_path)
    fill_add_dialog(monkeypatch, "By hand", source, target, schedule_index=0)      # manual

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the Backup page's first load")
        boot = list(catchup_ops(ui))
        tab.job_add_btn.click()
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None,
                       "the saved job's row and its pre-check")
        assert "create" not in catchup_ops(ui)                                # never registered
        assert catchup_ops(ui) == boot + ["delete"]                           # synced: "none wanted"
    ui.run(scenario)


def test_switching_the_last_scheduled_job_to_manual_removes_it_and_back_adds_it_again(
        ui, scheduler_os, tmp_path, monkeypatch):
    source, target = make_folders(tmp_path)
    fill_add_dialog(monkeypatch, "Switcher", source, target, schedule_index=1)

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the first load")
        tab.job_add_btn.click()
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None, "the saved job")
        job = tab.jobs[0]
        before = len(catchup_ops(ui))
        assert catchup_ops(ui)[-1] == "create"

        tab._save_and_schedule(dict(job, schedule="manual"), "Updated")      # the edit handler
        yield ui.until(lambda: tab.backup_thread is None, "the save's pre-check")
        assert catchup_ops(ui)[before:] == ["delete"]                        # exactly once

        tab._save_and_schedule(dict(job, schedule="weekly"), "Updated")
        yield ui.until(lambda: tab.backup_thread is None, "the save's pre-check")
        assert catchup_ops(ui)[before:] == ["delete", "create"]
    ui.run(scenario)


def test_removing_one_of_two_scheduled_jobs_keeps_the_catch_up(ui, scheduler_os, tmp_path, monkeypatch):
    source, target = make_folders(tmp_path)
    fill_add_dialog(monkeypatch, "First", source, target, schedule_index=1)
    monkeypatch.setattr(backup_tab.ConfirmDialog, "ask", staticmethod(lambda *a, **k: True))

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the first load")
        tab.job_add_btn.click()
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None, "the first job")
        other = backup_utils.new_job("Second", str(source), str(target), schedule="daily")
        tab._save_and_schedule(other, "Added")
        yield ui.until(lambda: len(tab.jobs) == 2 and tab.backup_thread is None, "the second job")
        creates = catchup_ops(ui).count("create")
        tab.remove_backup_job(tab.jobs[0])
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None, "one job removed")
        assert catchup_ops(ui)[-1] == "create"                                # re-registered, not deleted
        assert catchup_ops(ui).count("create") == creates + 1
    ui.run(scenario)


def test_a_catch_up_that_cannot_be_registered_never_fails_the_save(
        ui, scheduler_os, tmp_path, monkeypatch):
    source, target = make_folders(tmp_path)
    fill_add_dialog(monkeypatch, "Stubborn", source, target, schedule_index=1)
    real_sync = backup_utils.sync_catchup_task
    monkeypatch.setattr(backup_utils, "sync_catchup_task", lambda *a: (False, "Access is denied."))

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the first load")
        tab.job_add_btn.click()
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None, "the saved job")
        job = tab.jobs[0]
        assert backup_utils.get_job(job["id"]) is not None                    # the job IS stored
        assert own_ops(ui, job["id"]) == ["create"]                           # and its own task registered
        text = tab.backup_status.text()
        assert text.startswith('Added job "Stubborn".') and scheduler.registered_sentence() in text
        assert text.endswith("The catch-up at sign-in could not be set up: Access is denied.")
        assert tab.backup_status.objectName() == "StatusWarn"
    ui.run(scenario)
    assert real_sync is scheduler.sync_catchup_task


def test_restoring_or_emptying_a_damaged_jobs_file_touches_no_task(ui, scheduler_os, tmp_path):
    """Card 46's flows leave the OS tasks alone, as before: the catch-up is not
    synced from them either (a damaged file must never be read as "no jobs")."""
    import json
    good = backup_utils.new_job("Kept", "S", "T", schedule="daily")
    with open(ui.jobs_file + ".bak", "w", encoding="utf-8") as handle:
        json.dump([good], handle)
    with open(ui.jobs_file, "w", encoding="utf-8") as handle:
        handle.write('[{"id": "half')

    def scenario(ui):
        tab = ui.open_page(1)
        yield ui.until(ui.settle_backup_tab(), "the damaged notice")
        assert tab._jobs_damaged and ui.scheduler_calls == []                 # boot touched nothing
        tab.restore_jobs_file()
        yield ui.until(lambda: len(tab.jobs) == 1 and tab.backup_thread is None, "the restored job")
        assert ui.scheduler_calls == []                                       # still nothing
    ui.run(scenario)


def test_the_harness_refuses_a_catch_up_call_that_no_sync_would_make(ui):
    """The narrow allow-rule fails closed: a delete while a scheduled job exists, and a
    create while none does, are violations (so a sync that did either fails a test)."""
    with pytest.raises(SchedulerViolation):
        scheduler._run(["schtasks", "/create", "/xml", "x.xml", "/tn", scheduler.CATCHUP_TASK_NAME, "/f"])
    backup_utils.save_job(backup_utils.new_job("D", "S", "T", schedule="daily"))
    assert scheduler._run(["schtasks", "/create", "/xml", "x.xml", "/tn",
                           scheduler.CATCHUP_TASK_NAME, "/f"]) == (True, "SUCCESS")
    with pytest.raises(SchedulerViolation):
        scheduler._run(["schtasks", "/delete", "/tn", scheduler.CATCHUP_TASK_NAME, "/f"])
    with pytest.raises(SchedulerViolation):                                    # not our name at all
        scheduler._run(["schtasks", "/create", "/xml", "x.xml", "/tn", "Safekeep_CatchUpX", "/f"])
    ui.scheduler_violations.clear()


def test_the_harness_refuses_a_launchd_catch_up_call_that_no_sync_would_make(ui, tmp_path):
    """The same rule in launchd's shape, failing closed. Calls the recorder directly,
    so it runs the same on every machine."""
    domain, label = scheduler._launchd_domain(), scheduler.LAUNCHD_CATCHUP_LABEL
    plist = str(tmp_path / (label + ".plist"))
    bootout, bootstrap = ["bootout", domain, label], ["bootstrap", domain, plist]

    def refused(args):
        with pytest.raises(SchedulerViolation):
            scheduler._launchctl(args)

    # No scheduled job: removing is fine, loading is not.
    assert scheduler._launchctl(bootout) == (False, "")
    assert ui.scheduler_problems() == []
    refused(bootstrap)

    backup_utils.save_job(backup_utils.new_job("D", "S", "T", schedule="daily"))
    ui.scheduler_violations.clear()
    # A bootout alone, while a scheduled job exists, is a deletion ...
    scheduler._launchctl(bootout)
    assert len(ui.scheduler_problems()) == 1 and "never bootstrapped" in ui.scheduler_problems()[0]
    refused(bootout)                                          # ... and a second one is refused at once
    # ... while the pair a re-register makes is clean.
    assert scheduler._launchctl(bootstrap) == (True, "")
    ui.scheduler_violations.clear()
    scheduler._launchctl(bootout)
    scheduler._launchctl(bootstrap)
    assert ui.scheduler_problems() == []

    # Not our label, not our job, not a verb the app uses, not a temp plist.
    refused(["bootout", domain, label + "X"])
    refused(["bootstrap", domain, str(tmp_path / (label + "X.plist"))])
    refused(["bootout", domain, scheduler.launchd_label("deadbeef")])
    refused(["kickstart", domain, label])
    refused(["bootstrap", domain, os.path.join(os.path.abspath(os.sep), "elsewhere", label + ".plist")])
    assert len(ui.scheduler_violations) == 5
    ui.scheduler_violations.clear()
