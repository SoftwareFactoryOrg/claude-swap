"""Organization seat status: store, profile parsing, display, rotation."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from claude_swap import oauth
from claude_swap.models import Platform
from claude_swap.seat_status import (
    SEAT_ASSIGNED,
    SEAT_TTL_S,
    SEAT_UNASSIGNED,
    SeatStore,
    classify_seat_tier,
)
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.tui.widgets import account_card_text, mini_account_text
from tests.test_tui import make_account

ORG = "org-uuid"
IDS = {"1": ("a@example.com", ORG), "2": ("b@example.com", ORG)}


class TestClassify:
    def test_unassigned(self):
        assert classify_seat_tier("unassigned") == SEAT_UNASSIGNED

    def test_tier_name_is_assigned(self):
        assert classify_seat_tier("team_tier_1") == SEAT_ASSIGNED

    @pytest.mark.parametrize("value", [None, "", "  ", 3])
    def test_no_seat_concept(self, value):
        assert classify_seat_tier(value) is None


class TestSeatStore:
    def _store(self, tmp_path: Path, now: list[float]) -> SeatStore:
        return SeatStore(tmp_path / "cache", clock=lambda: now[0])

    def test_unknown_until_recorded(self, tmp_path):
        store = self._store(tmp_path, [1000.0])
        assert store.entries(IDS)["1"].status is None

    def test_record_and_read(self, tmp_path):
        store = self._store(tmp_path, [1000.0])
        store.claim(["1", "2"], IDS)
        store.record(
            {
                "1": {"seatTier": "team_tier_1", "organizationType": "claude_team"},
                "2": {"seatTier": "unassigned", "organizationType": "claude_team"},
            },
            IDS,
        )
        entries = store.entries(IDS)
        assert entries["1"].status == SEAT_ASSIGNED
        assert entries["2"].unassigned
        assert entries["2"].checked_at == 1000.0

    def test_claim_respects_ttl_and_force(self, tmp_path):
        now = [1000.0]
        store = self._store(tmp_path, now)
        assert store.claim(["1", "2"], IDS) == ["1", "2"]
        # A second collector inside the TTL asks nothing.
        assert store.claim(["1", "2"], IDS) == []
        assert store.claim(["1", "2"], IDS, force={"2"}) == ["2"]
        now[0] += SEAT_TTL_S + 1
        assert store.claim(["1"], IDS) == ["1"]

    def test_failed_check_keeps_last_answer(self, tmp_path):
        now = [1000.0]
        store = self._store(tmp_path, now)
        store.claim(["2"], IDS)
        store.record({"2": {"seatTier": "unassigned"}}, IDS)
        now[0] += SEAT_TTL_S + 1
        store.claim(["2"], IDS)  # attempt with no record (fetch failed)
        entry = store.entries(IDS)["2"]
        assert entry.unassigned
        assert entry.checked_at == 1000.0

    def test_personal_plan_checked_but_no_status(self, tmp_path):
        store = self._store(tmp_path, [1000.0])
        store.record({"1": {"seatTier": None, "organizationType": "claude_max"}}, IDS)
        entry = store.entries(IDS)["1"]
        assert entry.status is None
        assert entry.organization_type == "claude_max"

    def test_slot_reused_by_another_account_drops_answer(self, tmp_path):
        store = self._store(tmp_path, [1000.0])
        store.record({"2": {"seatTier": "unassigned"}}, IDS)
        other = {"2": ("someone-else@example.com", ORG)}
        assert store.entries(other)["2"].status is None
        assert store.claim(["2"], other) == ["2"]

    def test_corrupt_file_reads_empty(self, tmp_path):
        store = self._store(tmp_path, [1000.0])
        store.cache_dir.mkdir(parents=True)
        store.path.write_text("{not json")
        assert store.entries(IDS)["1"].status is None


@pytest.mark.no_seat_status_fake
class TestFetchSeatStatus:
    def _response(self, payload: dict):
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps(payload).encode()
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)
        return mock_response

    def test_reads_organization_block(self):
        seen = {}

        def mock_urlopen(req, timeout=0):
            seen["url"] = req.full_url
            seen["auth"] = req.headers.get("Authorization")
            seen["timeout"] = timeout
            return self._response({
                "account": {"uuid": "u", "email": "a@b.c"},
                "organization": {
                    "uuid": "org", "organization_type": "claude_team",
                    "seat_tier": "unassigned",
                },
            })

        with patch("claude_swap.oauth.urllib.request.urlopen", side_effect=mock_urlopen):
            result = oauth.fetch_seat_status("sk-live")
        assert result == {
            "email": "a@b.c", "organizationUuid": "org",
            "seatTier": "unassigned", "organizationType": "claude_team",
        }
        assert seen["url"].endswith("/api/oauth/profile")
        assert seen["auth"] == "Bearer sk-live"
        assert 0 < seen["timeout"] <= 10

    def test_personal_plan_has_null_seat(self):
        payload = {
            "account": {"email": "a@b.c"},
            "organization": {"uuid": "org", "organization_type": "claude_max",
                             "seat_tier": None},
        }
        with patch("claude_swap.oauth.urllib.request.urlopen",
                   return_value=self._response(payload)):
            assert oauth.fetch_seat_status("t")["seatTier"] is None

    def test_failure_is_none(self):
        with patch("claude_swap.oauth.urllib.request.urlopen",
                   side_effect=OSError("down")):
            assert oauth.fetch_seat_status("t") is None

    def test_missing_organization_is_none(self):
        with patch("claude_swap.oauth.urllib.request.urlopen",
                   return_value=self._response({"account": {"email": "a@b.c"}})):
            assert oauth.fetch_seat_status("t") is None


class TestDisplay:
    def test_card_shows_unassigned(self):
        acc = make_account(1)
        acc = type(acc)(**{**acc.__dict__, "seat": "unassigned"})
        assert "seat unassigned" in account_card_text(acc, 100).plain
        assert "seat unassigned" in mini_account_text(acc, time.time()).plain

    def test_card_shows_assigned(self):
        acc = make_account(1)
        acc = type(acc)(**{**acc.__dict__, "seat": "assigned"})
        plain = account_card_text(acc, 100).plain
        assert "seat assigned" in plain
        assert "unassigned" not in plain

    def test_card_silent_without_seat_concept(self):
        assert "seat" not in account_card_text(make_account(1), 100).plain


class TestSwitcherSeats:
    def _setup(self, temp_home: Path) -> ClaudeAccountSwitcher:
        s = ClaudeAccountSwitcher()
        s.platform = Platform.LINUX
        s._setup_directories()
        s._init_sequence_file()
        return s

    def _seed(self, s, num: int, email: str, *, expired: bool = False) -> None:
        expires = (time.time() + (-3600 if expired else 3600)) * 1000
        s._write_account_credentials(
            str(num), email,
            json.dumps({"claudeAiOauth": {
                "accessToken": f"sk-{num}", "refreshToken": f"rt-{num}",
                "expiresAt": expires}}),
        )
        s._write_account_config(
            str(num), email,
            json.dumps({"oauthAccount": {
                "emailAddress": email, "accountUuid": f"uuid-{num}"}}),
        )
        data = s._get_sequence_data() or {
            "activeAccountNumber": None, "lastUpdated": "",
            "sequence": [], "accounts": {},
        }
        data["accounts"][str(num)] = {
            "email": email, "uuid": f"uuid-{num}",
            "organizationUuid": ORG, "organizationName": "Acme",
            "added": "2024-01-01T00:00:00Z",
        }
        if num not in data["sequence"]:
            data["sequence"].append(num)
            data["sequence"].sort()
        if data["activeAccountNumber"] is None:
            data["activeAccountNumber"] = num
        s._write_json(s.sequence_file, data)

    def _answers(self, monkeypatch, by_token: dict, calls: list | None = None):
        def fake(token):
            if calls is not None:
                calls.append(token)
            return by_token.get(token)
        monkeypatch.setattr("claude_swap.oauth.fetch_seat_status", fake)

    def _info(self, s):
        data = s._get_sequence_data()
        return [
            (int(n), a["email"], a["organizationName"], a["organizationUuid"],
             False, s._read_account_credentials(str(n), a["email"]), "")
            for n, a in sorted(data["accounts"].items(), key=lambda x: int(x[0]))
        ]

    def _answer(self, email: str, tier: str | None, org: str = ORG) -> dict:
        return {"email": email, "organizationUuid": org, "seatTier": tier,
                "organizationType": "claude_team"}

    def test_unseated_slot_leaves_rotation(self, temp_home, monkeypatch):
        s = self._setup(temp_home)
        for n, e in ((1, "a@example.com"), (2, "b@example.com"), (3, "c@example.com")):
            self._seed(s, n, e)
        self._answers(monkeypatch, {
            "sk-1": self._answer("a@example.com", "team_tier_1"),
            "sk-2": self._answer("b@example.com", "unassigned"),
            "sk-3": self._answer("c@example.com", "team_tier_1"),
        })
        s._refresh_seat_status(self._info(s))

        assert s.unseated_account_numbers() == ["2"]
        assert s.switchable_account_numbers() == ["1", "3"]
        seats = s._seat_entries(self._info(s))
        assert seats["1"].status == "assigned"
        assert seats["2"].status == "unassigned"

    def test_restored_seat_returns_to_rotation(self, temp_home, monkeypatch):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._seed(s, 2, "b@example.com")
        self._answers(monkeypatch, {"sk-2": self._answer("b@example.com", "unassigned")})
        s._refresh_seat_status(self._info(s))
        assert s.switchable_account_numbers() == ["1"]

        self._answers(monkeypatch, {"sk-2": self._answer("b@example.com", "team_tier_1")})
        s._refresh_seat_status(self._info(s), force={"2"})
        assert s.switchable_account_numbers() == ["1", "2"]

    def test_checks_are_rate_limited(self, temp_home, monkeypatch):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        calls: list[str] = []
        self._answers(monkeypatch, {}, calls)
        s._refresh_seat_status(self._info(s))
        s._refresh_seat_status(self._info(s))
        assert calls == ["sk-1"]

    def test_expired_token_is_never_asked(self, temp_home, monkeypatch):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com", expired=True)
        calls: list[str] = []
        self._answers(monkeypatch, {}, calls)
        s._refresh_seat_status(self._info(s))
        assert calls == []

    def test_answer_for_another_account_is_ignored(self, temp_home, monkeypatch):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")
        self._answers(monkeypatch, {"sk-1": self._answer("intruder@example.com", "unassigned")})
        s._refresh_seat_status(self._info(s))
        assert s.unseated_account_numbers() == []

    def test_fetch_error_never_raises(self, temp_home, monkeypatch):
        s = self._setup(temp_home)
        self._seed(s, 1, "a@example.com")

        def boom(token):
            raise RuntimeError("network")
        monkeypatch.setattr("claude_swap.oauth.fetch_seat_status", boom)
        s._refresh_seat_status(self._info(s))
        assert s.switchable_account_numbers() == ["1"]
