"""Tests for scripts/check_new_scoresheets.py (the non-network parts)."""

import json
import sys
from datetime import date
from pathlib import Path

import pytest

from core.analyze import AnalysisResult
from core.models import Placement, VotingResult
from tests.conftest import make_scoresheet

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))

import check_new_scoresheets as cns  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _result(system_name: str, order: list[str]) -> VotingResult:
    return VotingResult(
        system_name=system_name,
        final_ranking=[Placement(name=n, rank=i, tied=False) for i, n in enumerate(order, 1)],
    )


def _analysis(orders: dict[str, list[str]]) -> AnalysisResult:
    """Build an AnalysisResult where each system produces the given order."""
    competitors = next(iter(orders.values()))
    scoresheet = make_scoresheet("Test", {
        "J1": {c: i for i, c in enumerate(competitors, 1)},
    })
    return AnalysisResult(
        scoresheet=scoresheet,
        results=[_result(name, order) for name, order in orders.items()],
    )


def _final(url="https://example.com/a.html", parser_division=None, end=date(2026, 9, 20)):
    return cns.DiscoveredFinal(
        site="example", event_name="Test Event 2026", event_date=date(2026, 9, 18),
        event_end_date=end, division="Novice", url=url, parser_division=parser_division,
    )


GALLERY_TEMPLATE = """\
// header comment
const GALLERY_ITEMS = [
    { date: '2026-09-19', url: 'https://example.com/old1.html', event: 'Old Event 2026', division: 'Novice' },
    { date: '2026-09-12', url: 'https://example.com/old2.html', event: 'Older Event 2026', division: 'Advanced', parserDivision: 'Advanced' },
];
"""


@pytest.fixture
def gallery(tmp_path):
    path = tmp_path / "gallery-data.js"
    path.write_text(GALLERY_TEMPLATE)
    return path


@pytest.fixture
def ledger(tmp_path):
    return tmp_path / "data" / "gallery-reviewed.jsonl"


def _decision(**overrides):
    d = {
        "url": "https://example.com/new.html",
        "parser_division": None,
        "event": "New Event 2026",
        "division": "Intermediate",
        "gallery_date": "2026-11-28",
        "level": "shakeup",
        "decision": "added",
        "reason": "RP odd one out",
    }
    d.update(overrides)
    return d


# ---------------------------------------------------------------------------
# Lower-rank movement
# ---------------------------------------------------------------------------

ABCDEFG = ["A", "B", "C", "D", "E", "F", "G"]


class TestRankMovement:
    def test_no_movement(self):
        analysis = _analysis({"Relative Placement": ABCDEFG, "Borda Count": ABCDEFG})
        assert set(cns.max_rank_movements(analysis).values()) == {0}
        assert cns.movement_summary(analysis)["flagged"] is False

    def test_largest_gap_across_any_pair_of_systems(self):
        analysis = _analysis({
            "Relative Placement": ABCDEFG,
            "Borda Count": ["A", "C", "B", "D", "E", "F", "G"],
            "Schulze Method": ["A", "B", "D", "E", "F", "G", "C"],  # C: 3rd -> 7th
        })
        movements = cns.max_rank_movements(analysis)
        assert movements["C"] == 5  # 2nd (Borda) vs 7th (Schulze)
        assert movements["A"] == 0

    def test_two_big_movers_flagged(self):
        analysis = _analysis({
            "Relative Placement": ABCDEFG,
            "Borda Count": ["F", "G", "A", "B", "C", "D", "E"],  # F, G each move 5 up
        })
        summary = cns.movement_summary(analysis)
        assert summary["flagged"] is True
        assert summary["big_movers"] == {"F": 5, "G": 5}
        assert summary["max_movement"] == 5

    def test_one_big_mover_not_flagged(self):
        analysis = _analysis({
            "Relative Placement": ABCDEFG,
            "Borda Count": ["G", "A", "B", "C", "D", "E", "F"],  # only G moves 6
        })
        summary = cns.movement_summary(analysis)
        assert summary["flagged"] is False
        assert summary["big_movers"] == {"G": 6}

    def test_movement_makes_consistent_result_a_candidate(self):
        analysis = _analysis({
            "Relative Placement": ABCDEFG + ["H"],
            "Borda Count": ["A", "G", "H", "B", "C", "D", "E", "F"],  # same winner
        })
        a = cns.AnalyzedFinal(final=_final(), level="consistent", label="", sentence="",
                              competition_name="Test", analysis=analysis)
        assert cns.is_candidate(a)

    def test_consistent_without_movement_is_not_candidate(self):
        analysis = _analysis({"Relative Placement": ABCDEFG, "Borda Count": ABCDEFG})
        a = cns.AnalyzedFinal(final=_final(), level="consistent", label="", sentence="",
                              competition_name="Test", analysis=analysis)
        assert not cns.is_candidate(a)


