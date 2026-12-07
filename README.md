<div align="center">

# Safekeep

**Versioned, scheduled folder backups with restore, in one offline desktop app.**

[![License](https://img.shields.io/github/license/TechCabana/utility-tool?style=flat&color=blue)](LICENSE)
[![Language](https://img.shields.io/github/languages/top/TechCabana/utility-tool?style=flat)](https://github.com/TechCabana/utility-tool)
[![tests](https://github.com/TechCabana/utility-tool/actions/workflows/tests.yml/badge.svg)](https://github.com/TechCabana/utility-tool/actions/workflows/tests.yml)
[![Last commit](https://img.shields.io/github/last-commit/TechCabana/utility-tool?style=flat)](https://github.com/TechCabana/utility-tool/commits/main)

[Overview](#overview) ·
[Installation](#installation) ·
[What a backup keeps](#what-a-backup-keeps-and-what-a-check-proves) ·
[Architecture](#architecture) ·
[Testing](#testing) ·
[Contributing & Licence](#contributing--licence)

</div>

---

> **TL;DR:** Safekeep is a PySide6 desktop app for one job: backing folders up. A backup
> job copies a source folder into a new timestamped version under a target folder, keeps the
> last few versions, can be scheduled through Windows Task Scheduler, and restores a version
> into a new folder. The app runs fully offline.

## Overview

| | |
| --- | --- |
| **Status** | Maintenance (feature-complete, fixes only) |
| **Stack** | Python 3.9+, PySide6 (Qt) |
| **Hosting** | None; runs locally as a desktop app |
| **License** | MIT |
| **Live** | Not applicable, no hosted deployment |

### Goal

One desktop tool that keeps copies of the folders that matter on another drive, and gets
them back. The image, file and disk-cleanup tools this app used to carry were removed so
backup is the only job it does. "Finished" means a backup runs reliably offline against
local folders, with real progress feedback, and a stored version can be restored.

### Scope

| In scope | Not in scope |
| --- | --- |
| Backup jobs: one source folder copied into a new timestamped version folder under a target on every run | Cloud targets, accounts, sync, or any network access |
| Keeping the last N versions per job and deleting older ones | Block-level or disk-image backups |
| Scheduling a job daily or weekly through Windows Task Scheduler; a scheduled run opens no window; a PC that was off at the time catches up when you sign in | macOS scheduling is written but has never run on a Mac |
| A Restore table showing each job's last backup and how much has changed since | Restoring over the live source folder; a restore always lands in a new folder |
| Windows and macOS, run from source or packaged with PyInstaller | An installer/updater; PyInstaller output is a raw binary only |

---

## Installation

### Prerequisites

| Requirement | Version | Notes |
| --- | --- | --- |
| Python | 3.9+ | Only interpreter this was built against |
| pip | Any recent | Installs the two pinned dependencies |

### 1. Clone

```bash
git clone https://github.com/TechCabana/utility-tool.git
cd utility-tool
```

### 2. Install

```bash
python -m venv venv
# macOS/Linux
source venv/bin/activate
# Windows (PowerShell)
.\venv\Scripts\activate

pip install -r requirements.txt
```

Installs `PySide6==6.7.2`. Also installs `pytest==9.1.1`, listed in the same flat
`requirements.txt` since no dev/prod split convention exists in this repo yet.

### 3. Run

```bash
python main.py
```

A light-themed window opens with a sidebar and three tabs: Home, Backup, Settings. The window title bar, sidebar header and every other surface in the app go by
"Safekeep" (one word).

### 4. Verify

Run the automated suite (`pytest tests/`, see [Testing](#testing)), then confirm the install
worked by checking that the window opens, the light Soft Rose stylesheet is applied (not the
plain OS default), and all three sidebar tabs switch pages when clicked.

### 5. Configure

No environment variables or secrets are needed. Backup jobs are written to an OS-specific
per-user directory (`utils/fs_utils.py`, function `app_dir()`):

| Platform | Location |
| --- | --- |
| Windows | `%APPDATA%\Safekeep\backup_jobs.json` |
| macOS | `~/Library/Application Support/Safekeep/backup_jobs.json` |
| Linux | `~/.config/Safekeep/backup_jobs.json` |

Nothing here is committed to the repo, and nothing needs to be.

**Upgrading from UtilityTool.** Safekeep was called UtilityTool before. On first start it copies
everything from the old app-data folder (`%APPDATA%\UtilityTool` and its macOS/Linux
equivalents) into the new one, never overwriting a file already there, and leaves the old folder
in place as a safety copy. It also re-registers each scheduled job as `Safekeep_Backup_<id>` and
deletes the old `UtilityTool_Backup_<id>` task only once the new one has registered; if that
fails, the old task keeps running and the app says so. Settings (theme, last tab) carry over too.
The logic is in `utils/migrate.py`.

**How a scheduled job runs on Windows.** Each daily or weekly job is registered as the task
`Safekeep_Backup_<id>`, as the signed-in user with least privilege and no stored password (so
it runs only while you are signed in). Its settings are fixed, and are what make "I start my
machine and the backup happens" hold:

| Setting | Value | Effect |
| --- | --- | --- |
| Start when available | on | a start missed because the PC was off or asleep runs once the PC is back |
| Start on battery / stop on battery | allowed / not stopped | a laptop on battery still backs up, and unplugging mid-run does not kill the copy |
| Execution time limit | none | Windows' default 72-hour limit never cuts off a very large first backup |
| Wake the PC to run | off | a sleeping PC is not woken; the missed start runs when it is next on |
| Two runs at once | ignored | a second start while one runs does nothing (the per-job lock backs this up) |

Weekly jobs run on Monday. **A task registered by an older build keeps Windows' old defaults
(no catch-up, no battery) until that job is saved again in the app**, because saving
re-registers it; nothing rewrites existing tasks on its own, except that the first start after
upgrading from UtilityTool re-registers every scheduled job as described above. macOS is
unchanged: launchd already runs a missed calendar start when the Mac wakes (unverified on a
Mac, like the rest of the launchd path).

**Catching up at sign-in.** `StartWhenAvailable` is Windows' own rule for a missed start (the
table above; how it behaves across a full power-off has not been checked here), and it cannot
help a job whose task was never registered or never fired. So Safekeep does not rely on it alone
and also registers
ONE per-user task, `Safekeep_CatchUp`, that runs `main.py --catch-up` two minutes after you
sign in (the delay is the task's own, so a catch-up does not compete with the desktop starting).
It has the same principal and settings as a job's task (your account, least privilege, no stored
password, on battery, no time limit). It is created when the first scheduled job is saved and
removed with the last one (deleting the job, or switching it to manual), and the app re-checks
it every time it starts, which also gives jobs scheduled by an older build their catch-up.
Nothing is created while every job is manual.

What it runs: every scheduled job whose last good backup is older than its interval plus the
same grace "Overdue" uses (so the Backup page and the catch-up always agree: a daily job after
26 h 24 min, a weekly one after 7 d 16 h 48 min), one after another through exactly the run a
scheduled task makes (same pre-flight, first-run pre-check, warnings and automatic test restore),
with the run log's `trigger` set to `catchup`. A scheduled job that has never produced a backup
is run too. Never run by it: manual jobs, a job that is running now, a job inside its interval,
and a job whose latest attempt failed while it has no good backup at all (that is a fault for you
to fix, not one to repeat at every sign-in). A job whose backup drive is not connected is skipped
and not run, so the catch-up never writes a failure over the job's last result just because the
drive was unplugged; a job that is already running is skipped too. One job failing does not stop
the others, and only one catch-up runs at a time (a second one exits 4). It prints one line per
job ("Caught up", "Skipped (drive not connected)", "Skipped (already running)", "Failed") and a
summary. On macOS the same thing is a per-user launchd agent, `com.techcabana.safekeep.catchup`,
with `RunAtLoad` (no delay is available); written but never run on a Mac, like the rest of the
launchd path. Linux has no scheduler here, so there is no sign-in task.

**Failures are loud.** A scheduled backup runs with nobody at the machine, so a failure used to
print one line and exit 1 where no one looks. Two things now make it visible:

- **A Windows notification from the run itself.** When a scheduled run or a sign-in catch-up ends,
  Safekeep raises one notification if the backup **failed** (or the job reads Interrupted), or
  **finished but skipped files**. It names the backup and the reason in one line ("Safekeep: Family
  photos needs attention" / "The last backup failed: The drive is full. The last good backup was 2
  days ago."; "Safekeep: Docs finished with a note" / "3 files were not copied: a.txt, b.txt and 1 more."),
  with file names only and no folder paths, at most 200 characters. It is raised by the run's own
  process, so **the app does not need to be open**. Nothing is raised for a good backup, for the quiet
  notes (files that changed while copying, shortcuts not followed, a held clean-up), for a backup you
  cancelled, for one refused because it was already running, or for a drive that is simply not
  connected (that is normal for a removable drive; once its last good backup is past the Overdue
  threshold the banner below shows it, as "Overdue by ..., drive not connected"). A backup you start with Back up now in the window raises none either: you are looking at it.
  A catch-up raises at most three, and folds the rest into one "N more backups need attention".
  It costs no dependency: a short Windows PowerShell script shows the toast, and the backup's name and
  reason are handed to it in environment variables, never written into the command or the script, so a
  hostile folder or file name cannot run anything. It can never change a run: the exit code and
  every printed line are the same with or without it, a missing PowerShell or a failure is one line
  in `logs/notify.log` (no names), and `SAFEKEEP_NO_NOTIFY=1` switches it off. The toast shows
  "Windows PowerShell" as its source (it borrows that program's registration so Safekeep writes nothing to the
  registry). macOS uses `osascript` and Linux does nothing; the macOS path has never been run on a Mac. To see one
  now: `python -c "from utils.notify import notify; print(notify('Safekeep test', 'This is a test notification.'))"`
  (prints `True` once it has been handed to Windows). The tests never raise a real notification; a
  toast on a real desktop has not been looked at yet.
- **A banner across the top of the window.** If any backup has Failed, been Interrupted or gone Overdue,
  the window shows one line on every page, "Family photos needs attention: The last backup failed: ..." or,
  for several, "3 backups need attention: A (Failed), B (Overdue by 4 days), and C (Failed)" (three names
  at most, then "and N more"; hover for every reason). It has **no close button**: it stays until the
  condition clears and goes by itself. Never run, Not verified, a cancelled run, a running backup and
  a drive that is not connected while its backup is still inside the Overdue threshold do not raise
  it; a drive missing for longer does, as "Overdue by ..., drive not connected". **Back up now** switches to the Backup page and runs the affected
  backups one after another through the page's own Run (the same lock and progress; never two at once;
  it waits for an operation already under way, and is greyed with "A backup is already running"
  meanwhile). It is judged when the window opens, after every run, save and removal, and every five
  minutes (a backup goes Overdue with the clock, not with an event). It never reads a backup drive
  itself: it uses the job's own record and the version list the Backup page last read, so on a fresh
  start a job from a build older than `last_finished_utc` may not show until the Backup page has loaded
  once. Not yet looked at on a real display.

### Everyday use

| Task | Command |
| --- | --- |
| Run from source | `python main.py` |
| Build a standalone binary | See [Building a standalone binary](#building-a-standalone-binary) below |

### Building a standalone binary

`pyinstaller --onefile --windowed main.py` alone does **not** bundle `assets/` or `styles/`
(confirmed against a real build, which reported "Copying 0 resources to EXE") — the resulting
binary launches with no theme, no bundled font and no icon. Pass `--add-data` for both
directories; the separator between source and destination differs by OS (`;` on Windows, `:`
everywhere else).

```bash
pip install pyinstaller
```

**Windows (PowerShell or cmd):**

```powershell
pyinstaller --onefile --windowed --name "Safekeep" `
  --add-data "styles;styles" `
  --add-data "assets;assets" `
  main.py
```

Writes `dist\Safekeep.exe`. The local `Safekeep.spec` (gitignored by `*.spec`) carries the
same settings: `python -m PyInstaller --noconfirm --clean Safekeep.spec`.

**macOS (or Linux):**

```bash
pyinstaller --onefile --windowed --name "Safekeep" \
  --add-data "styles:styles" \
  --add-data "assets:assets" \
  main.py
```

Writes `dist/Safekeep.app` on macOS, or a plain `dist/Safekeep` executable on Linux.

The packaged binary is unsigned on both platforms — see
[If it does not work](#if-it-does-not-work) for the SmartScreen/Gatekeeper warnings this
triggers and the one-time workaround for each. Windows Task Scheduler entries created by the
Backup screen point at the interpreter and script path used at job-creation time; re-create backup
jobs after switching from running-from-source to a packaged binary so the scheduled task
invokes the right thing.

### If it does not work

| Symptom | Cause | Fix |
| --- | --- | --- |
| Window opens with no theme styling | `styles/theme.qss.tmpl` failed to load | Paths are resolved next to `main.py`, so the working directory does not matter; check the console for a `[WARN] Could not load stylesheet` line and that `styles/` was not moved |
| Text renders in a system font, not Manrope | The bundled `.ttf` files under `assets/fonts/` are missing | Check the console for `[WARN] Could not load font`; restore `assets/fonts/` from the repo |
| A packaged binary is missing its font, icon or theme | `pyinstaller --onefile` alone does not bundle `assets/`, `styles/` or `widgets/` (confirmed against a real build, which reported "Copying 0 resources to EXE") | Add `--add-data` flags (or a `.spec` file) for `assets`, `styles` and `widgets` before packaging for distribution; running from source is unaffected |
| Windows taskbar shows the Python interpreter icon, not the app icon | `setWindowIcon()` sets the title-bar icon only; Windows groups taskbar icons by process, which needs an explicit AppUserModelID or a packaged binary | Cosmetic only: package with PyInstaller, or set an AppUserModelID before opening the window, to fix the taskbar icon specifically |
| Windows shows "Windows protected your PC" (SmartScreen) when running the packaged `.exe` | The binary isn't code-signed (see below) | Click "More info", then "Run anyway" |
| macOS says the app "is damaged and can't be opened" / prompts to move it to the Trash (Gatekeeper) | The binary isn't code-signed or notarized (see below) | Right-click (or Control-click) the app, choose "Open", then confirm "Open" in the dialog that appears. This is a one-time step per machine — it tells Gatekeeper to trust this specific app going forward |

**Why these warnings appear:** this is a personal, single-developer tool, and no Apple
Developer account or Windows code-signing certificate has been purchased for it — both cost
money on an ongoing basis, for a tool built primarily for its own developer to use. The OS has
no way to vouch for an unsigned binary, so it warns by default; that warning is not a sign of
malware, just of an indie tool that hasn't paid for a certificate.

---

## What a backup keeps, and what a check proves

**What is copied.** Every ordinary file under the source folder, with its modified time. On
Windows the hidden, system, archive and read-only marks are kept too, so a hidden file is still
hidden after a restore. Two things are left out. Alternate data streams are not backed up: these
are the extra data Windows can attach to a file, such as the "downloaded from the internet" mark
(`Zone.Identifier`), so a restored file does not carry that mark. Symbolic links and junctions
(shortcuts to a folder or file somewhere else) are not followed, so what they point to is not in
the backup, and they are named instead of dropped without a word: the job reads "OK, N
shortcuts not followed" (with the skipped and changed counts first when there are any), its
Status tooltip lists up to five of them, a run's message says, for example, "2 shortcut
folders point somewhere else and were not followed: Archive, Photos. Add those locations as
their own backup", and the headless run prints a `[WARN]` line to stderr (exit code
unchanged). Windows' own profile junctions (`My Documents`, `Application Data` and the like,
which Windows marks hidden and system and which point back into the same profile) are not
counted; a junction you made yourself is counted even when it has one of those names.

**Stored files are marked read-only.** Once a backup is finished its files and its checksum
list are marked read-only (on macOS and Linux the write permission is dropped), so an accidental
save or script is refused, which protects against accidents but not against someone who clears
the mark on purpose, and a restored file is an ordinary writable file unless the original was
read-only; backups made by earlier versions are not marked.

**Version names use local time; their order does not.** A version is named for the computer's
clock when its backup started, for example `20261025-013000`. When the clocks go back in
autumn, one hour happens twice, so a backup made later can carry an earlier name than one made
before it. Safekeep therefore does not order backups by name. Each backup's checksum list ends
with the UTC time the backup finished, and Restore's default choice, the clean-up that keeps
only the last few versions, the newest-verified-copy rule, the file-count comparison that holds
back a clean-up and the "changes since" figure all use that time. The names and folders are
unchanged. A backup made before this change has no recorded time, so those are ordered by name
and counted as older than any backup that has one; the old mix-up can therefore still happen
for two of those made inside the same repeated hour, and for a backup whose checksum list has
since been damaged. A run never deletes the backup it has just made, whatever its name.

**What the check proves.** While it copies, Safekeep records a SHA-256 checksum of each file,
taken from the bytes it actually read from the source. Before a new version is kept, the job's
Verification setting (under Advanced in the job form) decides how the copy is checked:

- **Full** (the default) re-reads every copied file from the backup drive and compares its size
  and checksum with the record, and confirms every file on the record is there.
- **Quick** checks the size of every file and re-reads a sample (about 5%, at most 500 files,
  always including the largest and the most recently changed one).
- **Off** checks nothing. The version is kept but marked "not verified", and it never counts as
  the last known-good copy.

A failed check fails the run: nothing is pruned and earlier backups are left as they were. A
passing Full check means every file that was copied is on the backup drive with the bytes
Safekeep read. It does not mean:

- **Every source file is in the backup.** A file that cannot be read, such as one another
  program has locked, is tried once more at the end of the copy and then skipped. The job reads
  "OK, N skipped" instead of "OK", and its Status tooltip gives the count and up to five names.
  If more than 30% of the files (and at least three) could not be copied, the run fails instead.
- **The source stood still.** Safekeep does not take a snapshot. After copying each file it
  looks at the source again, and a file whose size or modified time is not what it was before
  the copy changed underneath the read, so it is copied once more. If it changed again, that
  second copy is kept and the file is marked in the checksum list; the job then reads "OK, N
  changed during backup" (with the skipped count first when there is one, for example "OK, 1
  skipped, 1 changed during backup") and its Status tooltip names up to five of the files.
  The check still only confirms that the copy matches what was read, so a marked file may mix
  old and new parts: close the program using it and back up again. A change that leaves both
  the size and the modified time as they were is not seen, and a snapshot of the source
  (Windows shadow copy) is planned, not built.
- **The backup stays intact.** The check runs once, right after the copy, and its re-read can
  be answered from the computer's memory rather than the disk. Nothing re-checks stored versions
  later, so bit rot on the backup drive goes unnoticed until you restore; a scheduled deeper
  check is not built yet. A restore does compare each file it copies against the record and
  names any that do not match.
- **You can restore all of it.** A test restore (below) tries a sample, not every file.

**What a test restore proves.** After a job's first successful backup (and again after each
later one until a test has passed once; a job with Verification Off is not tested), Safekeep
restores a random sample into a temporary folder, reads every restored file back from disk,
compares its size and checksum with the checksum list and deletes the folder. The sample is
about 5% of the files (at least 5, at most 50) plus the largest file; the automatic run leaves
out any file over 1 GiB and stops at 2 GiB in total, so a first backup is not doubled in time,
and a test you start yourself always includes the largest. The result is stored on the job
(`last_restore_test`) and logged as its own line; if it finds a problem the backup still reads
OK, its message gains one sentence naming the files (shown as a warning on the Backup screen), and a headless run prints a `[WARN]` line
to stderr. Run one yourself with `main.py --test-restore <id>`, which tests the newest verified
version and exits 0 passed, 5 a sampled file did not match, 6 cannot be tested (no verified
backup, no checksum list or a damaged one; never reported as a pass), 2 no such job, 3 jobs
file damaged, 4 job is running. A pass proves that those files come back and match the recorded
checksums when read back. It does not prove the files outside the sample, that the source was
complete, or that the backup drive is free of later bit rot. There is no button for it yet.

**An interrupted run is not resumed.** If the power goes or the program is killed part-way
through a run, Safekeep does not pick the copy up where it stopped. The half-finished copy is
never treated as a version, the job's Status reads "Interrupted: started ... and never
finished", and the next run starts again from the beginning. A backup drive that is unplugged
mid-run is a failed run instead, reported with its cause, and the next run likewise starts
over. Closing the app while a backup runs cancels it: the half-finished copy is removed and the
job reads "Cancelled" (stored as `cancelled`, the same word the run log uses; a neutral
status, not the red "Failed"), not "Interrupted", and the earlier backup stays the newest
verified one. A close that comes
after the copy was checked and kept, while older versions are being removed, waits for that
step to finish and records the backup as made.

**One protection status per backup.** On the Backup page, the coloured word under each job's
name answers "is my data protected right now?", with one plain sentence on hover saying why; the
**Status** column still says what the last run did ("OK, 1 skipped", "Cancelled").
They can differ, which is the point: a daily job that last ran ten days ago reads
"OK" under Status and "Overdue" under its name. The words come from one function
(`utils/status.py`, `job_status`), which the other screens are meant to read too.

| Protection | Meaning |
| --- | --- |
| **Protected** (green) | The last good backup is inside its schedule and its manifest says it was checked. A **manual-only** job is also "Protected" when checked, in the neutral style, and its sentence says how old the backup is: nobody schedules it, so it is never Overdue. |
| **Overdue** (amber) | A scheduled job whose last good backup is older than its interval plus a grace period, with how long past due and the date of that backup. |
| **Failed** (red) | The last attempt failed or was interrupted, with the reason; the sentence also says when the last good backup was. |
| **Not verified** (amber) | The newest backup has no completed check (verification is off for the job, or it predates checksum lists), so it may not restore. |
| **Never run** (neutral) | No backup has finished yet. |
| **Waiting for drive** (amber) | The last attempt failed only because the backup drive was not connected (`target_unavailable`): normal for a removable drive, so not red. A full drive, a path that is too long, a different drive in its place, or a vanished source stay Failed. |
| **Running** (neutral) | A backup is under way now. |

"Overdue" means more than one **interval** (a day for daily, seven days for weekly) plus a
**grace** of the larger of two hours and a tenth of the interval, so a daily job turns
Overdue 26 h 24 min after its last good backup and a weekly one after 7 d 16 h 48 min; a
laptop that was asleep at 20:00 and catches up at logon is not flagged in between. The last
good backup time is the job's `last_finished_utc` (the checksum list's own finish time when
that is missing, the last run time for a job from an older build). A run you cancelled does
not change any of this: the job is judged as if it had not happened, with one added sentence.

---

## Architecture

### Tools and technologies

![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat&logo=python&logoColor=white)
![PySide6](https://img.shields.io/badge/PySide6-6.7.2-41CD52?style=flat&logo=qt&logoColor=white)
![pytest](https://img.shields.io/badge/pytest-9.1.1-0A9EDC?style=flat&logo=pytest&logoColor=white)

| Layer | Choice | Why this one |
| --- | --- | --- |
| Language | Python 3.9+ | Same language on both target OSes, minimal setup for a personal tool |
| UI toolkit | PySide6 (Qt for Python) | Native-feeling cross-platform desktop widgets, QSS for theming |
| Storage | JSON file in the OS app-data directory | No database needed for a handful of backup jobs |
| Packaging | PyInstaller `--onefile` | Measured against Nuitka onefile on this app: 47 MB / 2.9s cold start vs. 80 MB / 3.1s and a more fragile toolchain (see the decision table below) |
| Hosting | None (local desktop app) | Nothing to deploy or serve |
| Automation | GitHub Actions | Runs the test suite on Windows and macOS for every push to `main` and every pull request; see [Testing](#testing) |
| Testing | pytest, `utils/` only | See [Testing](#testing); the Qt-driven `tabs/` layer stays manually verified |

### How the pieces fit

```mermaid
flowchart LR
    A[Sidebar nav] --> B[QStackedWidget]
    B --> C[Tab UI: Home / Backup / Settings]
    C --> D[QThread worker]
    D --> E[utils/backup_utils.py]
    E --> F[Versioned folders under the target]
    E --> G[backup_jobs.json in app-data dir]
    E --> H[Windows Task Scheduler]
```

<!-- ASCII fallback:
```
  Sidebar nav -> QStackedWidget -> Tab UI -> QThread worker -> utils/backup_utils.py -> version folders
                                                                                    \-> backup_jobs.json, Task Scheduler
```
-->

### End to end walk-through

1. `main.py` builds `MainWindow`, registers the bundled Manrope and Geist Mono fonts, builds the sheet from `styles/theme.qss.tmpl`,
   and mounts three tabs (Home, Backup, Settings) into a `QStackedWidget` switched by the
   sidebar buttons.
2. In `tabs/backup_tab.py`, the user adds a job (name, source, target, schedule, versions to
   keep). Saving it writes `backup_jobs.json` and registers a Windows scheduled task whose
   action is `main.py --run-backup-job <id>`, a headless path that opens no window. The task is
   created from an XML definition (`schtasks /create /xml`, built by `task_xml` in
   `utils/scheduler.py`), not from `/sc` and `/st` switches, because only a definition can set
   the options below.
3. Run Now, Restore and the changes-since measurement each start a `QThread` running
   `BackupWorker`, which calls the pure functions in `utils/backup_utils.py` and emits progress
   signals the tab renders as a progress bar.
4. A run first checks it can succeed (pre-flight: source present and non-empty, target not
   inside the source, enough free space, the same target drive as before), then copies the
   source into `<target>/<job id>/<timestamp>.partial/`, hashing every file into a
   `<timestamp>.manifest.jsonl` beside it (one line per file with its path, size, modified time
   and SHA-256, plus `"changed": true` for a file still changing on its second copy and
   `"ro": true` when the source file was read-only; the last line records the file and byte
   counts, the check mode and result, `finished_utc`, the UTC time versions are ordered by, and
   `"protected": true`, meaning the version's files were marked read-only and restore takes each
   file's read-only state from `ro`). By default every copied file is re-read and checked
   against the manifest before the folder is renamed to `<timestamp>/`; a mismatch fails the
   run and prunes nothing. Each job can instead use a quick check (every file's size, plus the
   hashes of a sample of at most 500 files) or no check at all; a version made with the check
   off is kept but marked "not verified" and never counts as the last known-good copy.
   Versions beyond the number kept are then pruned, but the newest verified version is never
   deleted. A restore copies the newest verified version into a new folder the user picks,
   and asks first when a newer version was never verified or when none is; it never writes
   over the live source. A restore always creates a new folder named `<job>-restored-<version>`
   and writes only inside it, so a second restore of the same version goes into a new folder
   with a number added (`...-2`, `...-3`) and leaves the earlier one, and any edits in it, alone.
5. A run that cannot finish honestly fails instead of saving a partial copy: if the backup
   drive fills up, disappears or refuses a write, or the source folder disappears, or at least
   three files and more than 30% of them cannot be read, or nothing at all could be copied,
   nothing is promoted or pruned and earlier versions are left as they were. A file that cannot
   be read at first (often one another program has locked) gets one more try once the rest of
   the tree is copied; if it still cannot be read it is skipped and counted in the result, and
   the job then reads "OK, N skipped" rather than plain OK. A file that changed while it
   was being copied is copied once more (that is its one extra attempt, in total); one that
   is still changing is kept and counted separately, and the job reads "OK, N changed during
   backup". A run that copied more
   than 30% fewer files than the largest version still kept (verified or not) succeeds and
   keeps that larger version aside ("pruning held") while the others are pruned as usual, so
   an emptied source cannot roll the last complete copy out of retention and a source that
   stays smaller costs one extra version, not unbounded growth. The hold ends when the count
   recovers, or when the owner says the shrink was expected ("This is expected: forget the
   larger backup" on the job, or `main.py --release-hold <id>`); a failed run does not clear
   it, and a low-space failure says it is in force.
   Every run appends one line to `logs/<job id>.jsonl` in the
   app-data folder (the newest 200 are kept; its `trigger` says how it started: `manual` for the
   Run button, `scheduled` for a calendar task, `catchup` for the sign-in catch-up); a test restore appends one line of its own
   (outcome `restore_test_passed`, `restore_test_failed` or `restore_test_skipped`, with counts
   and up to five relative names, never a path). Only one run of a job happens at a time (a lock file in the app-data folder); a
   second one, such as the scheduled task firing during a manual run, is refused and the
   headless path exits 4. Abandoned leftovers of failed runs older than 7 days are removed at
   the start of the next run, except the most recent one, which is kept for inspection.
6. The headless entry points and their exit codes:

   | Command | Exit codes |
   | --- | --- |
   | `main.py --run-backup-job <id>` | 0 ok, 1 failed, 2 no such job, 3 jobs file damaged, 4 already running |
   | `main.py --precheck-job <id>` | 0 nothing to fix, 5 any problem found (even files that would only be skipped), 2 no such job, 3 jobs file damaged |
   | `main.py --release-hold <id>` | 0 released or nothing to release, 1 could not be saved, 2 no such job, 3 jobs file damaged, 4 job is running |
   | `main.py --test-restore <id>` | 0 passed, 5 a sampled file did not match, 6 cannot be tested, 2 no such job, 3 jobs file damaged, 4 job is running |
   | `main.py --catch-up` | 0 nothing was due, or everything was caught up or skipped, 1 at least one catch-up backup failed, 3 jobs file damaged, 4 another catch-up is already running (2 is not used; extra arguments print the usage and exit 2) |

   A job's first unattended run, if it was never checked, is pre-checked once it holds the
   job's lock; the check only warns and never stops the run.

<details>
<summary><b>Why this approach, and what was rejected</b></summary>

| Decision | Alternative considered | Why the choice was made |
| --- | --- | --- |
| Desktop GUI (PySide6/Qt) | A local web app (Flask + JS) | Reads and writes local files directly with no browser file-access restrictions |
| PyInstaller `--onefile` | Nuitka onefile | Measured 2026-09-08 on a real build: PyInstaller came in at 47 MB / 2.9s cold start against Nuitka's 80 MB / 3.1s, plus a more fragile toolchain (an auto-downloaded MinGW compiler, one outright build failure). Worse on every axis measured |
| Per-operation `QThread` workers | Running backup work on the UI thread | Keeps the window responsive during a large batch and gives real progress bars instead of a frozen UI |
| Backup jobs as a JSON file in the OS app-data directory | A bundled SQLite database, or jobs inside the repo | No database dependency for a handful of records, and survives an app reinstall since it lives outside the repo |

</details>

<details>
<summary><b>Data model</b></summary>

One JSON file (`backup_jobs.json`) holding a list of jobs, in the shape
`utils/backup_utils.new_job()` creates:

```json
[
  {
    "id": "d6ffa43b",
    "name": "Documents nightly",
    "source": "C:\\Users\\me\\Documents",
    "target": "E:\\Backups",
    "schedule": "daily",
    "at": "20:00",
    "retention": 5,
    "target_volume": "1754806083",
    "verify": "full",
    "last_run": "2026-11-02T20:00:04",
    "last_result": "ok",
    "last_skipped": 0,
    "last_skipped_sample": [],
    "last_changed": 0,
    "last_changed_sample": [],
    "last_links": 0,
    "last_links_sample": [],
    "last_pruning_held": false,
    "last_baseline_files": 0,
    "last_files": 1204
  }
]
```

| Field | Type | Notes |
| --- | --- | --- |
| `id` | string | Eight hex characters; versions live under `<target>/<id>/`, so renaming a job never orphans its history |
| `schedule` | string | `manual`, `daily` or `weekly` |
| `at` | string | 24-hour run time, `HH:MM` |
| `retention` | int | Versions to keep; older ones are deleted after a run |
| `target_volume` | string | The target drive's volume id, recorded on save or first run; a run onto a different drive is refused |
| `verify` | string | `full` (default: re-read every copied file), `quick` (all sizes, a sample of hashes) or `off`; a missing or unknown value runs as `full` |
| `last_result` | string | The last run's real outcome: `ok`, `ok_skipped`, `ok_changed`, `ok_links` or `ok_pruning_held` (all successes; a run that left several things behind stores the highest-ranked one: pruning held, then skipped, changed, shortcuts), `cancelled` (a run the person stopped, by closing the app mid-run or through the abort the Backup tab's worker raises: not a success and not a failure, and it writes no version; a job saved by an older build holds `failed: Backup cancelled` for the same thing and is displayed as Cancelled without its file being rewritten), `failed: <message>`, or `interrupted: started <time> and never finished` (a run that began and was killed or crashed before it recorded a result; `last_run` is then when it began). The word is the headline; `last_skipped`, `last_changed`, `last_links` and `last_pruning_held` below carry every count and name. Jobs saved by older builds hold a plain `ok` beside those fields and display the same |
| `last_cause` | string | Why the last run failed, as the engine's own code (`no_space`, `target_unavailable`, `path_too_long`, `file_too_large`, `no_permission`, `target_write_failed`, `source_unavailable`, `source_incomplete`); `""` after an ok or a cancelled run, and for a failure that had no code. Only a failed run stores one; saving the job form never touches it. `target_unavailable` (the backup drive was not connected) is what makes the job's protection status read "Waiting for drive". A job from an older build has no such field: a stored message that is exactly the engine's own "drive not connected" sentence is read the same way, and nothing else is guessed |
| `running` | object | Present only while a run is under way, or after one died: `{since, pid, start_time, stamp, token}`, written just before copying and removed when the run records its outcome. A marker whose process is gone is shown as "Interrupted" and recorded as `interrupted` in `last_result` and the run log. Do not edit it by hand |
| `last_skipped`, `last_skipped_sample` | int, list | Files the last run could not read, and up to five of their names; 0 and empty after a clean, a failed or a cancelled run |
| `last_changed`, `last_changed_sample` | int, list | Files the last run kept although they were still changing while they were copied (marked `"changed": true` in the checksum list), and up to five of their paths from the source root; 0 and empty after a clean, a failed or a cancelled run |
| `last_links`, `last_links_sample` | int, list | Shortcuts (symbolic links and junctions) the last run did not follow, so what they point to is not in its version, and up to five of their paths from the source root (never the place they point to); 0 and empty after a run with none, a failed run or a cancelled one |
| `last_pruning_held`, `last_baseline_files`, `last_files` | bool, int, int | Whether the last successful run kept a larger older version aside, that version's file count, and how many files it copied; a failed or cancelled run leaves all three unchanged |
| `last_finished_utc` | string | When the last successful run finished, in UTC (`2026-10-25T01:45:12Z`), the same value as the end of its checksum list; absent until a job has a successful run made by a version that records it, and a failed or cancelled run leaves it unchanged |
| `last_precheck` | object | The last pre-check's summary: `{time, ok, aborted, fs, scanned, problems, blocking, counts, sample}` (counts by kind, up to five paths from the source root). Absent until a job is first checked |
| `last_restore_test` | object | The newest test restore's result: `{time, version, status, sampled, checked, failed, failed_sample, reason}`. `status` is `passed`, `failed` or `cannot_test` (a test that found the job busy or was cancelled is not stored); `failed_sample` holds up to five relative paths and `reason` says why a version could not be tested. Absent until a job's first test; a value that does not read as this shape is treated as absent. Written only by a test, never by saving the job form or recording a run |
| `hold_released` | object | Present after the owner released a pruning hold: `{stamp, files, level, since, time}`, the version let go and its file count, the source's file count then, and the newest version at that moment. Versions older than `since` no longer count as the larger backup to compare with |

The file is replaced atomically on every save, and the previous good copy is kept as
`backup_jobs.json.bak`. A damaged file is reported as damaged, never read as "no jobs"; the
Backup screen offers to restore the `.bak`, and the headless `--run-backup-job` path exits 3.
A jobs file written by an older version (without the skipped, changed and hold fields) reads
as "nothing skipped, nothing changed, nothing held".

</details>

<details>
<summary><b>Project structure</b></summary>

```
utility-tool/
├── main.py               app entry point; window shell, sidebar, tab wiring, headless --run-backup-job / --precheck-job / --release-hold / --test-restore paths
├── requirements.txt      pinned dependencies (PySide6, pytest)
├── LICENSE                MIT
├── assets/
│   ├── icon.png           window/taskbar app mark
│   ├── fonts/             Manrope + Geist Mono (SIL OFL 1.1) + OFL texts
│   └── icons/             Lucide SVG subset (ISC) + LICENSE
├── styles/
│   ├── tokens.py          Colour, type scale, spacing, motion - the one source
│   └── theme.qss.tmpl     Stylesheet template, built from tokens.py per theme
├── tabs/                  one QWidget per sidebar page
│   ├── home_tab.py         entry card to Backup + recent activity
│   ├── backup_tab.py       backup jobs table, Restore table, job dialog, worker thread
│   └── settings_tab.py     appearance (theme) and about
├── widgets/               reusable Qt widgets shared across tabs
│   ├── attention_banner.py the banner across the top of the window: what needs attention, and Back up now
│   ├── common.py           page header, card, ConfirmDialog, EmptyState
│   ├── icons.py            SVG -> QIcon, recoloured per theme
│   └── motion.py           the one fade, reduced-motion aware
├── utils/                 pure logic, no Qt imports
│   ├── backup_utils.py     facade: re-exports the backup modules below under one import
│   ├── jobs_store.py       jobs file, its .bak and lock, job CRUD, record_run
│   ├── versions.py         version names, manifests, prune, sweep of leftovers, restore
│   ├── copying.py          tree walk, hashing copy, copy_tree and its failure types
│   ├── verify.py           full and quick checks of a finished copy
│   ├── preflight.py        pre-run checks (source, target, same drive, space)
│   ├── precheck.py         read-only check of every file the target cannot hold
│   ├── restore_test.py     test restore: restore a random sample to a temp folder, re-read it, compare with the manifest
│   ├── runner.py           run_job and changes-since
│   ├── runlog.py           per-job run log, one JSON line per run, newest 200 kept
│   ├── attention.py        which backups the window's banner is for (Failed, Interrupted, Overdue) and its words, read from status.py
│   ├── catchup.py          which overdue scheduled jobs the sign-in catch-up runs, and how it walks them
│   ├── notify.py           the Windows notification a failed or leaky scheduled run raises (PowerShell toast; text passed in the environment, never in the script)
│   ├── status.py           one protection status per job (Protected, Overdue, Failed, ...), the schedule's "due" rule, plain-language durations
│   ├── scheduler.py        Windows Task Scheduler and macOS launchd registration
│   ├── activity.py         short log of recent runs shown on Home
│   ├── fs_utils.py         app-data path, symlink/junction test, byte formatting
│   ├── locks.py            cross-process lock files: one run per job, one writer of the jobs file
│   └── migrate.py          one-time copy of data, tasks and settings from the UtilityTool name
└── tests/                 pytest suite over utils/ and styles/ (Qt-free layer only, see Testing)
    ├── conftest.py         keeps every test's jobs file, locks and run logs out of the real app-data folder (APPDATA on Windows, HOME and XDG_CONFIG_HOME elsewhere, asserted at session start); switches the automatic test restore off except in test_restore_test.py; switches desktop notifications off for the whole session (`SAFEKEEP_NO_NOTIFY`, inherited by child processes) and makes the one place that would launch PowerShell fail any test that reaches it; fails any test that reaches the real `schtasks` or `launchctl` (the scheduler's one process call is a guard); clears read-only marks under the temp folder when the session ends
    ├── helpers.py          clears or reads the read-only mark on files inside finished versions; the app-data folder a headless child process uses
    ├── test_backup_utils.py
    ├── test_activity.py
    ├── test_cancelled_outcome.py
    ├── test_attention.py       which states raise the banner (failed, interrupted, overdue; not waiting for drive, never run, cancelled, not verified), its one-, two-, three- and many-job words, no disk read, junk
    ├── test_catchup.py         the sign-in catch-up: exactly the overdue scheduled jobs are selected, each runs through run_job and is recorded with trigger `catchup`, a busy job or missing drive is skipped, exit codes, the one-at-a-time lock, one real `main.py --catch-up` process
    ├── test_catchup_task.py    the logon task definition (trigger, user, delay, principal, settings, action, golden XML), sync_catchup_task on Windows/macOS/Linux with schtasks and launchctl stubbed
    ├── test_changed_during_copy.py
    ├── test_clock_change.py
    ├── test_close_midrun.py
    ├── close_midrun_child.py   not a test: the real app, closed mid-run, as a child process of test_close_midrun.py
    ├── test_edit_keeps_run_state.py
    ├── test_empty_job_list.py
    ├── test_fs_utils.py
    ├── test_interrupted_run.py
    ├── test_jobs_file.py
    ├── test_links_not_followed.py
    ├── test_lock_start_time.py
    ├── test_locks.py
    ├── test_long_paths.py
    ├── test_migrate.py
    ├── test_precheck.py
    ├── test_preflight.py
    ├── test_protection_column.py   the Backup page's protection chip: placement, style, reason on hover, re-judged at the tab's clock
    ├── test_ui_jobs_width.py       the jobs table fits the 940x620 minimum window, both themes
    ├── test_read_only_versions.py
    ├── test_release_hold.py
    ├── test_restore_candidates.py
    ├── test_restore_check.py
    ├── test_restore_new_folder.py
    ├── test_restore_test.py
    ├── test_retry_skipped.py
    ├── test_review_gate_batch2.py
    ├── test_runlog.py
    ├── test_sanity_guard.py
    ├── test_skipped_status.py
    ├── test_source_vanishes.py
    ├── test_status.py          every protection state, precedence row and boundary from fixed jobs and a fixed `now`; `last_cause` stored and cleared
    ├── test_notify.py          what raises a notification and what does not (failed, interrupted, skipped files; not ok, cancelled, drive missing, busy, manual), the cap of three per catch-up, a broken notifier changes no exit code or output, the command line is constant and hostile text lives only in the environment, the PowerShell script parses and its XML builder neutralises hostile text (Windows), macOS argv, no real notification ever
    ├── test_stored_outcome_word.py
    ├── test_sweep.py
    ├── test_target_failures.py
    ├── test_task_xml.py        the Windows task definition (battery, missed-start, trigger, action, escaping, golden XML) and register_task, with schtasks stubbed
    ├── test_tokens.py
    ├── test_ui_attention.py    the real window's banner: shown for a failed, interrupted or overdue job and not for the others, on every page, no dismiss control, clears by itself, Back up now (one job, several one after another, waits while busy), keyboard, themes, wrapping at 940 px
    ├── test_ui_catchup.py      the real Backup page keeps the catch-up task in step with the job list (add, edit to manual, delete) through the harness's scheduler recorder
    ├── test_ui_smoke.py
    ├── ui_harness.py           not a test: the isolation fixture the UI smoke test (and later UI tests) boot the real app with
    ├── test_utc_order.py
    ├── test_verify.py
    └── test_verify_modes.py
```

| Path | Role |
| --- | --- |
| `main.py` | Composes the window, sidebar and tabs; registers the bundled fonts, then loads the QSS theme |
| `assets/` | App icon, the bundled Manrope + Geist Mono typefaces and the Lucide icon set. The app makes no network calls, so the UI font ships as `.ttf` files and is registered by `load_fonts()` before the stylesheet is applied. Naming a font in the QSS without a file here silently falls back to a system face. Not yet included in a PyInstaller `--onefile` build; see [If it does not work](#if-it-does-not-work) |
| `tabs/` | UI for each sidebar page, one file per tab |
| `widgets/` | Shared Qt widgets (dialogs, empty states, icons) reused across tabs |
| `utils/` | Framework-free helpers the tabs call into; safe to unit test in isolation |
| `styles/theme.qss` | The only styling, apart from card drop shadows (`apply_card_shadows` in `main.py`, since QSS has no `box-shadow`) and a few label-level inline styles |

</details>

---

## Testing

```bash
pytest tests/
```

Covers mainly the Qt-free layer (`utils/backup_utils.py` and the modules it re-exports, `utils/precheck.py`, `utils/restore_test.py`, `utils/runlog.py`, `utils/status.py`, `utils/locks.py`, `utils/activity.py`,
`utils/fs_utils.py`, `utils/migrate.py` and the design tokens in `styles/tokens.py`), using real `tmp_path` files;
the scheduler, free space and volume identity are injected rather than touched. Every test
passes; a full run takes several minutes (about six on a Windows desktop), since several tests wait a second for a distinct version stamp and some start real processes. Many tests drive the real Backup screen offscreen (its pre-check, release, interrupted-run, restore and close-mid-run paths), but how the screens look and lay out stays manually
verified, per the [Verify](#4-verify) and [If it does not work](#if-it-does-not-work) steps
above. `tests/test_ui_smoke.py` is the headless UI smoke test: it boots the whole app through `main.main()` on Qt's `offscreen` platform and drives it from the real event loop (the sidebar, adding and running a job on the real worker thread to a verified version, the damaged-jobs-file notice with Add disabled, both themes), on top of `tests/ui_harness.py`, the isolation fixture that future UI tests should use: every `QSettings` becomes a temp ini file, the OS scheduler is a recorder that refuses any task the test did not create, and the test fails if the real app-data folders or `HKCU\Software\TechCabana` changed. It skips itself where Qt has no `offscreen` platform plugin.

**Continuous integration.** `.github/workflows/tests.yml` runs `python -m pytest tests/ -q` on
`windows-latest` and `macos-latest`, each on Python 3.10 and 3.12, for every push to `main` and
every pull request. Python 3.9 is not in the matrix: the pinned `pytest==9.1.1` needs 3.10 or
newer, and `PySide6==6.7.2` needs older than 3.13. A macOS job is a real check, not an advisory one: a red macOS job means a
real macOS problem (the macOS scheduling and drive-identity code has had no real Mac to run on
until now). A macOS failure that is understood but not yet fixed is marked on the single test
with `@pytest.mark.xfail(sys.platform == "darwin", reason="...", strict=False)`, so the reason
stays in the code; it is never hidden by allowing a whole job to fail.

---

## Contributing & Licence

### Contributing

Issues and pull requests are welcome. Open an issue before starting anything large, so the
approach can be agreed first. Commits follow
[Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/), and work lands on
`main` through a pull request.

### Licence

Released under the MIT licence. The full text is in [LICENSE](LICENSE), and it covers the
code in this repository only.

### Credits and third-party terms

- UI built on [PySide6](https://doc.qt.io/qtforpython-6/), LGPLv3 licensed (Qt for Python).
- UI typeface is [Manrope](https://github.com/sharanda/manrope), copyright 2018 The Manrope Project Authors, and the data typeface is [Geist Mono](https://vercel.com/font), copyright 2024 The Geist Project Authors,
  used under the SIL Open Font License 1.1. The font files are redistributed in
  `assets/fonts/` with the licence text at
  [`assets/fonts/OFL.txt`](assets/fonts/OFL.txt); the MIT licence above does not cover them.

---

<div align="center">

<sub>Built and maintained by <a href="https://github.com/TechCabana">TechCabana</a></sub>

</div>
