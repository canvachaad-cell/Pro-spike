"""tests/test_prospective_preledger_capture.py
Unit and integration tests for prospective_alpha_logger.py and pre-ledger capture guarantees.
Uses tmp_path exclusively so production data/ ledgers and CSVs remain untouched.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np
import pandas as pd

import prospective_alpha_logger as pal


def _write_nse_delivery(nse_dir: str, dt_str: str, rows: list[dict]) -> None:
    ymd = dt_str.replace("-", "")
    d_mon = pd.Timestamp(dt_str).strftime("%d-%b-%Y").upper()
    recs = []
    for r in rows:
        recs.append({
            "SYMBOL": r["SYMBOL"],
            "SERIES": "EQ",
            "DATE1": d_mon,
            "OPEN_PRICE": r["OPEN"],
            "HIGH_PRICE": r["HIGH"],
            "LOW_PRICE": r["LOW"],
            "CLOSE_PRICE": r["CLOSE"],
            "TTL_TRD_QNTY": r.get("VOLUME", 100_000),
            "TURNOVER_LACS": r.get("TURNOVER_LACS", 200.0),
            "NO_OF_TRADES": r.get("NO_OF_TRADES", 1000),
            "DELIV_QTY": r.get("DELIV_QTY", 50_000),
            "DELIV_PER": r.get("DELIV_PER", 60.0),
        })
    pd.DataFrame(recs).to_csv(os.path.join(nse_dir, f"nse_delivery_{ymd}.csv"), index=False)


def _write_bse_bhav(bse_dir: str, dt_str: str, syms: list[str]) -> None:
    ymd = dt_str.replace("-", "")
    recs = [
        {
            "BizDt": dt_str,
            "FinInstrmId": str(500000 + i),
            "TckrSymb": s,
            "OpnPric": 100.0,
            "HghPric": 102.0,
            "LwPric": 99.0,
            "ClsPric": 101.0,
            "TtlTradgVol": 10_000,
            "TtlTrfVal": 1_000_000.0,
            "TtlNbOfTxsExctd": 100,
        }
        for i, s in enumerate(syms)
    ]
    pd.DataFrame(recs).to_csv(os.path.join(bse_dir, f"bse_bhav_{ymd}.csv"), index=False)


def test_scorecard_and_pre_signal_fundamental_clock(tmp_path):
    sc = pal.compute_additive_score(atw_surge=0.90, dt_venue_pct=0.97, cdh=0.20)
    expected = round(-0.0246 + 0.03571 + 0.09456 + 0.10035, 6)
    assert sc["ADDITIVE_SCORE"] == expected
    assert sc["ADDITIVE_SCORE"] > 0

    sc_missing = pal.compute_additive_score(atw_surge=np.nan, dt_venue_pct=0.95, cdh=0.40)
    assert np.isnan(sc_missing["ADDITIVE_SCORE"])

    fcache = tmp_path / "fundamental_cache.json"
    pre_ts = datetime(2026, 12, 10, 14, 0, 0).timestamp()
    post_ts = datetime(2026, 12, 10, 18, 0, 0).timestamp()
    fcache.write_text(
        json.dumps({
            "EARLY": {
                "ts": pre_ts,
                "data": {"interest_coverage_trend": "improving", "pledge_direction": "flat", "pledge_trend": [0.0], "fcf_pat_ratio": 1.2},
            },
            "LATE": {
                "ts": post_ts,
                "data": {"interest_coverage_trend": "improving", "pledge_direction": "flat", "pledge_trend": [0.0], "fcf_pat_ratio": 1.2},
            },
        }),
        encoding="utf-8",
    )
    sig_close = datetime(2026, 12, 10, 15, 30, 0).timestamp()
    e_info = pal._load_pre_signal_fundamental_info("EARLY", sig_close, cache_paths=(str(fcache),))
    l_info = pal._load_pre_signal_fundamental_info("LATE", sig_close, cache_paths=(str(fcache),))
    assert e_info["FUND_KNOWN_PRE_SIGNAL"] is True
    assert e_info["INTEREST_COVERAGE_IMPROVING"] == "YES"
    assert l_info["FUND_KNOWN_PRE_SIGNAL"] is False
    assert l_info["INTEREST_COVERAGE_IMPROVING"] == "UNKNOWN"


def test_zero_candidate_and_idempotent_capture(tmp_path):
    nse_dir = tmp_path / "nse_raw"
    bse_dir = tmp_path / "bse_raw"
    nse_dir.mkdir()
    bse_dir.mkdir()
    for d in ["2026-12-08", "2026-12-09", "2026-12-10"]:
        _write_nse_delivery(str(nse_dir), d, [{"SYMBOL": "RELIANCE", "OPEN": 100, "HIGH": 105, "LOW": 99, "CLOSE": 104}])
        _write_bse_bhav(str(bse_dir), d, ["BSEAAA"])

    live_df = pd.DataFrame([
        {"DATE": "2026-12-10", "SYMBOL": "RELIANCE", "EXCHANGE": "NSE", "DELIVERY_TURNOVER": 5e8},
        {"DATE": "2026-12-10", "SYMBOL": "BSEAAA", "EXCHANGE": "BSE", "DELIVERY_TURNOVER": 2e7},
    ])
    sessions_csv = str(tmp_path / "sessions.csv")
    cands_csv = str(tmp_path / "cands.csv")

    sess_row, cand_df = pal.capture_preledger_snapshot(
        pd.DataFrame(), live_df, "2026-12-10",
        sessions_csv=sessions_csv, candidates_csv=cands_csv,
        nse_raw_dir=str(nse_dir), bse_raw_dir=str(bse_dir), bse_deliv_dir=str(tmp_path),
        fund_cache_paths=(),
    )
    assert sess_row["RUN_STATUS"] == "OK_ZERO_CANDIDATES"
    assert sess_row["N_CANDIDATES"] == 0
    assert cand_df.empty

    # Re-run same date idempotently -> still 1 session row
    pal.capture_preledger_snapshot(
        pd.DataFrame(), live_df, "2026-12-10",
        sessions_csv=sessions_csv, candidates_csv=cands_csv,
        nse_raw_dir=str(nse_dir), bse_raw_dir=str(bse_dir), bse_deliv_dir=str(tmp_path),
        fund_cache_paths=(),
    )
    s_saved = pd.read_csv(sessions_csv)
    assert len(s_saved) == 1


def test_no_stacking_and_unfiltered_momentum_exits(tmp_path):
    nse_dir = tmp_path / "nse_raw"
    bse_dir = tmp_path / "bse_raw"
    nse_dir.mkdir()
    bse_dir.mkdir()

    # Build 20 prior sessions + signal day Dec 1 + follow-up sessions through Dec 14
    dates = pd.bdate_range("2026-11-02", "2026-12-16").strftime("%Y-%m-%d").tolist()
    for d in dates:
        # Stock A: opens at 100, drifts flat in [99, 102] (does not hit 2*ATR SL or 4*ATR TP)
        rows = [
            {"SYMBOL": "AAA", "OPEN": 100.0, "HIGH": 102.0, "LOW": 99.0, "CLOSE": 100.5, "NO_OF_TRADES": 1000, "DELIV_QTY": 80_000},
            {"SYMBOL": "BBB", "OPEN": 50.0, "HIGH": 51.0, "LOW": 49.0, "CLOSE": 50.2, "NO_OF_TRADES": 5000, "DELIV_QTY": 10_000},
        ]
        _write_nse_delivery(str(nse_dir), d, rows)
        _write_bse_bhav(str(bse_dir), d, ["BSEX"])

    sessions_csv = str(tmp_path / "sessions.csv")
    cands_csv = str(tmp_path / "cands.csv")
    # Session 2026-12-01: AAA has TWO trigger dates (stacked candidate) AND high additive score;
    # later sessions (Dec 12+) drop AAA so AAA exits via MOMENTUM_LOST even though scorecard stayed selective!
    sig_dt = "2026-12-01"
    # Pre-built sessions & candidates spanning Dec 1 .. Dec 15
    sess_rows = []
    cand_rows = []
    for d in [x for x in dates if x >= sig_dt]:
        is_sig = (d == sig_dt)
        sess_rows.append({
            "SESSION_DATE": d, "CAPTURE_TS": f"{d}T19:00:00+05:30",
            "RUN_STATUS": "OK_CANDIDATES", "FEED_COMPLETE": True,
            "NSE_COUNT": 2, "NSE_MED20": 2.0, "BSE_COUNT": 1, "BSE_MED20": 1.0,
            "MODEL_FILE": "shadow_box_model.pkl", "MODEL_SHA256": "abc123", "MODEL_MTIME": "",
            "N_CANDIDATES": 2 if is_sig else 1, "SOURCE": "TEST",
        })
        if is_sig:
            # Two duplicate trigger dates for AAA on 2026-12-01 (only ONE order allowed!)
            for trig in ("2026-11-25", "2026-11-28"):
                cand_rows.append({
                    "SESSION_DATE": d, "CAPTURE_TS": f"{d}T19:00:00+05:30", "SYMBOL": "AAA",
                    "TRIGGER_DATE": trig, "EXCHANGE": "NSE", "CLOSE": 100.5, "AI_WIN_PROBABILITY": 80.0,
                    "SIS": 0.9, "Whale_Density": 5.0, "Implied_Trades": 1000, "DELIV_PER": 60.0,
                    "DELIVERY_TURNOVER": 8e6, "ATW": 20000, "ATR14": 2.5, "N_CONCURRENT": 2, "CROWDING_RISK": False,
                    "ATW_SURGE_20D": 0.8, "DT_VENUE_PCT": 0.98, "CDH": 0.25,
                    "SC_ATW": 0.03571, "SC_DT": 0.09456, "SC_CDH": 0.10035, "ADDITIVE_SCORE": 0.20602,
                    "PASS_ALPHA_CONTROL": True, "PASS_SCORECARD": True, "PASS_LOW_ATW": True,
                    "VETO_STATUS": "CLEAR", "INTEREST_COVERAGE_TREND": "improving", "INTEREST_COVERAGE_IMPROVING": "YES",
                    "FUND_CACHE_TS": "2026-11-30T10:00:00", "FUND_KNOWN_PRE_SIGNAL": True,
                })
        else:
            # BBB stays in base pre-ledger pool so MOMENTUM_LOST check runs (non-empty watchlist), while AAA is gone!
            cand_rows.append({
                "SESSION_DATE": d, "CAPTURE_TS": f"{d}T19:00:00+05:30", "SYMBOL": "BBB",
                "TRIGGER_DATE": "2026-12-01", "EXCHANGE": "NSE", "CLOSE": 50.2, "AI_WIN_PROBABILITY": 70.0,
                "SIS": 0.7, "Whale_Density": 2.0, "Implied_Trades": 500, "DELIV_PER": 55.0,
                "DELIVERY_TURNOVER": 5e5, "ATW": 10000, "ATR14": 1.5, "N_CONCURRENT": 1, "CROWDING_RISK": False,
                "ATW_SURGE_20D": 3.5, "DT_VENUE_PCT": 0.50, "CDH": 0.80,
                "SC_ATW": -0.05471, "SC_DT": -0.04809, "SC_CDH": -0.07334, "ADDITIVE_SCORE": -0.20074,
                "PASS_ALPHA_CONTROL": True, "PASS_SCORECARD": False, "PASS_LOW_ATW": False,
                "VETO_STATUS": "CLEAR", "INTEREST_COVERAGE_TREND": "deteriorating", "INTEREST_COVERAGE_IMPROVING": "NO",
                "FUND_CACHE_TS": "2026-11-30T10:00:00", "FUND_KNOWN_PRE_SIGNAL": True,
            })

    pd.DataFrame(sess_rows).to_csv(sessions_csv, index=False)
    pd.DataFrame(cand_rows).to_csv(cands_csv, index=False)
    summary = pal.update_prospective_paper_books(
        sessions_csv=sessions_csv,
        candidates_csv=cands_csv,
        paper_trades_csv=str(tmp_path / "paper_trades.csv"),
        paper_summary_json=str(tmp_path / "paper_summary.json"),
        nse_raw_dir=str(nse_dir),
        bse_raw_dir=str(bse_dir),
        bse_deliv_dir=str(tmp_path),
    )

    trades = pd.read_csv(tmp_path / "paper_trades.csv")
    aaa_sc_10 = trades[(trades["ARM"] == "ADDITIVE_SCORECARD") & (trades["COST_BPS"] == 10) & (trades["SYMBOL"] == "AAA")]
    # Strictly ONE position in AAA despite two trigger dates queued on 2026-12-01
    assert len(aaa_sc_10) == 1
    assert aaa_sc_10.iloc[0]["EXIT_REASON"] == "MOMENTUM_LOST"
    # Higher cost arm must earn strictly less than lower cost arm
    assert summary["arms"]["ADDITIVE_SCORECARD_25bp"]["total_pnl"] < summary["arms"]["ADDITIVE_SCORECARD_10bp"]["total_pnl"]
    # Observational interest coverage breakdown captures YES (AAA) and NO (BBB)
    assert summary["interest_coverage_observational"]["10bp"]["YES"]["n_trades"] == 1
    assert summary["decision_gate"]["target_opps"] == 100
    assert summary["decision_gate"]["target_weeks"] == 12
    assert "ALPHA_IC_TIEBREAK_10bp" in summary["arms"]
    assert "ALPHA_IC_TIEBREAK_25bp" in summary["arms"]


def test_ic_tiebreaker_neutral_on_missing():
    # Equal score group: baseline order is SYM_NO (Dec 8), SYM_UNK1 (Dec 7), SYM_YES (Dec 6), SYM_UNK2 (Dec 5)
    cands = pd.DataFrame([
        {"SYMBOL": "HIGHER_NO", "AI_WIN_PROBABILITY": 85.0, "TRIGGER_DATE": "2026-12-01", "INTEREST_COVERAGE_IMPROVING": "NO"},
        {"SYMBOL": "TIE_NO", "AI_WIN_PROBABILITY": 75.0, "TRIGGER_DATE": "2026-12-08", "INTEREST_COVERAGE_IMPROVING": "NO"},
        {"SYMBOL": "TIE_UNK1", "AI_WIN_PROBABILITY": 75.0, "TRIGGER_DATE": "2026-12-07", "INTEREST_COVERAGE_IMPROVING": "UNKNOWN"},
        {"SYMBOL": "TIE_YES", "AI_WIN_PROBABILITY": 75.0, "TRIGGER_DATE": "2026-12-06", "INTEREST_COVERAGE_IMPROVING": "YES"},
        {"SYMBOL": "TIE_UNK2", "AI_WIN_PROBABILITY": 75.0, "TRIGGER_DATE": "2026-12-05", "INTEREST_COVERAGE_IMPROVING": "UNKNOWN"},
    ])
    base = pal._sort_candidates_for_paper(cands, use_ic_tiebreaker=False)["SYMBOL"].tolist()
    assert base == ["HIGHER_NO", "TIE_NO", "TIE_UNK1", "TIE_YES", "TIE_UNK2"]

    tb = pal._sort_candidates_for_paper(cands, use_ic_tiebreaker=True)["SYMBOL"].tolist()
    # HIGHER_NO stays #1 (zero extra score points); TIE_YES swaps with TIE_NO; both UNKNOWN stay stationary
    assert tb == ["HIGHER_NO", "TIE_YES", "TIE_UNK1", "TIE_NO", "TIE_UNK2"]


def test_ic_tiebreaker_burst_selection(tmp_path):
    nse_dir = tmp_path / "nse_raw"
    bse_dir = tmp_path / "bse_raw"
    nse_dir.mkdir()
    bse_dir.mkdir()

    dates = ["2026-12-01", "2026-12-02", "2026-12-03"]
    syms = ["S_NO", "S_UNK1", "S_UNK2", "S_UNK3", "S_UNK4", "S_YES"]
    for d in dates:
        _write_nse_delivery(str(nse_dir), d, [{"SYMBOL": s, "OPEN": 100.0, "HIGH": 105.0, "LOW": 99.0, "CLOSE": 103.0} for s in syms])
        _write_bse_bhav(str(bse_dir), d, ["BSEX"])

    sessions_csv = str(tmp_path / "sessions.csv")
    cands_csv = str(tmp_path / "cands.csv")
    pd.DataFrame([
        {
            "SESSION_DATE": d, "CAPTURE_TS": f"{d}T19:00:00+05:30", "RUN_STATUS": "OK_CANDIDATES",
            "FEED_COMPLETE": True, "NSE_COUNT": 6, "NSE_MED20": 6.0, "BSE_COUNT": 1, "BSE_MED20": 1.0,
            "MODEL_FILE": "shadow_box_model.pkl", "MODEL_SHA256": "abc123", "MODEL_MTIME": "",
            "N_CANDIDATES": 6 if d == "2026-12-01" else 0, "SOURCE": "TEST",
        }
        for d in dates
    ]).to_csv(sessions_csv, index=False)

    # 6 equal-probability (75.0) candidates on Dec 1 -> max_daily_burst = 5 drops #6 in baseline (S_YES)
    # In baseline, top 5 are S_NO + 4 S_UNKs (if S_NO has newest trigger); IC tie-breaker promotes S_YES into slot 1, dropping S_NO!
    cands = []
    trigs = ["2026-11-30", "2026-11-29", "2026-11-28", "2026-11-27", "2026-11-26", "2026-11-25"]
    ics = ["NO", "UNKNOWN", "UNKNOWN", "UNKNOWN", "UNKNOWN", "YES"]
    for s, tr, ic in zip(syms, trigs, ics):
        cands.append({
            "SESSION_DATE": "2026-12-01", "CAPTURE_TS": "2026-12-01T19:00:00+05:30", "SYMBOL": s,
            "TRIGGER_DATE": tr, "EXCHANGE": "NSE", "CLOSE": 103.0, "AI_WIN_PROBABILITY": 75.0,
            "SIS": 0.8, "Whale_Density": 3.0, "Implied_Trades": 1000, "DELIV_PER": 60.0,
            "DELIVERY_TURNOVER": 5e7, "ATW": 30000, "ATR14": 2.0, "N_CONCURRENT": 6, "CROWDING_RISK": True,
            "ATW_SURGE_20D": 1.2, "DT_VENUE_PCT": 0.9, "CDH": 0.4,
            "SC_ATW": 0.01905, "SC_DT": -0.04688, "SC_CDH": -0.02923, "ADDITIVE_SCORE": -0.08166,
            "PASS_ALPHA_CONTROL": True, "PASS_SCORECARD": False, "PASS_LOW_ATW": True,
            "VETO_STATUS": "CLEAR",
            "INTEREST_COVERAGE_TREND": "improving" if ic == "YES" else ("deteriorating" if ic == "NO" else "UNKNOWN"),
            "INTEREST_COVERAGE_IMPROVING": ic, "FUND_CACHE_TS": "2026-11-30T10:00:00", "FUND_KNOWN_PRE_SIGNAL": ic != "UNKNOWN",
        })
    pd.DataFrame(cands).to_csv(cands_csv, index=False)
    pal.update_prospective_paper_books(
        sessions_csv=sessions_csv, candidates_csv=cands_csv,
        paper_trades_csv=str(tmp_path / "pt.csv"), paper_summary_json=str(tmp_path / "ps.json"),
        nse_raw_dir=str(nse_dir), bse_raw_dir=str(bse_dir), bse_deliv_dir=str(tmp_path),
    )
    pt = pd.read_csv(tmp_path / "pt.csv")
    ctrl_syms = set(pt[(pt["ARM"] == "ALPHA_CONTROL") & (pt["COST_BPS"] == 10)]["SYMBOL"])
    tb_syms = set(pt[(pt["ARM"] == "ALPHA_IC_TIEBREAK") & (pt["COST_BPS"] == 10)]["SYMBOL"])
    assert "S_NO" in ctrl_syms and "S_YES" not in ctrl_syms
    assert "S_YES" in tb_syms and "S_NO" not in tb_syms
    assert {"S_UNK1", "S_UNK2", "S_UNK3", "S_UNK4"}.issubset(tb_syms)


def test_alpha_table_renders_int_cov_column():
    import dash_app_v2  # noqa: F401
    from dash_pages.institutional_signals import alpha_table, SBIA_LEDGER
    comp = alpha_table(ledger_path=SBIA_LEDGER)
    rendered = str(comp)
    assert "INT. COV" in rendered
    assert "Alpha Model Score" in rendered
    assert "Unknown" in rendered