# ---------------------------------------------------------------------------
# Ledger and filtering
# ---------------------------------------------------------------------------

class TestLedger:
    def test_missing_ledger_is_empty(self, ledger):
        assert cns.load_ledger(ledger) == {}

    def test_round_trip_and_later_lines_win(self, ledger):
        first = cns.ledger_record(url="u", parser_division=None, event="E", division="D",
                                  level="drama", decision="rejected", reason="meh")
        second = dict(first, decision="added", reason="changed my mind")
        cns.append_ledger([first], ledger)
        cns.append_ledger([second], ledger)
        loaded = cns.load_ledger(ledger)
        assert loaded == {("u", None): second}
        assert len(ledger.read_text().splitlines()) == 2

    def test_ledger_record_rejects_bad_decision(self):
        with pytest.raises(ValueError):
            cns.ledger_record(url="u", parser_division=None, event="E", division="D",
                              level=None, decision="maybe", reason="")

    def test_empty_parser_division_normalized(self):
        assert cns.ledger_key("u", "") == cns.ledger_key("u", None)

    @pytest.mark.parametrize("a, b", [
        ("Jack & Jill Sophisticated", "Sophisticated"),
        ("Strictly Swing Advanced", "Advanced Strictly"),
        ("All Stars", "All-Star"),
    ])
    def test_parser_division_variants_match(self, a, b):
        assert cns.ledger_key("u", a) == cns.ledger_key("u", b)

    def test_different_divisions_dont_match(self):
        assert cns.ledger_key("u", "Novice") != cns.ledger_key("u", "Novice Strictly")

    def test_filter_unreviewed(self):
        a = _final(url="https://example.com/a.html")
        b = _final(url="https://example.com/b.html", parser_division="Novice")
        c = _final(url="https://example.com/b.html", parser_division="Advanced")
        d = _final(url="https://example.com/d.html")
        ledger = {cns.ledger_key("https://example.com/a.html", None): {}}
        gallery_keys = {cns.ledger_key("https://example.com/b.html", "Novice")}
        assert cns.filter_unreviewed([a, b, c, d], ledger, gallery_keys) == [c, d]


# ---------------------------------------------------------------------------
# Gallery writing and --apply
# ---------------------------------------------------------------------------

class TestGallery:
    def test_load_gallery_entries(self, gallery):
        entries = cns.load_gallery_entries(gallery)
        assert entries[1] == {
            "date": "2026-09-12", "url": "https://example.com/old2.html",
            "event": "Older Event 2026", "division": "Advanced", "parser_division": "Advanced",
        }
        assert entries[0]["parser_division"] is None

    def test_gallery_line(self):
        line = cns.gallery_line(gallery_date="2026-11-28", url="https://x/y.html",
                                event="Swing 'n' Fun 2026", division="Novice",
                                parser_division="Novice J&J")
        assert line == (
            "    { date: '2026-11-28', url: 'https://x/y.html', "
            "event: 'Swing \\'n\\' Fun 2026', division: 'Novice', parserDivision: 'Novice J&J' },"
        )

    def test_gallery_line_round_trips_through_loader(self, gallery):
        line = cns.gallery_line(gallery_date="2026-11-28", url="https://x/y.html",
                                event="Swing 'n' Fun 2026", division="Novice")
        cns.insert_gallery_lines([line], gallery)
        entries = cns.load_gallery_entries(gallery)
        assert entries[0]["event"] == "Swing 'n' Fun 2026"


