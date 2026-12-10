# utils/attention.py
"""Failures are loud, part 2 (card QEKju5pw): which backups the app should put a
banner up for, and what the banner says. Qt-free; the widget is
`widgets/attention_banner.py`, the wiring is `main.MainWindow`.

The rule is `utils/status.py`'s, never a second one. A backup needs the banner
when its status is `failed` (which includes an interrupted run) or `overdue`:

    | Status                                              | Banner |
    |-----------------------------------------------------|--------|
    | failed (any cause but a missing drive), interrupted | yes    |
    | overdue                                             | yes    |
    | waiting_for_drive, inside interval + grace          | no: an unplugged removable drive is |
    |                                                     | normal for a while                  |
    | waiting_for_drive, past interval + grace            | yes, as "Overdue by ..., drive not  |
    |                                                     | connected" (amber)                  |
    | not_verified, never_run, protected, running         | no: not a failure, nothing late     |
    | cancelled (the person stopped it)                   | no: it is not an input to status    |

A missing drive is quiet only while it is not yet late. `status.job_status` keeps
the state `waiting_for_drive` however long the drive stays away (precedence row c
comes before the overdue row g), but sets `overdue_by` once the last good backup is
past interval + grace; that is what puts it here. Without it a drive left unplugged
for a month would show nothing anywhere but an amber chip (review gate, batch 8).

`not_verified` is left out on purpose: the card lists Failed, Interrupted and
Overdue, a job nobody has verified still has a backup, and a banner nobody can
clear by anything but running a verified backup would nag a job set to
verification "off" for ever. It stays in the Backup page's Protection column.

`versions` for the status judgement comes from the caller (the Backup tab's
cache, filled by its worker). This module never reads a job's target: with no
cached list a job is judged from its own record, exactly as the Backup page does
before its worker reports. Consequence: until the Backup page has loaded once, a
job from a build older than `last_finished_utc` may read as having no good
backup (never run) and so does not show here; every job run since then is
judged exactly.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional

from utils.status import (FAILED, OVERDUE, WAITING_FOR_DRIVE, Status, human_duration,
                          job_status)

ATTENTION_STATES = (FAILED, OVERDUE)
NAMES_SHOWN = 3        # job names a multi-job banner spells out
NAME_MAX = 60


@dataclass(frozen=True)
class Item:
    """One backup that needs the banner."""
    job_id: str
    name: str
    status: Status
    label: str          # "Failed", "Interrupted" or "Overdue by 4 days"


@dataclass(frozen=True)
class Banner:
    """What to show: one plain line, a line per backup for the tooltip and the
    accessible description, and the worst severity ("error" or "warn")."""
    text: str
    details: List[str]
    severity: str


def _name(job: Dict) -> str:
    """A job's name as one capped line, else its id, else "(unnamed)"."""
    name = " ".join(str(job.get("name") or job.get("id") or "(unnamed)").split())
    return name if len(name) <= NAME_MAX else name[:NAME_MAX - 3].rstrip() + "..."


def _label(state: Status) -> str:
    """The short word for a backup in a list: Failed, Interrupted, or how late."""
    if state.state in (OVERDUE, WAITING_FOR_DRIVE):
        late = f"Overdue by {human_duration(state.overdue_by) if state.overdue_by else 'a while'}"
        return late if state.state == OVERDUE else f"{late}, drive not connected"
    return "Interrupted" if state.cause == "interrupted" else state.label


def needs_banner(state: Status) -> bool:
    """Whether `state` puts the banner up: failed, interrupted or overdue -- and a
    missing drive once its backup is overdue (see the module docstring)."""
    return (state.state in ATTENTION_STATES
            or (state.state == WAITING_FOR_DRIVE and state.overdue_by is not None))


def attention_items(jobs, now: datetime,
                    versions_for: Optional[Callable[[str], list]] = None) -> List[Item]:
    """The jobs among `jobs` that need the banner at `now`, failures first and
    each group in the jobs file's own order. Never raises: a job that is not a
    dict, has no id, or whose fields are junk is left out rather than hiding the
    rest."""
    found = []
    for job in jobs if isinstance(jobs, (list, tuple)) else []:
        if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not job["id"]:
            continue
        try:
            listed = versions_for(job["id"]) if versions_for else []
            state = job_status(job, now, versions=listed)
        except Exception:
            continue
        if needs_banner(state):
            found.append(Item(job["id"], _name(job), state, _label(state)))
    return sorted(found, key=lambda item: item.status.state != FAILED)


def banner_for(items: List[Item]) -> Optional[Banner]:
    """The banner for `items`, or None when there is nothing to say.

    One backup: "<name> needs attention: <the status's own reason>". Several:
    "3 backups need attention: A (Failed), B (Overdue by 4 days), and C (Failed)",
    naming at most `NAMES_SHOWN` and ending "and N more" past that. The tooltip
    and the accessible description carry every backup's reason.
    """
    if not items:
        return None
    severity = "error" if any(item.status.state == FAILED for item in items) else "warn"
    details = [f"{item.name}: {item.status.reason}" for item in items]
    if len(items) == 1:
        return Banner(f"{items[0].name} needs attention: {items[0].status.reason}", details, severity)
    named = [f"{item.name} ({item.label})" for item in items[:NAMES_SHOWN]]
    rest = len(items) - len(named)
    if rest > 0:
        listing = ", ".join(named) + f", and {rest} more"
    elif len(named) == 2:
        listing = " and ".join(named)
    else:
        listing = ", ".join(named[:-1]) + f", and {named[-1]}"
    return Banner(f"{len(items)} backups need attention: {listing}", details, severity)
