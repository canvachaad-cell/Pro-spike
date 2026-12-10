import os
import sys
import pandas as pd
import numpy as np
import pytest

# Ensure Dash app is initialized before importing pages
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dash_app_v2
import dash_pages.institutional_signals as inst_sig
from dash_pages._alpha_scores import SCORE_COLUMNS, score_snapshot
from dash_pages.institutional_signals import _fmt_date
from ledger_manager import _hydrate_missing_active_watchlist


def test_fmt_date_mixed_strings():
    """Verify _fmt_date parses both full timestamp strings and date-only strings without NaT coercion."""
    s = pd.Series([
        "2026-09-25 00:00:00",
        "2026-09-24 00:00:00",
        "2026-09-23",
        "2026-09-21",
        "2026-08-31 00:00:00",
    ])
    formatted = _fmt_date(s)
    expected = [
        "25 Sep 2026",
        "24 Sep 2026",
        "23 Sep 2026",
        "21 Sep 2026",
        "31 Aug 2026",
    ]
    assert list(formatted) == expected


def test_alpha_watchlist_data_completeness():
    """Verify data/sbia_alpha_watchlist.csv has 10 complete rows with non-null SIS and DATE."""
    path = os.path.join("data", "sbia_alpha_watchlist.csv")
    assert os.path.exists(path), f"Watchlist {path} not found"
    df = pd.read_csv(path)
    assert len(df) >= 10, f"Expected at least 10 rows in alpha watchlist, got {len(df)}"

    # Verify no NaN values in essential columns
    for col in ["SYMBOL", "DATE", "SIS", "AI_WIN_PROBABILITY", "ENTRY_PRICE", "STOP_LOSS", "TAKE_PROFIT"]:
        assert col in df.columns, f"Missing required column {col}"
        nan_count = df[col].isna().sum()
        assert nan_count == 0, f"Column {col} has {nan_count} unexpected NaN values"

    # Specific stock sanity checks
    nath_rows = df[df["SYMBOL"] == "NATHBIOGEN"]
    if not nath_rows.empty:
        nath = nath_rows.iloc[0]
        assert float(nath["SIS"]) > 0.90, f"Expected NATHBIOGEN SIS > 0.90, got {nath['SIS']}"


def test_alpha_table_sorting(tmp_path, monkeypatch):
    watchlist = pd.DataFrame([
        {"SYMBOL": "NEW", "DATE": "2026-12-10 12:00:00", "AI_WIN_PROBABILITY": 95},
        {"SYMBOL": "OLDER", "DATE": "2026-12-08", "AI_WIN_PROBABILITY": 60},
        {"SYMBOL": "ALSO_NEW", "DATE": "2026-12-10", "AI_WIN_PROBABILITY": 85},
        {"SYMBOL": "NO_PRICE", "DATE": None, "AI_WIN_PROBABILITY": 99},
    ]).assign(CLOSE=100, ENTRY_PRICE=100, STOP_LOSS=95, TAKE_PROFIT=110)
    ledger_path = tmp_path / "ledger.csv"
    pd.DataFrame([{
        "SYMBOL": "HELD", "ENTRY_DATE": "2026-12-03", "STATUS": "ACTIVE",
        "ENTRY_PRICE": 100, "STOP_LOSS": 95, "TAKE_PROFIT": 110, "ENTRY_AI_PROB": 88,
    }]).to_csv(ledger_path, index=False)
    watchlist_path = tmp_path / "watchlist.csv"
    watchlist.to_csv(watchlist_path, index=False)
    monkeypatch.setattr(inst_sig, "ALPHA_FILE", watchlist_path)
    monkeypatch.setattr(inst_sig, "CLOUD_FILE", tmp_path / "empty.csv")
    monkeypatch.setattr(inst_sig, "get_live_quotes", lambda: {})
    scores = pd.DataFrame([
        [0.91, 5, 20000, 82], [0.87, 4, 25000, 66], [0.87, 4, 25000, 66], [0.7, 2, 50000, 25],
    ], columns=SCORE_COLUMNS, index=["OLDER", "NEW", "ALSO_NEW", "HELD"])
    monkeypatch.setattr(inst_sig, "latest_alpha_scores", lambda: (pd.Timestamp("2026-12-10"), scores))

    _, *rows = inst_sig.alpha_table(ledger_path).children[0].children
    symbols = [row.children[0].children.children for row in rows]
    assert symbols == ["OLDER", "ALSO_NEW", "NEW", "HELD", "NO_PRICE"]
    assert [s for s, row in zip(symbols, rows) if "alpha-newest-signal" in row.className] == ["ALSO_NEW", "NEW"]
    held = rows[3].children[1]
    assert held.children[0].children[1].children == "25.00"
    assert "Entry score 88.00" in held.children[1].children
    assert rows[4].children[1].children[0].children == "—"
    assert "_newest" not in inst_sig.load_csv(watchlist_path)


