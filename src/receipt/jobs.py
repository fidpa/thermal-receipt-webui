#!/usr/bin/env python3
# Copyright (c) 2026 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/thermal-receipt-webui
"""Jobs, a paper budget and duplicate detection for automated senders.

A person at the browser sees the paper and hears the printer. A program sees
nothing: it retries when an answer fails to arrive, and a wave of alerts prints
for as long as events keep coming. This module holds the line, with three
things in one file:

* **Key** - whoever sends a receipt with a ``key`` gets the same answer on a
  retry and no second sheet. Without a key there is no lock, otherwise a person
  could never print a second copy.
* **Job** - whoever announces a large job gets a contingent of its own and a
  counter to resume from after an interruption.
* **Budget** - measured in centimetres of paper, because that is the resource.
  An 80 m roll holds 8,000 of them.

Nothing is charged before the print. A receipt that never reached the printer
consumes no budget.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any

FILENAME = "jobs.json"
STATE_VERSION = 1

# --- Budget -----------------------------------------------------------------
# The reference is the 80 m roll with its 8,000 cm. Pick your own numbers; these
# suit a device that also prints a daily weather receipt.
# There is deliberately no bound on a single job: one that is sized to just let
# the largest expected job through is a bound that fires the first time an
# estimate is off. The daily cap below is the bound; a job's declared cm is
# information, and binds nothing.
# All announced jobs of one day together. A whole roll: this bound is not meant
# to bother anyone, only to catch the one fault nothing else here would - a
# sender that opens fresh job identifiers in a loop. Without it, announced
# printing would have no ceiling at all.
JOB_DAY_LIMIT_CM = 8000.0
# Whoever announces nothing is in the free contingent; it applies per source IP.
# A daily bound sat next to this one until 19.09.2026 and was dropped: it only
# caught a slow drip that the hourly bound already keeps to a level nobody
# reaches in practice.
FREE_HOUR_LIMIT_CM = 300.0
# How long a job stays resumable and a key counts as spent. Longer is not
# needed: a book is printed within a day.
RETENTION_SECONDS = 7 * 24 * 3600
# Consumption events for the sliding windows. 25 h covers the calendar day at
# any hour of it.
EVENT_RETENTION_SECONDS = 25 * 3600
HOUR_SECONDS = 3600.0

# A 200 means "bytes handed over", not "on the paper": the printer buffers. A
# sheet counts as confirmed only once the printer has reported healthy again,
# and no sooner than this many seconds after the send, because before that it
# has not worked through the buffer.
CONFIRM_DELAY_SECONDS = 3.0
# The wait grows with the sheet: a fixed value would confirm a long receipt that
# is still running. The TM-T20IV datasheet says 200 mm/s, and a dense receipt ran
# at 230 mm/s (measured 2026-12-24); half the datasheet value is the reserve.
CONFIRM_SPEED_CM_PER_SECOND = 10.0
# What every sheet costs on top, however short: half a second to spin up and half
# a second for the cut (measured on the same day). In a stack of short receipts
# that is most of the time.
CONFIRM_SHEET_SECONDS = 1.0

# What the ledger knows about a sheet of a job that confirmed_seq does not cover
# yet. SENT: its bytes went out. OUT: the printer reported healthy after the time
# it needed. DOUBTFUL: a fault came first, so only a reprint can settle it.
SENT = "sent"
OUT = "out"
DOUBTFUL = "doubtful"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Refusal:
    """Why a receipt does not fit the contingent."""

    code: str
    scope: str
    used_cm: float
    limit_cm: float
    needed_cm: float
    retry_after_seconds: int | None
    message: str

    def as_dict(self) -> dict[str, Any]:
        """Return the refusal as a JSON-friendly object.

        Returns:
            An object for the 'budget' field of the response.
        """
        return {
            "scope": self.scope,
            "used_cm": round(self.used_cm, 1),
            "limit_cm": self.limit_cm,
            "needed_cm": round(self.needed_cm, 1),
            "retry_after_seconds": self.retry_after_seconds,
        }


class LedgerUnavailableError(RuntimeError):
    """The ledger exists but cannot be read, or what it holds is damaged.

    Treating it as empty would forget every key and every charge, and the next
    save would overwrite it: a retry under a known key would print a second
    sheet. Nothing that relies on the ledger may proceed until it is readable.
    """


def _is_event(value: Any) -> bool:
    """Whether a value is a consumption event, [Unix time, centimetres]."""
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(isinstance(part, int | float) and not isinstance(part, bool) for part in value)
    )


def _is_sheet(value: Any) -> bool:
    """Whether a value is an open sheet of a job, as commit() writes it."""
    return (
        isinstance(value, dict)
        and value.get("state") in (SENT, OUT, DOUBTFUL)
        and isinstance(value.get("due"), int | float)
        and isinstance(value.get("seq"), int | None)
    )


def _empty_state() -> dict[str, Any]:
    """Return the initial state, before anything was ever printed.

    'queue' holds what the printer may still have in its buffer, whoever sent it,
    as [Unix time its last line is printed, centimetres]. 'stalled' is the time
    of the last fault as long as nothing healthy was seen since.
    """
    return {
        "version": STATE_VERSION,
        "jobs": {},
        "keys": {},
        "free": {},
        "job_events": [],
        "queue": [],
        "stalled": None,
    }


def _seconds_to_midnight(now: float) -> int:
    """Report how much longer the daily window runs.

    Args:
        now: Point in time as Unix time.

    Returns:
        Seconds until local midnight, at least 1.
    """
    # Count to the next midnight rather than 86,400 seconds from the last one:
    # on the changeover days the local day is 23 or 25 hours long, and replace()
    # attaches the offset of the current moment.
    moment = datetime.fromtimestamp(now).astimezone()
    tomorrow = datetime.combine(moment.date() + timedelta(days=1), dt_time.min).astimezone()
    return max(1, int(tomorrow.timestamp() - now))


def _raised(confirmed: int | None, last: int | None) -> int | None:
    """Lift the high-water mark, never lower it.

    A reprint sets last_seq back to a smaller number. Without this guard the
    next confirmed sheet would claim less had been printed than was already
    confirmed.

    Args:
        confirmed: The high-water mark so far.
        last: Number of the sheet that was sent last.

    Returns:
        The new high-water mark.
    """
    if last is None:
        return confirmed
    if confirmed is None:
        return last
    return max(confirmed, last)


def _print_seconds(length_cm: float) -> float:
    """Return how long the printer is busy with one sheet."""
    return CONFIRM_SHEET_SECONDS + length_cm / CONFIRM_SPEED_CM_PER_SECOND


def confirm_delay(length_cm: float) -> float:
    """Return how long a sheet needs to leave a printer that has nothing else to do.

    Args:
        length_cm: Paper length of the sheet.

    Returns:
        Seconds to wait before a healthy status report confirms it.
    """
    return max(CONFIRM_DELAY_SECONDS, _print_seconds(length_cm))


def _enqueue(queue: list[list[float]], length_cm: float, now: float) -> float:
    """Append a sheet to the printer's backlog.

    A sheet cannot start before the ones sent earlier are through. Counting only
    its own length would confirm a short sheet, and with it a long one in front
    of it, while the long one is still running.

    Args:
        queue: The backlog; extended in place.
        length_cm: Paper length of the sheet.
        now: Point in time the sheet was sent, as Unix time.

    Returns:
        The Unix time by which the sheet must have left the printer.
    """
    start = max(now, queue[-1][0]) if queue else now
    end = start + _print_seconds(length_cm)
    queue.append([end, length_cm])
    return max(end, now + CONFIRM_DELAY_SECONDS)


def _resume(state: dict[str, Any], now: float) -> None:
    """Restart the backlog after a fault.

    The printer stood still, and once it has paper again it may first print the
    rest of its buffer. Whatever is sent next waits behind that.
    """
    waiting = state["queue"]
    state["queue"] = []
    for _, length_cm in waiting:
        _enqueue(state["queue"], length_cm, now)
    state["stalled"] = None


def _note_healthy(state: dict[str, Any], now: float) -> bool:
    """Settle every sheet that must have left the printer by now.

    Args:
        state: The ledger; changed in place.
        now: Point in time the printer was asked, as Unix time.

    Returns:
        True when anything changed.
    """
    changed = False
    if state["stalled"] is not None:
        if now < state["stalled"]:
            # An answer from before the fault says nothing about the time after.
            return False
        _resume(state, now)
        changed = True

    waiting = [entry for entry in state["queue"] if entry[0] > now - CONFIRM_DELAY_SECONDS]
    if len(waiting) != len(state["queue"]):
        state["queue"] = waiting
        changed = True

    for job in state["jobs"].values():
        ripe = [sheet for sheet in job["open"] if sheet["state"] == SENT and sheet["due"] <= now]
        if not ripe:
            continue
        for sheet in ripe:
            sheet["state"] = OUT
        _settle(job)
        job["updated_ts"] = max(job["updated_ts"], now)
        changed = True
    return changed


def _note_fault(state: dict[str, Any], now: float) -> None:
    """Cast doubt on every sheet that is not provably out, whoever sent it.

    Args:
        state: The ledger; changed in place.
        now: Point in time the fault was seen, as Unix time.
    """
    state["stalled"] = now if state["stalled"] is None else max(state["stalled"], now)
    for job in state["jobs"].values():
        caught = [sheet for sheet in job["open"] if sheet["state"] == SENT]
        if not caught:
            continue
        for sheet in caught:
            sheet["state"] = DOUBTFUL
        _settle(job)
        job["updated_ts"] = max(job["updated_ts"], now)


def _settle(job: dict[str, Any]) -> None:
    """Derive 'interrupted' and 'confirmed_seq' from the open sheets.

    confirmed_seq says "everything up to here", so it stops in front of the first
    sheet still on its way, and does not move at all while one is doubtful.
    """
    job["interrupted"] = any(sheet["state"] == DOUBTFUL for sheet in job["open"])
    if job["interrupted"]:
        return
    first_pending = min(
        (
            sheet["seq"]
            for sheet in job["open"]
            if sheet["state"] == SENT and sheet["seq"] is not None
        ),
        default=None,
    )
    still_open = []
    for sheet in job["open"]:
        blocked = (
            sheet["seq"] is not None and first_pending is not None and sheet["seq"] > first_pending
        )
        if sheet["state"] == SENT or blocked:
            still_open.append(sheet)
        else:
            job["confirmed_seq"] = _raised(job["confirmed_seq"], sheet["seq"])
    job["open"] = still_open


def _open_sheets_of_0_1_2(
    job_id: str, job: dict[str, Any], keys: dict[str, Any]
) -> list[dict[str, Any]]:
    """Rebuild the open sheets of a job written by 0.1.2, which kept only the last one.

    Such a job knows its last sheet and whether a fault occurred. The sheets in
    front of the last one are found through their keys; one sent without a key
    left no trace.
    """
    if not job.get("printed_sheets"):
        return []
    confirmed = job.get("confirmed_seq")
    numbers = {
        entry["seq"]
        for entry in keys.values()
        if entry.get("job") == job_id and isinstance(entry.get("seq"), int)
    }
    numbers.add(job.get("last_seq"))
    return [
        {
            "seq": seq,
            "state": DOUBTFUL if job.get("interrupted") else SENT,
            "due": job.get("last_ts", 0.0) + confirm_delay(job.get("last_cm", 0.0)),
        }
        for seq in numbers
        if seq is None or confirmed is None or seq > confirmed
    ]


def is_doubtful(job: dict[str, Any] | None, seq: int | None) -> bool:
    """Whether a sheet of a job went out but was caught by a fault.

    Args:
        job: The job as Ledger.job() returns it, or None.
        seq: Number of the sheet; without one it cannot be told apart.

    Returns:
        True when only a reprint can settle the sheet.
    """
    if job is None or seq is None:
        return False
    return any(sheet["seq"] == seq and sheet["state"] == DOUBTFUL for sheet in job["open"])


def _sum_events(events: list[list[float]], *, since: float, day: date | None) -> float:
    """Add up consumption events inside a window.

    Args:
        events: List of [Unix time, centimetres].
        since: Count only events from this point in time on.
        day: When given, additionally only events of that calendar day.

    Returns:
        The centimetres inside the window.
    """
    total = 0.0
    for stamp, centimetres in events:
        if stamp < since:
            continue
        if day is not None and datetime.fromtimestamp(stamp).date() != day:
            continue
        total += centimetres
    return total


class Ledger:
    """The state of all jobs, keys and contingents in one file.

    Every operation reads the file, changes it and writes it back atomically -
    like the history and for the same reason: there should be exactly one truth
    on disk, even when somebody edits it by hand in between. The file is small;
    a book leaves about 40 entries behind.

    Only the service writes it. The command line does not touch it: it prints
    for a person who has the paper in front of them.
    """

    def __init__(self, path: Path) -> None:
        """Set up the ledger without touching the file.

        Args:
            path: Target file in JSON format.
        """
        self.path = path
        self._lock = threading.Lock()

    # --- Reading and writing ------------------------------------------------

    def _load(self, now: float) -> dict[str, Any]:
        """Read the state and drop whatever has expired."""
        try:
            raw = self.path.read_text(encoding="utf-8")
            state = json.loads(raw)
            if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
                raise ValueError(f"not a ledger of version {STATE_VERSION}")
            return self._prune(state, now)
        except FileNotFoundError:
            return _empty_state()
        except OSError as exc:
            logger.error("ledger %s not readable: %s", self.path, exc)
            raise LedgerUnavailableError(str(exc)) from exc
        except (AttributeError, TypeError, ValueError) as exc:
            # Bytes that are not UTF-8, no JSON, or JSON of another shape. The
            # file stays as it is, so whoever repairs it still has everything.
            logger.error(
                "ledger %s damaged, printing stops until it is repaired or removed: %s",
                self.path,
                exc,
            )
            raise LedgerUnavailableError(str(exc)) from exc

    @staticmethod
    def _prune(state: dict[str, Any], now: float) -> dict[str, Any]:
        """Remove old jobs, keys and consumption events."""
        keep_from = now - RETENTION_SECONDS
        events_from = now - EVENT_RETENTION_SECONDS

        # Entries of the wrong shape are dropped one by one rather than
        # discarding the whole state; a key without its checksum could not
        # answer a retry anyway.
        jobs = {
            key: value
            for key, value in state.get("jobs", {}).items()
            if isinstance(value, dict) and value.get("updated_ts", 0) >= keep_from
        }
        keys = {
            key: value
            for key, value in state.get("keys", {}).items()
            if isinstance(value, dict)
            and isinstance(value.get("sha"), str)
            and value.get("at_ts", 0) >= keep_from
        }
        free = {}
        for ip, events in state.get("free", {}).items():
            if not isinstance(events, list):
                continue
            kept = [event for event in events if _is_event(event) and event[0] >= events_from]
            if kept:
                free[ip] = kept
        job_events = [
            event
            for event in state.get("job_events", [])
            if _is_event(event) and event[0] >= events_from
        ]

        for job_id, job in jobs.items():
            if isinstance(job.get("open"), list):
                # A doubtful sheet stays as long as its job: dropping it would
                # let confirmed_seq step over it.
                job["open"] = [
                    sheet
                    for sheet in job["open"]
                    if _is_sheet(sheet)
                    and (sheet["state"] == DOUBTFUL or sheet["due"] >= keep_from)
                ]
            else:
                job["open"] = _open_sheets_of_0_1_2(job_id, job, keys)

        stalled = state.get("stalled")
        stalled = stalled if isinstance(stalled, int | float) else None
        # A printer that never answers a status query never clears its backlog.
        # While it stands still nothing is added, so nothing has to go either.
        queue = [
            entry
            for entry in state.get("queue", [])
            if _is_event(entry) and (stalled is not None or entry[0] >= events_from)
        ]

        return {
            "version": STATE_VERSION,
            "jobs": jobs,
            "keys": keys,
            "free": free,
            "job_events": job_events,
            "queue": queue,
            "stalled": stalled,
        }

    def _save(self, state: dict[str, Any]) -> bool:
        """Write the file atomically, so a crash cannot halve it.

        Returns:
            True when the state reached the disk. False means the key and the
            budget of this print are lost and the next attempt would print
            again. The caller has to make that visible.
        """
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # A text cut off inside an emoji leaves half a surrogate pair, the one
            # thing UTF-8 cannot encode. backslashreplace writes it as \ud83d,
            # which is its JSON escape, so it reads back unchanged and two
            # different keys stay different. Raising here would turn a receipt
            # that is already printed into a 500, and the retry into a second.
            temporary.write_text(
                json.dumps(state, ensure_ascii=False),
                encoding="utf-8",
                errors="backslashreplace",
            )
            os.replace(temporary, self.path)
        except OSError as exc:
            logger.error("ledger %s not writable: %s", self.path, exc)
            return False
        return True

    # --- Keys ---------------------------------------------------------------

    def recall(self, key: str) -> dict[str, Any] | None:
        """Look up what was already printed under this key.

        Args:
            key: The key from the request.

        Returns:
            The entry, or None when the key is new.
        """
        with self._lock:
            known: dict[str, Any] | None = self._load(time.time()).get("keys", {}).get(key)
        return known

    # --- Budget -------------------------------------------------------------

    def check(
        self,
        *,
        ip: str,
        job_id: str,
        length_cm: float,
        declared_cm: float | None,
        seq: int | None = None,
        now: float | None = None,
    ) -> Refusal | None:
        """Check whether a receipt of this length still fits the contingent.

        Args:
            ip: Source IP of the sender.
            job_id: Job identifier; empty means the free contingent.
            length_cm: Paper length of the receipt in centimetres.
            declared_cm: Declared total extent from the job announcement.
            seq: Number of the receipt inside the job; a closed job still takes
                the reprint of a sheet it has not confirmed.
            now: Point in time as Unix time; None takes the current one.

        Returns:
            The refusal, or None when the receipt fits.
        """
        moment = time.time() if now is None else now
        with self._lock:
            state = self._load(moment)
            if job_id:
                return self._check_job(state, job_id, seq, length_cm, moment)
            return self._check_free(state, ip, length_cm, moment)

    def _check_job(
        self,
        state: dict[str, Any],
        job_id: str,
        seq: int | None,
        length_cm: float,
        now: float,
    ) -> Refusal | None:
        """Check that the job is still open and the daily cap has room."""
        job = state["jobs"].get(job_id)
        # 'final' goes out with the last sheet, before anyone can know whether
        # that sheet reached the paper. Closed means no new sheets; one that is
        # still unconfirmed may be printed again.
        reprint = (
            job is not None
            and seq is not None
            and any(sheet["seq"] == seq for sheet in job["open"])
        )
        if job and job.get("done") and not reprint:
            return Refusal(
                code="job_done",
                scope="job",
                used_cm=job.get("printed_cm", 0.0),
                limit_cm=JOB_DAY_LIMIT_CM,
                needed_cm=length_cm,
                retry_after_seconds=None,
                message=f"Job {job_id} is closed.",
            )

        today = _sum_events(state["job_events"], since=0.0, day=datetime.fromtimestamp(now).date())
        if today + length_cm > JOB_DAY_LIMIT_CM:
            return Refusal(
                code="budget_exceeded",
                scope="day",
                used_cm=today,
                limit_cm=JOB_DAY_LIMIT_CM,
                needed_cm=length_cm,
                retry_after_seconds=_seconds_to_midnight(now),
                message=(
                    f"Announced jobs have used {today:.0f} of {JOB_DAY_LIMIT_CM:.0f} cm today."
                ),
            )
        return None

    def _check_free(
        self, state: dict[str, Any], ip: str, length_cm: float, now: float
    ) -> Refusal | None:
        """Check the free contingent of one source IP, per hour and per day."""
        events = state["free"].get(ip, [])
        hour = _sum_events(events, since=now - HOUR_SECONDS, day=None)
        if length_cm > FREE_HOUR_LIMIT_CM:
            # Longer than the whole contingent: a Retry-After would send the
            # sender into a loop that never ends.
            return Refusal(
                code="budget_exceeded",
                scope="hour",
                used_cm=hour,
                limit_cm=FREE_HOUR_LIMIT_CM,
                needed_cm=length_cm,
                retry_after_seconds=None,
                message=(
                    f"The receipt takes {length_cm:.0f} cm, more than the "
                    f"{FREE_HOUR_LIMIT_CM:.0f} cm of a whole hour; waiting will not help. "
                    "Split it, or announce a job, which has a contingent of its own."
                ),
            )
        if hour + length_cm > FREE_HOUR_LIMIT_CM:
            oldest = min((stamp for stamp, _ in events if stamp >= now - HOUR_SECONDS), default=now)
            return Refusal(
                code="budget_exceeded",
                scope="hour",
                used_cm=hour,
                limit_cm=FREE_HOUR_LIMIT_CM,
                needed_cm=length_cm,
                retry_after_seconds=max(1, int(oldest + HOUR_SECONDS - now)),
                message=(
                    f"{hour:.0f} of {FREE_HOUR_LIMIT_CM:.0f} cm of this hour are used. "
                    "An announced job has a contingent of its own."
                ),
            )

        return None

    # --- Charging -----------------------------------------------------------

    def commit(
        self,
        *,
        ip: str,
        job_id: str,
        seq: int | None,
        sheets: int | None,
        declared_cm: float | None,
        key: str,
        sha: str,
        length_cm: float,
        final: bool,
        printer_ready: bool,
        seen_at: float | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Charge a printed receipt and carry the job forward.

        Args:
            ip: Source IP of the sender.
            job_id: Job identifier; empty means the free contingent.
            seq: Number of the receipt inside the job.
            sheets: Declared number of receipts, read on announcement only.
            declared_cm: Declared total extent, read on announcement only.
            key: Idempotency key; empty means no lock.
            sha: Checksum of the printed byte stream.
            length_cm: Paper length of the receipt in centimetres.
            final: True closes the job.
            printer_ready: Whether the printer reported healthy before the send.
            seen_at: When the printer was asked for that, as Unix time; None
                takes the same moment as now.
            now: Point in time as Unix time; None takes the current one.

        Returns:
            The job state (None without a job) and whether the charge reached
            the disk.
        """
        moment = time.time() if now is None else now
        seen = moment if seen_at is None else seen_at
        stamp = datetime.fromtimestamp(moment).astimezone().isoformat(timespec="seconds")
        with self._lock:
            try:
                state = self._load(moment)
            except LedgerUnavailableError:
                # The paper is already out. Say so through `recorded` rather
                # than turning a printed receipt into an error.
                return None, False

            if printer_ready:
                # A healthy printer BEFORE this sheet confirms the ones before it
                # that had the time: it got through them without a fault.
                _note_healthy(state, seen)
            # Another request may have seen a fault while this sheet was going out.
            caught = state["stalled"] is not None and state["stalled"] > seen
            if state["stalled"] is not None and not caught:
                # No status to go by, but the printer took the sheet.
                _resume(state, moment)
            due = _enqueue(state["queue"], length_cm, moment)

            job: dict[str, Any] | None = None
            if job_id:
                job = state["jobs"].get(job_id)
                if job is None:
                    job = {
                        "id": job_id,
                        "created_at": stamp,
                        "sheets": sheets,
                        "declared_cm": declared_cm,
                        "printed_cm": 0.0,
                        "printed_sheets": 0,
                        "last_seq": None,
                        "confirmed_seq": None,
                        "interrupted": False,
                        "done": False,
                        "open": [],
                    }
                    state["jobs"][job_id] = job
                # A reprint settles the doubt about its own number and no other.
                # If the sender skips a doubtful sheet, the note stands and
                # confirmed_seq freezes: better a job that stays visibly
                # unconfirmed than a high-water mark that silently covers the
                # gap. A sheet without a number cannot be named by a reprint, so
                # the next print of the job has to do.
                job["open"] = [
                    sheet
                    for sheet in job["open"]
                    if sheet["seq"] != seq
                    and not (sheet["seq"] is None and sheet["state"] == DOUBTFUL)
                ]
                # Below the high-water mark there is nothing left to confirm.
                if seq is None or job["confirmed_seq"] is None or seq > job["confirmed_seq"]:
                    job["open"].append(
                        {"seq": seq, "state": DOUBTFUL if caught else SENT, "due": due}
                    )
                _settle(job)
                job["printed_cm"] += length_cm
                job["printed_sheets"] += 1
                job["last_seq"] = seq
                job["updated_ts"] = moment
                job["updated_at"] = stamp
                if final:
                    job["done"] = True
                state["job_events"].append([moment, length_cm])
            else:
                state["free"].setdefault(ip, []).append([moment, length_cm])

            if key:
                state["keys"][key] = {
                    "job": job_id or None,
                    "seq": seq,
                    "sha": sha,
                    "at": stamp,
                    "at_ts": moment,
                    "length_cm": round(length_cm, 1),
                }

            recorded = self._save(state)
            return (dict(job) if job else None), recorded

    # --- What the printer says ----------------------------------------------

    def fault(self, *, now: float | None = None) -> None:
        """Note that the printer has a fault.

        Out of paper, an open cover or an unreachable printer breaks the chain
        of evidence: the sheets sent last may be hanging out half printed, or not
        printed at all. That concerns every job with such a sheet, not only the
        one whose request ran into the fault. While the note stands, no healthy
        status report confirms anything of that job any more.

        A job with nothing open at the time of the fault - nothing printed yet,
        or the last sheet already confirmed - gets no note: the fault cannot
        have caught a sheet, and the receipt that failed was never charged.
        Without that exception a single 502 froze the confirmation for the rest
        of the job although nothing was in doubt.

        Args:
            now: Point in time as Unix time; None takes the current one.
        """
        moment = time.time() if now is None else now
        with self._lock:
            state = self._load(moment)
            _note_fault(state, moment)
            self._save(state)

    def healthy(self, *, now: float | None = None) -> None:
        """Note that the printer reports healthy.

        Args:
            now: Point in time it was asked, as Unix time; None takes the
                current one.
        """
        moment = time.time() if now is None else now
        with self._lock:
            state = self._load(moment)
            # Written on a real change only: otherwise mere polling would write
            # the file on every request.
            if _note_healthy(state, moment):
                self._save(state)

    # --- Job state ----------------------------------------------------------

    def job(
        self, job_id: str, *, printer_ready: bool | None = None, now: float | None = None
    ) -> dict[str, Any] | None:
        """Read a job and confirm what the printer allows to be confirmed.

        Args:
            job_id: Job identifier.
            printer_ready: Freshly read printer state. True lifts confirmed_seq
                over the sheets that had time to come out, False is a fault,
                None means nobody knows.
            now: Point in time as Unix time; None takes the current one.

        Returns:
            The job state, or None when there is no such job.
        """
        if printer_ready is True:
            self.healthy(now=now)
        elif printer_ready is False:
            self.fault(now=now)
        with self._lock:
            state = self._load(time.time() if now is None else now)
        job = state["jobs"].get(job_id)
        return None if job is None else dict(job)

    def budget(self, ip: str, *, now: float | None = None) -> dict[str, Any]:
        """Report how much paper the contingents still allow.

        So a sender can call off a large job before starting it, rather than
        hitting the daily cap at sheet 30 with half a stack in hand.

        Args:
            ip: Source IP the free contingent applies to.
            now: Point in time as Unix time; None takes the current one.

        Returns:
            Use and limits of both contingents, all in centimetres.
        """
        moment = time.time() if now is None else now
        today = datetime.fromtimestamp(moment).date()
        with self._lock:
            state = self._load(moment)
        events = state["free"].get(ip, [])
        hour = _sum_events(events, since=moment - HOUR_SECONDS, day=None)
        oldest = min((stamp for stamp, _ in events if stamp >= moment - HOUR_SECONDS), default=None)
        return {
            "free": {
                "hour": {
                    "used_cm": round(hour, 1),
                    "limit_cm": FREE_HOUR_LIMIT_CM,
                    # When the oldest event drops out of the sliding window;
                    # 0 while there is nothing in it.
                    "frees_in_seconds": (
                        max(0, int(oldest + HOUR_SECONDS - moment)) if oldest is not None else 0
                    ),
                },
            },
            "jobs": {
                "day": {
                    "used_cm": round(_sum_events(state["job_events"], since=0.0, day=today), 1),
                    "limit_cm": JOB_DAY_LIMIT_CM,
                },
            },
            "day_resets_in_seconds": _seconds_to_midnight(moment),
        }

    def keys_of(self, job_id: str) -> list[dict[str, Any]]:
        """Return all keys of one job, oldest first.

        Args:
            job_id: Job identifier.

        Returns:
            The key entries, each extended by its own 'key' field.
        """
        with self._lock:
            state = self._load(time.time())
        entries = [
            {"key": key, **value}
            for key, value in state.get("keys", {}).items()
            if value.get("job") == job_id
        ]
        return sorted(entries, key=lambda item: item.get("at_ts", 0.0))
