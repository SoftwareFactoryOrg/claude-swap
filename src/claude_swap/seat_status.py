"""Per-account seat status: does a team/enterprise member hold a seat?

An organization can remove a member's seat without touching their login: the
token keeps refreshing and the saved config keeps saying ``team_tier_1``, but
Claude Code refuses to run. The only live answer is ``organization.seat_tier``
on ``GET /api/oauth/profile`` — measured 2026-12-02: ``"unassigned"`` for a
member without a seat, a tier name (``"team_tier_1"``) for one with a seat,
``null`` for a personal plan that has no seat concept. The usage endpoint is
NOT a signal: it answers 403/429 for unseated and throttled slots alike.

This store keeps the last answer per slot in ``cache/seats.json``, separate
from the usage table so a seat check can never disturb usage polling state.
Each slot is asked at most once per ``SEAT_TTL_S`` (an attempt, successful or
not, starts the wait), which also keeps concurrent collectors from asking
twice. A failed check never erases the last known answer.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from claude_swap.locking import FileLock
from claude_swap.settings import atomic_write_json

SCHEMA_VERSION = 1

# One profile request per slot per ten minutes: a removed or restored seat
# shows up within that, and eleven slots cost about one request a minute.
SEAT_TTL_S = 600.0

SEAT_ASSIGNED = "assigned"
SEAT_UNASSIGNED = "unassigned"

Identity = tuple[str, str]  # (email, organization uuid)


def classify_seat_tier(seat_tier: object) -> str | None:
    """Map the profile's ``seat_tier`` to a status, or None when the account
    has no seat concept (personal plans report ``null``)."""
    if not isinstance(seat_tier, str) or not seat_tier.strip():
        return None
    if seat_tier.strip().lower() == SEAT_UNASSIGNED:
        return SEAT_UNASSIGNED
    return SEAT_ASSIGNED


@dataclass(frozen=True)
class SeatEntry:
    """Last known seat answer for one slot."""

    status: str | None  # SEAT_ASSIGNED | SEAT_UNASSIGNED | None (n/a or unknown)
    seat_tier: str | None = None
    organization_type: str | None = None
    checked_at: float | None = None  # last SUCCESSFUL check

    @property
    def unassigned(self) -> bool:
        return self.status == SEAT_UNASSIGNED


_EMPTY = SeatEntry(status=None)


class SeatStore:
    """File-backed seat table. Never holds its lock across network I/O."""

    def __init__(self, cache_dir: Path, clock: Callable[[], float] = time.time):
        self.cache_dir = cache_dir
        self.path = cache_dir / "seats.json"
        self.lock_path = cache_dir / ".seats.lock"
        self.clock = clock

    def _lock(self) -> FileLock:
        return FileLock(self.lock_path)

    def _read_rows(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("schemaVersion") != SCHEMA_VERSION:
            return {}
        rows = data.get("accounts")
        if not isinstance(rows, dict):
            return {}
        return {str(k): v for k, v in rows.items() if isinstance(v, dict)}

    def _write_rows(self, rows: dict[str, dict]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            self.path, {"schemaVersion": SCHEMA_VERSION, "accounts": rows}
        )

    @staticmethod
    def _matches(row: object, identity: Identity) -> bool:
        """A row answers only for the account it was measured on: a slot
        re-used by another login must not inherit the old seat answer."""
        if not isinstance(row, dict):
            return False
        email, org = identity
        return (
            str(row.get("email", "")).lower() == email.lower()
            and (row.get("organizationUuid") or "") == (org or "")
        )

    def entries(self, identities: dict[str, Identity]) -> dict[str, SeatEntry]:
        """Read model for the given slots. A pure file read."""
        rows = self._read_rows()
        out: dict[str, SeatEntry] = {}
        for num, identity in identities.items():
            row = rows.get(num)
            if not self._matches(row, identity):
                out[num] = _EMPTY
                continue
            tier = row.get("seatTier")
            org_type = row.get("organizationType")
            checked = row.get("checkedAt")
            out[num] = SeatEntry(
                status=classify_seat_tier(tier) if checked is not None else None,
                seat_tier=tier if isinstance(tier, str) else None,
                organization_type=org_type if isinstance(org_type, str) else None,
                checked_at=float(checked) if isinstance(checked, (int, float)) else None,
            )
        return out

    def claim(
        self,
        nums: Iterable[str],
        identities: dict[str, Identity],
        *,
        force: Iterable[str] = (),
    ) -> list[str]:
        """Slots due for a check, stamped as attempted so no other collector
        asks again inside the TTL. ``force`` beats the TTL for those slots."""
        forced = set(force)
        now = self.clock()
        due: list[str] = []
        with self._lock():
            rows = self._read_rows()
            for num in nums:
                identity = identities.get(num)
                if identity is None:
                    continue
                row = rows.get(num)
                if not self._matches(row, identity):
                    row = {"email": identity[0], "organizationUuid": identity[1] or ""}
                attempted = row.get("attemptedAt")
                if (
                    num not in forced
                    and isinstance(attempted, (int, float))
                    and 0 <= now - attempted < SEAT_TTL_S
                ):
                    continue
                row["attemptedAt"] = now
                rows[num] = row
                due.append(num)
            if due:
                self._write_rows(rows)
        return due

    def record(
        self, results: dict[str, dict], identities: dict[str, Identity]
    ) -> None:
        """Store successful answers (``{"seatTier", "organizationType"}``)."""
        if not results:
            return
        now = self.clock()
        with self._lock():
            rows = self._read_rows()
            for num, result in results.items():
                identity = identities.get(num)
                if identity is None:
                    continue
                row = rows.get(num)
                if not self._matches(row, identity):
                    row = {
                        "email": identity[0],
                        "organizationUuid": identity[1] or "",
                        "attemptedAt": now,
                    }
                row["seatTier"] = result.get("seatTier")
                row["organizationType"] = result.get("organizationType")
                row["checkedAt"] = now
                rows[num] = row
            self._write_rows(rows)