def test_alpha_model_score_uses_full_peer_pool_and_current_inputs():
    class SisModel:
        def predict_proba(self, features):
            assert list(features) == ["SIS", "Whale_Density", "Implied_Trades"]
            return np.column_stack((1 - features["SIS"], features["SIS"]))

    def quote(symbol, date, multiple):
        return {
            "SYMBOL": symbol, "DATE": date, "ATW": 100 * multiple, "ATW_3M": 100,
            "DELIV_PER": 20 * multiple, "DELIV_PER_3M": 20,
            "DELIVERY_TURNOVER": 10000 * multiple, "DELIVERY_TURNOVER_3M": 10000,
        }

    market = pd.DataFrame([
        quote("A", "2026-12-10", 2), quote("B", "2026-12-10", 3), quote("STALE", "2026-12-09", 4),
    ])
    archive = pd.DataFrame([
        quote("A", "2026-12-08", 1), quote("A", "2026-12-09", 1),
        quote("B", "2026-12-03", 1), quote("STALE", "2026-12-08", 4), quote("FUTURE", "2026-12-11", 1),
    ])
    day, scores = score_snapshot(market, archive, SisModel())
    assert day == pd.Timestamp("2026-12-10")
    assert list(scores.index) == ["A", "B"]
    # A has two tied trigger rows at ranks 1 and 2; B ranks third out of four.
    assert scores["AI_WIN_PROBABILITY"].tolist() == pytest.approx([37.5, 75.0])
    assert scores.loc["A", "Whale_Density"] == pytest.approx(1000)
    assert scores.loc["A", "Implied_Trades"] == pytest.approx(100)

    incomplete = market.copy()
    incomplete["ATW_3M"] = np.nan
    _, unavailable = score_snapshot(incomplete, archive, SisModel())
    assert unavailable.empty


def test_hydrate_active_watchlist_mixed_dates():
    """Verify _hydrate_missing_active_watchlist handles mixed dates and resolves SIS."""
    active_ledger = pd.DataFrame([{
        "SYMBOL": "TESTSYM",
        "ENTRY_DATE": "2026-09-20",
        "ENTRY_PRICE": 100.0,
        "STOP_LOSS": 94.0,
        "TAKE_PROFIT": 112.0,
        "ENTRY_AI_PROB": 70.0,
        "ENTRY_SIS": 0.85,
        "STATUS": "ACTIVE"
    }])
    filtered_wl = pd.DataFrame([{
        "SYMBOL": "EXISTING",
        "DATE": "2026-09-25 00:00:00",
        "DATE_DT": pd.Timestamp("2026-09-25"),
        "SIS": 0.92,
    }])
    latest_px = pd.DataFrame([{"SYMBOL": "TESTSYM", "CLOSE": 101.5, "EXCHANGE": "NSE"}])

    hydrated = _hydrate_missing_active_watchlist(
        filtered_wl, active_ledger, latest_px, is_flexgate=False
    )
    assert len(hydrated) == 2
    test_row = hydrated[hydrated["SYMBOL"] == "TESTSYM"].iloc[0]
    assert test_row["SIS"] == 0.85
    assert test_row["DATE"] == "2026-09-20"