class TestApplyDecisions:
    def test_adds_sorted_entries_and_records_all_decisions(self, gallery, ledger):
        decisions = [
            _decision(),
            _decision(url="https://example.com/rej.html", decision="rejected",
                      reason="too small a final", gallery_date=None),
            _decision(url="https://example.com/mid.html", event="Mid Event 2026",
                      division="Advanced Strictly", gallery_date="2026-09-13",
                      parser_division="Strictly Swing Advanced"),
        ]
        assert cns.apply_decisions(decisions, gallery_path=gallery, ledger_path=ledger,
                                   reviewed_on=date(2026, 12, 1)) == (2, 1)

        urls = [e["url"] for e in cns.load_gallery_entries(gallery)]
        assert urls == [
            "https://example.com/new.html",   # 2026-11-28
            "https://example.com/old1.html",  # 2026-09-19
            "https://example.com/mid.html",   # 2026-09-13
            "https://example.com/old2.html",  # 2026-09-12
        ]
        assert "parserDivision: 'Strictly Swing Advanced'" in gallery.read_text()

        records = [json.loads(line) for line in ledger.read_text().splitlines()]
        assert [r["decision"] for r in records] == ["added", "rejected", "added"]
        assert records[1]["reason"] == "too small a final"
        assert all(r["reviewed_on"] == "2026-12-01" for r in records)

    @pytest.mark.parametrize("bad, message", [
        (_decision(gallery_date=None), "needs gallery_date"),
        (_decision(decision="maybe"), "must be 'added' or 'rejected'"),
        (_decision(url="https://example.com/old1.html"), "already in the gallery"),
        ({"url": "https://example.com/x.html"}, "missing"),
    ])
    def test_invalid_decisions_write_nothing(self, gallery, ledger, bad, message):
        before = gallery.read_text()
        with pytest.raises(ValueError, match=message):
            cns.apply_decisions([_decision(url="https://example.com/ok.html"), bad],
                                gallery_path=gallery, ledger_path=ledger)
        assert gallery.read_text() == before
        assert not ledger.exists()

    def test_duplicate_decisions_rejected(self, gallery, ledger):
        with pytest.raises(ValueError, match="duplicate"):
            cns.apply_decisions([_decision(), _decision(decision="rejected")],
                                gallery_path=gallery, ledger_path=ledger)


# ---------------------------------------------------------------------------
# --bootstrap-ledger
# ---------------------------------------------------------------------------

class TestBootstrapLedger:
    def test_bootstrap(self, gallery, ledger):
        finals = [
            _final(url="https://example.com/old1.html"),                         # in gallery
            _final(url="https://example.com/seen.html", end=date(2026, 9, 20)),  # before cutoff
            _final(url="https://example.com/new.html", end=date(2026, 9, 27)),   # after cutoff
        ]
        added, rejected = cns.bootstrap_ledger(finals, date(2026, 9, 21),
                                               gallery_path=gallery, ledger_path=ledger)
        assert (added, rejected) == (2, 1)
        loaded = cns.load_ledger(ledger)
        assert loaded[cns.ledger_key("https://example.com/seen.html", None)]["decision"] == "rejected"
        assert loaded[cns.ledger_key("https://example.com/old2.html", "Advanced")]["decision"] == "added"
        assert cns.ledger_key("https://example.com/new.html", None) not in loaded

    def test_bootstrap_is_idempotent(self, gallery, ledger):
        finals = [_final(url="https://example.com/seen.html")]
        cns.bootstrap_ledger(finals, date(2026, 9, 21), gallery_path=gallery, ledger_path=ledger)
        assert cns.bootstrap_ledger(finals, date(2026, 9, 21),
                                    gallery_path=gallery, ledger_path=ledger) == (0, 0)


# ---------------------------------------------------------------------------
# Default date window
# ---------------------------------------------------------------------------

class TestDefaultStartDate:
    def test_recent_gallery_uses_lookback(self, monkeypatch):
        monkeypatch.setattr(cns, "get_gallery_start_date", lambda: date(2026, 11, 30))
        assert cns.get_default_start_date(date(2026, 12, 1)) == date(2026, 11, 3)

    def test_stale_gallery_extends_window(self, monkeypatch):
        monkeypatch.setattr(cns, "get_gallery_start_date", lambda: date(2026, 9, 21))
        assert cns.get_default_start_date(date(2026, 12, 1)) == date(2026, 9, 21)

    def test_window_capped(self, monkeypatch):
        monkeypatch.setattr(cns, "get_gallery_start_date", lambda: date(2025, 1, 1))
        assert cns.get_default_start_date(date(2026, 12, 1)) == date(2026, 8, 3)

    def test_gallery_start_date_skips_weekend(self, gallery):
        # newest entry is Saturday 2026-09-19, so the next window starts Monday
        assert cns.get_gallery_start_date(gallery) == date(2026, 9, 21)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def test_comparison_table_plain_text():
    analysis = _analysis({
        "Relative Placement": ["Ann Smith", "Bob Jones"],
        "Borda Count": ["Bob Jones", "Ann Smith"],
    })
    table = cns.comparison_table(analysis)
    assert "\033[" not in table
    assert "RP" in table and "Bor" in table and "Ann" in table


@pytest.mark.parametrize("raw, expected", [
    ("Novice Jack & Jill", "Novice"),
    ("Strictly Swing Advanced", "Advanced Strictly"),
    ("All Stars", "All-Star"),
    ("Novice/Intermediate", "Nov/Int"),
    ("Intermediate ( WSDC )", "Intermediate"),
])
def test_normalize_division_name(raw, expected):
    assert cns.normalize_division_name(raw) == expected
