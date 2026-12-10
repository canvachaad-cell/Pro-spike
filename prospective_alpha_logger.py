"""prospective_alpha_logger.py
================================================================================
Prospective Pre-Ledger Alpha Snapshot Logger & Frozen Paper Book Evaluator.

Captures the exact evening pre-ledger SBIA_ALPHA candidate set immediately before
update_sbia_ledger() filters/hydrates it, records session provenance (feed
completeness, model SHA-256, zero-candidate runs vs failures), freezes pre-entry
signal-close features (ATW_SURGE_20D, DT_VENUE_PCT, CDH, frozen Era-1 Additive
Scorecard, and pre-entry INTEREST_COVERAGE_IMPROVING), and evaluates the three
frozen paper arms (ALPHA_CONTROL, ADDITIVE_SCORECARD, ALPHA_LOW_ATW) side-by-side
at 10 bp and 25 bp per side using unfiltered base keys for MOMENTUM_LOST exits.
================================================================================
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from conviction_scorer import check_fcf_veto, check_pledge_veto

# Frozen Era-1 25 bp Additive Scorecard parameters (trained <= 2026-09-23)
SCORECARD_GRAND_MEAN = -0.0246
SCORECARD_ATW_CUTS = (0.9872, 1.3989)
SCORECARD_ATW_WEIGHTS = {0: 0.03571, 1: 0.01905, 2: -0.05471}
SCORECARD_DT_CUTS = (0.8999, 0.9601)
SCORECARD_DT_WEIGHTS = {0: -0.04809, 1: -0.04688, 2: 0.09456}
SCORECARD_CDH_CUTS = (0.3333, 0.6667)
SCORECARD_CDH_WEIGHTS = {0: 0.10035, 1: -0.02923, 2: -0.07334}

MIN_GATE_OPPS = 100
MIN_GATE_WEEKS = 12

DEFAULT_SESSIONS_CSV = os.path.join("data", "alpha_preledger_sessions.csv")
DEFAULT_CANDIDATES_CSV = os.path.join("data", "alpha_preledger_candidates.csv")
DEFAULT_PAPER_TRADES_CSV = os.path.join("data", "prospective_paper_trades.csv")
DEFAULT_PAPER_SUMMARY_JSON = os.path.join("data", "prospective_paper_summary.json")

SESSION_COLS = [
    "SESSION_DATE", "CAPTURE_TS", "RUN_STATUS", "FEED_COMPLETE",
    "NSE_COUNT", "NSE_MED20", "BSE_COUNT", "BSE_MED20",
    "MODEL_FILE", "MODEL_SHA256", "MODEL_MTIME", "N_CANDIDATES", "SOURCE",
]

CANDIDATE_COLS = [
    "SESSION_DATE", "CAPTURE_TS", "SYMBOL", "TRIGGER_DATE", "EXCHANGE",
    "CLOSE", "AI_WIN_PROBABILITY", "SIS", "Whale_Density", "Implied_Trades",
    "DELIV_PER", "DELIVERY_TURNOVER", "ATW", "ATR14", "N_CONCURRENT", "CROWDING_RISK",
    "ATW_SURGE_20D", "DT_VENUE_PCT", "CDH",
    "SC_ATW", "SC_DT", "SC_CDH", "ADDITIVE_SCORE",
    "PASS_ALPHA_CONTROL", "PASS_SCORECARD", "PASS_LOW_ATW",
    "VETO_STATUS", "INTEREST_COVERAGE_TREND", "INTEREST_COVERAGE_IMPROVING",
    "FUND_CACHE_TS", "FUND_KNOWN_PRE_SIGNAL",
]


def _norm_date_str(val: Any) -> str:
    dt = pd.to_datetime(val, format="mixed", errors="coerce")
    return dt.strftime("%Y-%m-%d") if pd.notna(dt) else ""


def _norm_id(v: Any) -> str | None:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    s = str(v).strip()
    return s[:-2] if s.endswith(".0") else s


def _parse_bse_date_series(series: pd.Series) -> pd.Series:
    raw = series.astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    out = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    for idx, val in raw.items():
        if len(val) == 8 and val.isdigit():
            fmt = "%Y%m%d" if val.startswith("20") else "%d%m%Y"
            try:
                out.at[idx] = pd.Timestamp(datetime.strptime(val, fmt))
            except ValueError:
                pass
    return out


def _get_model_provenance(model_path: str = "shadow_box_model.pkl") -> tuple[str, str, str]:
    if not os.path.exists(model_path):
        return model_path, "MISSING", ""
    h = hashlib.sha256()
    with open(model_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    mtime_iso = datetime.fromtimestamp(os.path.getmtime(model_path)).strftime("%Y-%m-%dT%H:%M:%S")
    return model_path, h.hexdigest()[:16], mtime_iso


def _bin_value(val: float, cuts: tuple[float, float]) -> int | None:
    if val is None or not np.isfinite(val):
        return None
    return 0 if val <= cuts[0] else (1 if val <= cuts[1] else 2)


def compute_additive_score(atw_surge: float, dt_venue_pct: float, cdh: float) -> dict[str, float]:
    """Compute decomposed frozen Era-1 25 bp additive scorecard score."""
    b_atw = _bin_value(atw_surge, SCORECARD_ATW_CUTS)
    b_dt = _bin_value(dt_venue_pct, SCORECARD_DT_CUTS)
    b_cdh = _bin_value(cdh, SCORECARD_CDH_CUTS)
    if b_atw is None or b_dt is None or b_cdh is None:
        return {"SC_ATW": np.nan, "SC_DT": np.nan, "SC_CDH": np.nan, "ADDITIVE_SCORE": np.nan}
    sc_atw = SCORECARD_ATW_WEIGHTS[b_atw]
    sc_dt = SCORECARD_DT_WEIGHTS[b_dt]
    sc_cdh = SCORECARD_CDH_WEIGHTS[b_cdh]
    return {
        "SC_ATW": sc_atw,
        "SC_DT": sc_dt,
        "SC_CDH": sc_cdh,
        "ADDITIVE_SCORE": round(SCORECARD_GRAND_MEAN + sc_atw + sc_dt + sc_cdh, 6),
    }


def _load_recent_raw_panels(
    cutoff_dt: pd.Timestamp,
    nse_raw_dir: str = os.path.join("data", "nse_raw"),
    bse_raw_dir: str = os.path.join("data", "bse_raw"),
    bse_deliv_dir: str = "data",
    min_dt: pd.Timestamp | None = None,
    max_files: int = 35,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load recent NSE delivery and BSE bhavcopy OHLC files up through cutoff_dt."""
    nse_files = sorted(glob.glob(os.path.join(nse_raw_dir, "nse_delivery_*.csv")))
    if min_dt is None:
        nse_files = [
            p for p in nse_files
            if (m := re.search(r"(\d{8})\.csv$", os.path.basename(p)))
            and pd.Timestamp(datetime.strptime(m.group(1), "%Y%m%d")) <= cutoff_dt + pd.Timedelta(days=3)
        ][-max_files:]
    else:
        nse_files = [
            p for p in nse_files
            if (m := re.search(r"(\d{8})\.csv$", os.path.basename(p)))
            and min_dt - pd.Timedelta(days=5) <= pd.Timestamp(datetime.strptime(m.group(1), "%Y%m%d")) <= cutoff_dt + pd.Timedelta(days=3)
        ]

    nse_cols = [
        "SYMBOL", "SERIES", "DATE1", "OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE",
        "CLOSE_PRICE", "TTL_TRD_QNTY", "TURNOVER_LACS", "NO_OF_TRADES", "DELIV_QTY",
    ]
    nse_frames = []
    for path in nse_files:
        df = pd.read_csv(path, low_memory=False)
        df.columns = [c.strip() for c in df.columns]
        if not set(nse_cols).issubset(df.columns):
            continue
        df = df[nse_cols].copy()
        df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip().str.upper()
        df["SERIES"] = df["SERIES"].astype(str).str.strip().str.upper()
        df = df[df["SERIES"] == "EQ"]
        if df.empty:
            continue
        df["DATE"] = pd.to_datetime(df["DATE1"].astype(str).str.strip(), format="%d-%b-%Y", errors="coerce")
        df = df[df["DATE"].notna() & (df["DATE"] <= cutoff_dt)]
        if min_dt is not None:
            df = df[df["DATE"] >= min_dt]
        if df.empty:
            continue
        for c in ["OPEN_PRICE", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "TTL_TRD_QNTY", "TURNOVER_LACS", "NO_OF_TRADES", "DELIV_QTY"]:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["OPEN"] = df["OPEN_PRICE"]
        df["HIGH"] = df["HIGH_PRICE"]
        df["LOW"] = df["LOW_PRICE"]
        df["CLOSE"] = df["CLOSE_PRICE"]
        df["VOLUME"] = df["TTL_TRD_QNTY"]
        df["ATW_RS"] = (df["TURNOVER_LACS"] * 1e5) / df["NO_OF_TRADES"].replace(0, np.nan)
        df["DELIV_RUPEES"] = df["DELIV_QTY"] * df["CLOSE"]
        nse_frames.append(df[["SYMBOL", "DATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME", "ATW_RS", "DELIV_RUPEES"]])

    nse = pd.concat(nse_frames, ignore_index=True).drop_duplicates(["SYMBOL", "DATE"], keep="last") if nse_frames else pd.DataFrame()

    bse_files = sorted(glob.glob(os.path.join(bse_raw_dir, "bse_bhav_*.csv")))
    if min_dt is None:
        bse_files = [
            p for p in bse_files
            if (m := re.search(r"(\d{8})\.csv$", os.path.basename(p)))
            and pd.Timestamp(datetime.strptime(m.group(1), "%Y%m%d")) <= cutoff_dt + pd.Timedelta(days=3)
        ][-max_files:]
    else:
        bse_files = [
            p for p in bse_files
            if (m := re.search(r"(\d{8})\.csv$", os.path.basename(p)))
            and min_dt - pd.Timedelta(days=5) <= pd.Timestamp(datetime.strptime(m.group(1), "%Y%m%d")) <= cutoff_dt + pd.Timedelta(days=3)
        ]

    bse_req = ["BizDt", "FinInstrmId", "TckrSymb", "OpnPric", "HghPric", "LwPric", "ClsPric", "TtlTradgVol", "TtlTrfVal", "TtlNbOfTxsExctd"]
    bse_frames = []
    for path in bse_files:
        df = pd.read_csv(path, low_memory=False)
        df.columns = [c.strip() for c in df.columns]
        if not set(bse_req).issubset(df.columns):
            continue
        df = df[bse_req].copy()
        df["DATE"] = pd.to_datetime(df["BizDt"], errors="coerce")
        df = df[df["DATE"].notna() & (df["DATE"] <= cutoff_dt)]
        if min_dt is not None:
            df = df[df["DATE"] >= min_dt]
        if df.empty:
            continue
        df["SCRIP"] = df["FinInstrmId"].apply(_norm_id)
        df["SYMBOL"] = df["TckrSymb"].astype(str).str.strip().str.upper()
        for c in ["OpnPric", "HghPric", "LwPric", "ClsPric", "TtlTradgVol", "TtlTrfVal", "TtlNbOfTxsExctd"]:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df["OPEN"] = df["OpnPric"]
        df["HIGH"] = df["HghPric"]
        df["LOW"] = df["LwPric"]
        df["CLOSE"] = df["ClsPric"]
        df["VOLUME"] = df["TtlTradgVol"]
        df["ATW_RS"] = df["TtlTrfVal"] / df["TtlNbOfTxsExctd"].replace(0, np.nan)
        bse_frames.append(df[["SYMBOL", "SCRIP", "DATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME", "ATW_RS"]])

    bse = pd.concat(bse_frames, ignore_index=True).drop_duplicates(["SCRIP", "DATE"], keep="last") if bse_frames else pd.DataFrame()
    if not bse.empty:
        bdel_files = sorted(glob.glob(os.path.join(bse_deliv_dir, "bse_delivery_*.csv")))
        bdel_files = bdel_files[-(max_files + 5):] if min_dt is None else bdel_files
        bdel_frames = []
        for path in bdel_files:
            d = pd.read_csv(path, low_memory=False)
            d.columns = [c.strip() for c in d.columns]
            if not {"DATE", "SYMBOL", "DELIV_QTY"}.issubset(d.columns):
                continue
            d = d.copy()
            d["DATE_DT"] = _parse_bse_date_series(d["DATE"])
            d = d[d["DATE_DT"].notna() & (d["DATE_DT"] <= cutoff_dt)]
            if d.empty:
                continue
            d["SCRIP"] = d["SYMBOL"].apply(_norm_id)
            d["DELIV_QTY"] = pd.to_numeric(d["DELIV_QTY"], errors="coerce")
            bdel_frames.append(d[["SCRIP", "DATE_DT", "DELIV_QTY"]])
        if bdel_frames:
            bdel = pd.concat(bdel_frames, ignore_index=True).drop_duplicates(["SCRIP", "DATE_DT"], keep="last")
            bse = bse.merge(bdel, left_on=["SCRIP", "DATE"], right_on=["SCRIP", "DATE_DT"], how="left")
            bse["DELIV_RUPEES"] = bse["DELIV_QTY"] * bse["CLOSE"]
        else:
            bse["DELIV_RUPEES"] = np.nan

    for panel, key in [(nse, "SYMBOL"), (bse, "SCRIP")]:
        if panel.empty:
            continue
        panel.sort_values([key, "DATE"], inplace=True)
        panel.reset_index(drop=True, inplace=True)
        prev_c = panel.groupby(key)["CLOSE"].shift(1)
        tr = pd.concat(
            [panel["HIGH"] - panel["LOW"], (panel["HIGH"] - prev_c).abs(), (panel["LOW"] - prev_c).abs()],
            axis=1,
        ).max(axis=1)
        panel["_TR"] = tr
        panel["ATR14"] = panel.groupby(key)["_TR"].rolling(14, min_periods=1).mean().reset_index(level=0, drop=True)
        rng = panel["HIGH"] - panel["LOW"]
        panel["CDH"] = np.where(rng > 0, (panel["CLOSE"] - panel["LOW"]) / rng, np.nan)
        panel["MED20_ATW"] = (
            panel.groupby(key)["ATW_RS"].rolling(20, min_periods=15).median().reset_index(level=0, drop=True).groupby(panel[key]).shift(1)
        )
        panel["ATW_SURGE_20D"] = np.where(panel["MED20_ATW"] > 0, panel["ATW_RS"] / panel["MED20_ATW"], np.nan)
        panel.drop(columns=["_TR"], inplace=True)

    return nse, bse


def _compute_feed_completeness(
    session_dt: pd.Timestamp,
    latest_df: pd.DataFrame,
    nse: pd.DataFrame,
    bse: pd.DataFrame,
) -> dict[str, Any]:
    """Check whether NSE and BSE counts on session_dt reach >= 90% of trailing 20d median."""
    nse_cnt_live = int((latest_df["EXCHANGE"] == "NSE").sum()) if (not latest_df.empty and "EXCHANGE" in latest_df.columns) else 0
    bse_cnt_live = int((latest_df["EXCHANGE"] == "BSE").sum()) if (not latest_df.empty and "EXCHANGE" in latest_df.columns) else 0

    nse_cnt = int(nse[nse["DATE"] == session_dt]["SYMBOL"].nunique()) if not nse.empty else nse_cnt_live
    bse_cnt = int(bse[bse["DATE"] == session_dt]["SCRIP"].nunique()) if not bse.empty else bse_cnt_live
    if nse_cnt == 0 and nse_cnt_live > 0:
        nse_cnt = nse_cnt_live
    if bse_cnt == 0 and bse_cnt_live > 0:
        bse_cnt = bse_cnt_live

    nse_hist = nse[nse["DATE"] < session_dt].groupby("DATE")["SYMBOL"].nunique().tail(20) if not nse.empty else pd.Series(dtype=float)
    bse_hist = bse[bse["DATE"] < session_dt].groupby("DATE")["SCRIP"].nunique().tail(20) if not bse.empty else pd.Series(dtype=float)
    nse_med20 = float(nse_hist.median()) if len(nse_hist) >= 10 else float(nse_cnt or 1)
    bse_med20 = float(bse_hist.median()) if len(bse_hist) >= 10 else float(bse_cnt or 1)

    n_ok = nse_med20 > 0 and nse_cnt >= 0.90 * nse_med20
    b_ok = bse_med20 > 0 and bse_cnt >= 0.90 * bse_med20
    return {
        "FEED_COMPLETE": bool(n_ok and b_ok),
        "NSE_COUNT": nse_cnt,
        "NSE_MED20": round(nse_med20, 1),
        "BSE_COUNT": bse_cnt,
        "BSE_MED20": round(bse_med20, 1),
    }


def _load_pre_signal_fundamental_info(
    sym: str,
    signal_close_epoch: float,
    cache_paths: tuple[str, ...] = (
        os.path.join("data", "fundamental_cache.json"),
        os.path.join("data", "fundamental_analysis_cache.json"),
    ),
    caches: list[dict] | None = None,
) -> dict[str, Any]:
    """Read veto status and interest_coverage_trend strictly from pre-signal cached records."""
    best_body = None
    best_ts = None
    any_body = None
    any_ts = None

    loaded = caches if caches is not None else []
    if caches is None:
        for cp in cache_paths:
            if os.path.exists(cp):
                with open(cp, "r", encoding="utf-8") as f:
                    loaded.append(json.load(f))

    for payload in loaded:
        rec = payload.get(sym)
        if not isinstance(rec, dict):
            continue
        ts_val = rec.get("ts")
        body = rec.get("data", rec)
        if not isinstance(body, dict) or body.get("error"):
            continue
        if ts_val is not None:
            try:
                ts_f = float(ts_val)
            except (TypeError, ValueError):
                ts_f = None
        else:
            ts_f = None
        if any_body is None:
            any_body, any_ts = body, ts_f
        if ts_f is not None and ts_f <= signal_close_epoch:
            if best_ts is None or ts_f > best_ts:
                best_body, best_ts = body, ts_f

    if best_body is None:
        ts_str = datetime.fromtimestamp(any_ts).strftime("%Y-%m-%dT%H:%M:%S") if any_ts else ""
        return {
            "VETO_STATUS": "UNKNOWN",
            "INTEREST_COVERAGE_TREND": "UNKNOWN",
            "INTEREST_COVERAGE_IMPROVING": "UNKNOWN",
            "FUND_CACHE_TS": ts_str,
            "FUND_KNOWN_PRE_SIGNAL": False,
        }

    pledge = best_body.get("pledge_trend") or []
    latest_pledge = pledge[-1] if pledge else None
    pr = check_pledge_veto(latest_pledge, best_body.get("pledge_direction"))
    fr = check_fcf_veto(best_body.get("fcf_pat_ratio"), best_body.get("sector_type") == "financial")
    if pr.status == "VETO_TRIGGERED" or fr.status == "VETO_TRIGGERED":
        v_stat = "VETO_TRIGGERED"
    elif pr.status == "UNVERIFIED" or fr.status == "UNVERIFIED":
        v_stat = "UNVERIFIED"
    else:
        v_stat = "CLEAR"

    ic_trend = best_body.get("interest_coverage_trend")
    if ic_trend is None:
        ic_str, ic_imp = "UNKNOWN", "UNKNOWN"
    else:
        ic_str = str(ic_trend).strip().lower()
        ic_imp = "YES" if ic_str == "improving" else "NO"

    return {
        "VETO_STATUS": v_stat,
        "INTEREST_COVERAGE_TREND": ic_str,
        "INTEREST_COVERAGE_IMPROVING": ic_imp,
        "FUND_CACHE_TS": datetime.fromtimestamp(best_ts).strftime("%Y-%m-%dT%H:%M:%S") if best_ts else "",
        "FUND_KNOWN_PRE_SIGNAL": True,
    }


def _upsert_csv_by_date(
    path: str,
    new_df: pd.DataFrame,
    date_col: str,
    cols: list[str],
    sort_cols: list[str],
    target_date: str | None = None,
) -> pd.DataFrame:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        old_df = pd.read_csv(path, dtype=str)
        target_dates = {target_date} if target_date else (
            set(new_df[date_col].dropna().astype(str)) if not new_df.empty else set()
        )
        if not old_df.empty and target_dates:
            old_df = old_df[~old_df[date_col].astype(str).isin(target_dates)].copy()
        if old_df.empty:
            combined = new_df.copy()
        elif new_df.empty:
            combined = old_df.copy()
        else:
            combined = pd.concat([old_df, new_df], ignore_index=True)
    else:
        combined = new_df.copy()

    for c in cols:
        if c not in combined.columns:
            combined[c] = np.nan
    combined = combined[cols]
    if not combined.empty and sort_cols:
        combined = combined.sort_values(sort_cols).reset_index(drop=True)
    combined.to_csv(path, index=False)
    return combined


def capture_preledger_snapshot(
    preledger_watchlist: pd.DataFrame,
    latest_prices_df: pd.DataFrame,
    session_date: Any,
    sessions_csv: str = DEFAULT_SESSIONS_CSV,
    candidates_csv: str = DEFAULT_CANDIDATES_CSV,
    model_path: str = "shadow_box_model.pkl",
    nse_raw_dir: str = os.path.join("data", "nse_raw"),
    bse_raw_dir: str = os.path.join("data", "bse_raw"),
    bse_deliv_dir: str = "data",
    fund_cache_paths: tuple[str, ...] = (
        os.path.join("data", "fundamental_cache.json"),
        os.path.join("data", "fundamental_analysis_cache.json"),
    ),
) -> tuple[dict[str, Any], pd.DataFrame]:
    """Capture the exact pre-ledger evening Alpha snapshot and knowable features."""
    sess_dt = pd.to_datetime(session_date, format="mixed", errors="coerce")
    if pd.isna(sess_dt):
        raise ValueError(f"Invalid session_date for pre-ledger capture: {session_date!r}")
    sess_dt = sess_dt.normalize()
    sess_str = sess_dt.strftime("%Y-%m-%d")
    capture_ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S+05:30")
    signal_close_epoch = (sess_dt + pd.Timedelta(hours=15, minutes=30)).timestamp()

    df_live = latest_prices_df.copy() if latest_prices_df is not None else pd.DataFrame()
    if not df_live.empty and "DATE" in df_live.columns:
        df_live["DATE_DT"] = pd.to_datetime(df_live["DATE"], format="mixed", errors="coerce").dt.normalize()
        df_live = df_live[df_live["DATE_DT"] == sess_dt].copy()
        df_live["SYMBOL"] = df_live["SYMBOL"].astype(str).str.strip().str.upper()

    nse, bse = _load_recent_raw_panels(
        sess_dt, nse_raw_dir=nse_raw_dir, bse_raw_dir=bse_raw_dir, bse_deliv_dir=bse_deliv_dir
    )
    feed = _compute_feed_completeness(sess_dt, df_live, nse, bse)
    model_file, model_sha, model_mtime = _get_model_provenance(model_path)

    # Venue liquidity percentile rank on session_date
    dt_pct_map: dict[tuple[str, str], float] = {}
    if not df_live.empty and {"SYMBOL", "EXCHANGE", "DELIVERY_TURNOVER"}.issubset(df_live.columns):
        df_live["DT_NUM"] = pd.to_numeric(df_live["DELIVERY_TURNOVER"], errors="coerce")
        df_live["DT_VENUE_PCT"] = df_live.groupby("EXCHANGE")["DT_NUM"].rank(pct=True)
        for r in df_live.itertuples(index=False):
            dt_pct_map[(r.SYMBOL, str(r.EXCHANGE).strip().upper())] = float(r.DT_VENUE_PCT) if pd.notna(r.DT_VENUE_PCT) else np.nan

    nse_day = nse[nse["DATE"] == sess_dt].set_index("SYMBOL") if not nse.empty else pd.DataFrame()
    bse_day = bse[bse["DATE"] == sess_dt].drop_duplicates("SYMBOL").set_index("SYMBOL") if not bse.empty else pd.DataFrame()

    loaded_caches = []
    for cp in fund_cache_paths:
        if os.path.exists(cp):
            with open(cp, "r", encoding="utf-8") as f:
                loaded_caches.append(json.load(f))

    n_cand = 0 if preledger_watchlist is None else len(preledger_watchlist)
    if not feed["FEED_COMPLETE"]:
        run_status = "INCOMPLETE_FEED"
    elif n_cand > 0:
        run_status = "OK_CANDIDATES"
    else:
        run_status = "OK_ZERO_CANDIDATES"

    sess_row = {
        "SESSION_DATE": sess_str,
        "CAPTURE_TS": capture_ts,
        "RUN_STATUS": run_status,
        "FEED_COMPLETE": feed["FEED_COMPLETE"],
        "NSE_COUNT": feed["NSE_COUNT"],
        "NSE_MED20": feed["NSE_MED20"],
        "BSE_COUNT": feed["BSE_COUNT"],
        "BSE_MED20": feed["BSE_MED20"],
        "MODEL_FILE": model_file,
        "MODEL_SHA256": model_sha,
        "MODEL_MTIME": model_mtime,
        "N_CANDIDATES": n_cand,
        "SOURCE": "LIVE_PRELEDGER_HOOK",
    }
    _upsert_csv_by_date(
        sessions_csv, pd.DataFrame([sess_row]), date_col="SESSION_DATE",
        cols=SESSION_COLS, sort_cols=["SESSION_DATE"], target_date=sess_str,
    )

    cand_rows = []
    if preledger_watchlist is not None and not preledger_watchlist.empty:
        for _, row in preledger_watchlist.iterrows():
            sym = str(row["SYMBOL"]).strip().upper()
            trig_str = _norm_date_str(row["DATE"])
            exch = str(row.get("EXCHANGE", "NSE")).strip().upper()

            atw_surge, cdh, atr14_raw = np.nan, np.nan, np.nan
            v_day = nse_day if exch == "NSE" else bse_day
            if not v_day.empty and sym in v_day.index:
                vrow = v_day.loc[sym]
                if isinstance(vrow, pd.DataFrame):
                    vrow = vrow.iloc[0]
                atw_surge = float(vrow["ATW_SURGE_20D"]) if pd.notna(vrow["ATW_SURGE_20D"]) else np.nan
                cdh = float(vrow["CDH"]) if pd.notna(vrow["CDH"]) else np.nan
                atr14_raw = float(vrow["ATR14"]) if pd.notna(vrow["ATR14"]) else np.nan

            atr14_val = pd.to_numeric(row.get("ATR14"), errors="coerce")
            if not np.isfinite(atr14_val) or atr14_val <= 0:
                atr14_val = atr14_raw

            dt_pct = dt_pct_map.get((sym, exch), np.nan)
            sc = compute_additive_score(atw_surge, dt_pct, cdh)
            fund_info = _load_pre_signal_fundamental_info(sym, signal_close_epoch, caches=loaded_caches)

            pass_sc = bool(np.isfinite(sc["ADDITIVE_SCORE"]) and sc["ADDITIVE_SCORE"] > 0.0)
            pass_atw = bool(np.isfinite(atw_surge) and atw_surge <= 2.0)

            cand_rows.append({
                "SESSION_DATE": sess_str,
                "CAPTURE_TS": capture_ts,
                "SYMBOL": sym,
                "TRIGGER_DATE": trig_str,
                "EXCHANGE": exch,
                "CLOSE": row.get("CLOSE", np.nan),
                "AI_WIN_PROBABILITY": row.get("AI_WIN_PROBABILITY", np.nan),
                "SIS": row.get("SIS", np.nan),
                "Whale_Density": row.get("Whale_Density", np.nan),
                "Implied_Trades": row.get("Implied_Trades", np.nan),
                "DELIV_PER": row.get("DELIV_PER", np.nan),
                "DELIVERY_TURNOVER": row.get("DELIVERY_TURNOVER", np.nan),
                "ATW": row.get("ATW", np.nan),
                "ATR14": atr14_val,
                "N_CONCURRENT": row.get("N_CONCURRENT", np.nan),
                "CROWDING_RISK": row.get("CROWDING_RISK", False),
                "ATW_SURGE_20D": round(atw_surge, 6) if np.isfinite(atw_surge) else np.nan,
                "DT_VENUE_PCT": round(dt_pct, 6) if np.isfinite(dt_pct) else np.nan,
                "CDH": round(cdh, 6) if np.isfinite(cdh) else np.nan,
                **sc,
                "PASS_ALPHA_CONTROL": True,
                "PASS_SCORECARD": pass_sc,
                "PASS_LOW_ATW": pass_atw,
                **fund_info,
            })

    cand_df = pd.DataFrame(cand_rows, columns=CANDIDATE_COLS)
    if cand_rows or os.path.exists(candidates_csv):
        _upsert_csv_by_date(
            candidates_csv, cand_df, date_col="SESSION_DATE",
            cols=CANDIDATE_COLS, sort_cols=["SESSION_DATE", "AI_WIN_PROBABILITY", "SYMBOL"],
            target_date=sess_str,
        )
    elif not os.path.exists(candidates_csv):
        os.makedirs(os.path.dirname(candidates_csv), exist_ok=True)
        cand_df.to_csv(candidates_csv, index=False)

    print(f"[PROSPECTIVE] Logged {run_status} for {sess_str} ({n_cand} pre-ledger candidates; feed_complete={feed['FEED_COMPLETE']}).")
    return sess_row, cand_df


def _is_bar_tradable(bar: dict | None) -> bool:
    if bar is None:
        return False
    o, h, l, c, v = bar["OPEN"], bar["HIGH"], bar["LOW"], bar["CLOSE"], bar["VOLUME"]
    return bool(np.isfinite(o) and o > 0 and np.isfinite(c) and c > 0 and np.isfinite(h) and np.isfinite(l) and not (h <= l and v <= 0))


def _is_exit_tradable(bar: dict | None) -> bool:
    if bar is None:
        return False
    o, h, l, c, v = bar["OPEN"], bar["HIGH"], bar["LOW"], bar["CLOSE"], bar["VOLUME"]
    return bool(np.isfinite(o) and o > 0 and np.isfinite(c) and c > 0 and np.isfinite(h) and np.isfinite(l) and v > 0 and h > l)


def _moving_block_ci_weekly(eq_arm: pd.DataFrame, eq_ctrl: pd.DataFrame, n_boot: int = 2000, seed: int = 42) -> dict[str, Any]:
    if eq_arm.empty or eq_ctrl.empty or len(eq_arm) != len(eq_ctrl):
        return {"n_weeks": 0, "ci_lo": None, "ci_hi": None, "mean_wk_diff": None}
    df = pd.DataFrame({
        "DATE": pd.to_datetime(eq_arm["DATE"]),
        "EQ_ARM": eq_arm["EQUITY"].values,
        "EQ_CTRL": eq_ctrl["EQUITY"].values,
    })
    df["WEEK"] = df["DATE"].dt.to_period("W-SUN").astype(str)
    df["DEQ_ARM"] = np.diff(np.concatenate([[1_000_000.0], df["EQ_ARM"].values]))
    df["DEQ_CTRL"] = np.diff(np.concatenate([[1_000_000.0], df["EQ_CTRL"].values]))
    wk = df.groupby("WEEK", sort=False)[["DEQ_ARM", "DEQ_CTRL"]].sum()
    diffs = (wk["DEQ_ARM"] - wk["DEQ_CTRL"]).values
    n_w = len(diffs)
    if n_w < 2:
        return {"n_weeks": int(n_w), "ci_lo": None, "ci_hi": None, "mean_wk_diff": round(float(np.mean(diffs)), 2) if n_w == 1 else None}
    blocks = [diffs[i:i + 2] for i in range(n_w - 1)]
    n_pick = max(1, (n_w + 1) // 2)
    rng = np.random.default_rng(seed)
    boot = [float(np.mean(np.concatenate([blocks[k] for k in rng.integers(0, len(blocks), size=n_pick)])[:n_w])) for _ in range(n_boot)]
    return {
        "n_weeks": int(n_w),
        "mean_wk_diff": round(float(np.mean(diffs)), 2),
        "ci_lo": round(float(np.percentile(boot, 2.5)), 2),
        "ci_hi": round(float(np.percentile(boot, 97.5)), 2),
    }


def _sort_candidates_for_paper(cands: pd.DataFrame, use_ic_tiebreaker: bool = False) -> pd.DataFrame:
    """Sort candidates deterministically by AI_WIN_PROBABILITY desc, TRIGGER_DATE desc, SYMBOL asc.

    When use_ic_tiebreaker=True, within equal-AI_WIN_PROBABILITY groups only rows whose
    pre-signal interest coverage trend is known ('YES' vs 'NO') are reordered ('YES' first);
    'UNKNOWN' rows remain stationary in their baseline slots so missing data stays neutral.
    """
    ordered = cands.sort_values(["AI_WIN_PROBABILITY", "TRIGGER_DATE", "SYMBOL"], ascending=[False, False, True]).reset_index(drop=True)
    if not use_ic_tiebreaker or ordered.empty or "INTEREST_COVERAGE_IMPROVING" not in ordered.columns:
        return ordered

    rows = ordered.to_dict("records")
    n = len(rows)
    i = 0
    while i < n:
        p_i = round(float(rows[i]["AI_WIN_PROBABILITY"]), 8) if pd.notna(rows[i]["AI_WIN_PROBABILITY"]) else np.nan
        j = i + 1
        while j < n:
            p_j = round(float(rows[j]["AI_WIN_PROBABILITY"]), 8) if pd.notna(rows[j]["AI_WIN_PROBABILITY"]) else np.nan
            if p_j != p_i:
                break
            j += 1
        if j - i > 1:
            known_pos = [
                k for k in range(i, j)
                if str(rows[k].get("INTEREST_COVERAGE_IMPROVING", "UNKNOWN")) in {"YES", "NO"}
            ]
            if len(known_pos) > 1:
                known_sorted = sorted(
                    (rows[k] for k in known_pos),
                    key=lambda r: 0 if str(r.get("INTEREST_COVERAGE_IMPROVING")) == "YES" else 1,
                )
                for pos, new_row in zip(known_pos, known_sorted):
                    rows[pos] = new_row
        i = j
    return pd.DataFrame(rows)


def _replay_frozen_arm(
    arm_name: str,
    pass_col: str,
    cost_bps: float,
    sim_dates: list[pd.Timestamp],
    sess_map: dict[pd.Timestamp, dict],
    cands_by_date: dict[pd.Timestamp, pd.DataFrame],
    base_keys_by_date: dict[pd.Timestamp, set],
    nse_lu: dict,
    bse_lu: dict,
    use_ic_tiebreaker: bool = False,
    starting_capital: float = 1_000_000.0,
    risk_pct: float = 0.0030,
) -> dict[str, Any]:
    """Replay one frozen prospective paper arm with next-open fills, 1-stock limit, and unfiltered exits."""
    cost_rate = cost_bps / 10_000.0
    cash = starting_capital
    positions = []
    closed_trades = []
    all_past_entries = set()
    cooldown_until: dict[str, pd.Timestamp] = {}
    queued = []
    eq_rows = []

    for idx_dt, dt in enumerate(sim_dates):
        sess = sess_map.get(dt, {})
        # 1. Open exits (queued MOMENTUM_LOST or gap SL/TP)
        rem_morning = []
        for pos in positions:
            bar = nse_lu.get((pos["SYMBOL"], dt)) if pos["EXCHANGE"] == "NSE" else bse_lu.get((pos["SYMBOL"], dt))
            if not _is_exit_tradable(bar):
                rem_morning.append(pos)
                continue
            o = bar["OPEN"]
            if pos["MOMENTUM_QUEUED"]:
                ex_px, reason = o, "MOMENTUM_LOST"
            elif o <= pos["STOP_LOSS"]:
                ex_px, reason = o, "HIT_SL_GAP"
            elif o >= pos["TAKE_PROFIT"]:
                ex_px, reason = o, "HIT_TP_GAP"
            else:
                rem_morning.append((pos, bar))
                continue

            gross = (ex_px - pos["ENTRY_PRICE"]) * pos["SHARES"]
            ex_cost = ex_px * pos["SHARES"] * cost_rate
            net_pnl = gross - pos["ENTRY_COST"] - ex_cost
            net_r = net_pnl / (pos["SHARES"] * pos["D_RISK"])
            cash += (ex_px * pos["SHARES"]) - ex_cost
            if reason.startswith("HIT_SL") or net_pnl < 0:
                cooldown_until[pos["SYMBOL"]] = dt
            closed_trades.append({
                **pos, "ARM": arm_name, "COST_BPS": int(cost_bps),
                "EXIT_DATE": dt.strftime("%Y-%m-%d"), "EXIT_PRICE": ex_px,
                "EXIT_REASON": reason, "NET_PNL": round(net_pnl, 2), "NET_R": round(net_r, 4),
            })

        open_val = 0.0
        for item in rem_morning:
            p = item[0] if isinstance(item, tuple) else item
            b = item[1] if isinstance(item, tuple) else (nse_lu.get((p["SYMBOL"], dt)) if p["EXCHANGE"] == "NSE" else bse_lu.get((p["SYMBOL"], dt)))
            px = b["OPEN"] if (b and np.isfinite(b["OPEN"]) and b["OPEN"] > 0) else p["LAST_CLOSE"]
            open_val += p["SHARES"] * px
        opening_eq = cash + open_val

        # 2. Queued next-open buys (enforce strict 1 active position per symbol)
        active_morn = {(p[0]["SYMBOL"] if isinstance(p, tuple) else p["SYMBOL"]) for p in rem_morning}
        reqs = []
        for q in queued:
            sym = q["SYMBOL"]
            if sym in active_morn:
                continue
            bar = nse_lu.get((sym, dt)) if q["EXCHANGE"] == "NSE" else bse_lu.get((sym, dt))
            if not _is_bar_tradable(bar):
                continue
            fill_o = bar["OPEN"]
            atr = q["ATR14"]
            if not (np.isfinite(atr) and atr > 0 and np.isfinite(fill_o) and fill_o > 0):
                continue
            d_risk = 2.0 * atr
            sh = max(0.0, min((opening_eq * risk_pct) / d_risk, (opening_eq * 0.10) / (fill_o * (1.0 + cost_rate))))
            outlay = sh * fill_o * (1.0 + cost_rate)
            if outlay > 0:
                reqs.append((q, sh, outlay, fill_o, d_risk, bar))
                active_morn.add(sym)

        tot_out = sum(x[2] for x in reqs)
        scale = min(1.0, cash / tot_out) if (tot_out > cash and cash > 0) else (0.0 if cash <= 0 else 1.0)
        for q, sh, _, fill_o, d_risk, bar in reqs:
            if scale <= 0:
                continue
            shares = sh * scale
            notional = shares * fill_o
            entry_cost = notional * cost_rate
            if notional + entry_cost > cash + 1e-6:
                continue
            cash -= (notional + entry_cost)
            all_past_entries.add((q["SYMBOL"], q["TRIGGER_DATE"]))
            pos_new = {
                "SYMBOL": q["SYMBOL"],
                "TRIGGER_DATE": q["TRIGGER_DATE"],
                "SIGNAL_DATE": q["SIGNAL_DATE"],
                "ENTRY_DATE": dt.strftime("%Y-%m-%d"),
                "EXCHANGE": q["EXCHANGE"],
                "ENTRY_PRICE": fill_o,
                "LAST_CLOSE": bar["CLOSE"],
                "D_RISK": d_risk,
                "STOP_LOSS": fill_o - d_risk,
                "TAKE_PROFIT": fill_o + 2.0 * d_risk,
                "SHARES": shares,
                "ENTRY_COST": entry_cost,
                "MOMENTUM_QUEUED": False,
                "INTEREST_COVERAGE_IMPROVING": q["INTEREST_COVERAGE_IMPROVING"],
            }
            rem_morning.append((pos_new, bar))
        queued = []

        # 3. Intraday SL/TP & close MOMENTUM_LOST on unfiltered base key set
        surv = []
        base_keys = base_keys_by_date.get(dt, set())
        sess_run_ok = str(sess.get("RUN_STATUS", "")) in {"OK_CANDIDATES", "OK_ZERO_CANDIDATES"}
        for item in rem_morning:
            if not isinstance(item, tuple):
                surv.append(item)
                continue
            pos, bar = item
            pos["LAST_CLOSE"] = bar["CLOSE"]
            if _is_exit_tradable(bar):
                hit_sl = bar["LOW"] <= pos["STOP_LOSS"]
                hit_tp = bar["HIGH"] >= pos["TAKE_PROFIT"]
                if hit_sl:
                    ex_px, reason = pos["STOP_LOSS"], "HIT_SL"
                elif hit_tp:
                    ex_px, reason = pos["TAKE_PROFIT"], "HIT_TP"
                else:
                    ex_px, reason = None, None
                if reason is not None:
                    gross = (ex_px - pos["ENTRY_PRICE"]) * pos["SHARES"]
                    ex_cost = ex_px * pos["SHARES"] * cost_rate
                    net_pnl = gross - pos["ENTRY_COST"] - ex_cost
                    net_r = net_pnl / (pos["SHARES"] * pos["D_RISK"])
                    cash += (ex_px * pos["SHARES"]) - ex_cost
                    if reason == "HIT_SL":
                        cooldown_until[pos["SYMBOL"]] = dt
                    closed_trades.append({
                        **pos, "ARM": arm_name, "COST_BPS": int(cost_bps),
                        "EXIT_DATE": dt.strftime("%Y-%m-%d"), "EXIT_PRICE": ex_px,
                        "EXIT_REASON": reason, "NET_PNL": round(net_pnl, 2), "NET_R": round(net_r, 4),
                    })
                    continue

            # Only check MOMENTUM_LOST when session ran completely AND had non-empty base keys (mirroring ledger_manager)
            if sess_run_ok and len(base_keys) > 0 and not pos["MOMENTUM_QUEUED"]:
                trig_dt = pd.Timestamp(pos["TRIGGER_DATE"])
                if (pos["SYMBOL"], pos["TRIGGER_DATE"]) not in base_keys and (dt - trig_dt).days >= 10:
                    pos["MOMENTUM_QUEUED"] = True
            surv.append(pos)
        positions = surv

        mkt_val = sum(p["SHARES"] * p["LAST_CLOSE"] for p in positions)
        eq_rows.append({"DATE": dt.strftime("%Y-%m-%d"), "EQUITY": cash + mkt_val})

        # 4. Queue next-open entries at close dt
        if idx_dt + 1 >= len(sim_dates):
            continue
        if not bool(sess.get("FEED_COMPLETE", False)):
            continue
        cands = cands_by_date.get(dt)
        if cands is None or cands.empty:
            continue

        active_close = {p["SYMBOL"] for p in positions}
        queued_syms = set()
        burst = 0
        cands_ordered = _sort_candidates_for_paper(cands, use_ic_tiebreaker=use_ic_tiebreaker)
        for r in cands_ordered.itertuples(index=False):
            sym = str(r.SYMBOL)
            trig = str(r.TRIGGER_DATE)
            if sym in active_close or sym in queued_syms:
                continue
            if (sym, trig) in all_past_entries:
                continue
            last_l = cooldown_until.get(sym)
            if last_l is not None and (dt - last_l).days < 14:
                continue
            if burst >= 5:
                continue
            if not bool(getattr(r, pass_col, False)):
                continue
            atr_val = pd.to_numeric(getattr(r, "ATR14", np.nan), errors="coerce")
            queued.append({
                "SYMBOL": sym,
                "TRIGGER_DATE": trig,
                "SIGNAL_DATE": dt.strftime("%Y-%m-%d"),
                "EXCHANGE": str(r.EXCHANGE),
                "ATR14": float(atr_val) if pd.notna(atr_val) else np.nan,
                "INTEREST_COVERAGE_IMPROVING": str(getattr(r, "INTEREST_COVERAGE_IMPROVING", "UNKNOWN")),
            })
            queued_syms.add(sym)
            burst += 1

    open_rows = []
    open_pnl = 0.0
    open_val = 0.0
    for p in positions:
        pnl = (p["LAST_CLOSE"] - p["ENTRY_PRICE"]) * p["SHARES"] - p["ENTRY_COST"]
        r_m = pnl / (p["SHARES"] * p["D_RISK"])
        open_pnl += pnl
        open_val += p["SHARES"] * p["LAST_CLOSE"]
        open_rows.append({
            **p, "ARM": arm_name, "COST_BPS": int(cost_bps),
            "EXIT_DATE": "", "EXIT_PRICE": p["LAST_CLOSE"],
            "EXIT_REASON": "STILL_OPEN_QUEUED_MOM" if p["MOMENTUM_QUEUED"] else "STILL_OPEN",
            "NET_PNL": round(pnl, 2), "NET_R": round(r_m, 4),
        })

    eq_df = pd.DataFrame(eq_rows)
    if not eq_df.empty:
        peak = eq_df["EQUITY"].cummax()
        max_dd = float(((eq_df["EQUITY"] / peak) - 1.0).min() * 100.0)
    else:
        max_dd = 0.0
    realized = sum(t["NET_PNL"] for t in closed_trades)
    return {
        "arm": arm_name,
        "cost_bps": int(cost_bps),
        "n_closed": len(closed_trades),
        "n_open": len(open_rows),
        "realized_pnl": round(realized, 2),
        "open_marks_pnl": round(open_pnl, 2),
        "total_pnl": round(realized + open_pnl, 2),
        "ending_equity": round(cash + open_val, 2),
        "max_dd_pct": round(max_dd, 2),
        "trades_df": pd.DataFrame(closed_trades + open_rows),
        "equity_df": eq_df,
    }


def update_prospective_paper_books(
    sessions_csv: str = DEFAULT_SESSIONS_CSV,
    candidates_csv: str = DEFAULT_CANDIDATES_CSV,
    paper_trades_csv: str = DEFAULT_PAPER_TRADES_CSV,
    paper_summary_json: str = DEFAULT_PAPER_SUMMARY_JSON,
    nse_raw_dir: str = os.path.join("data", "nse_raw"),
    bse_raw_dir: str = os.path.join("data", "bse_raw"),
    bse_deliv_dir: str = "data",
) -> dict[str, Any]:
    """Evaluate all 3 frozen prospective paper arms at 10 bp & 25 bp and report gate progress."""
    if not os.path.exists(sessions_csv):
        return {"status": "NO_SESSIONS_YET"}
    sess_df = pd.read_csv(sessions_csv)
    if sess_df.empty:
        return {"status": "NO_SESSIONS_YET"}

    sess_df["DATE_DT"] = pd.to_datetime(sess_df["SESSION_DATE"], format="mixed", errors="coerce").dt.normalize()
    sess_df = sess_df[sess_df["DATE_DT"].notna()].sort_values("DATE_DT")
    start_dt = sess_df["DATE_DT"].min()
    max_sess_dt = sess_df["DATE_DT"].max()

    cand_df = pd.read_csv(candidates_csv) if os.path.exists(candidates_csv) else pd.DataFrame(columns=CANDIDATE_COLS)
    if not cand_df.empty:
        cand_df["DATE_DT"] = pd.to_datetime(cand_df["SESSION_DATE"], format="mixed", errors="coerce").dt.normalize()
        cand_df["SYMBOL"] = cand_df["SYMBOL"].astype(str).str.strip().str.upper()
        cand_df["TRIGGER_DATE"] = cand_df["TRIGGER_DATE"].apply(_norm_date_str)
        distinct_opps = int(cand_df[["DATE_DT", "SYMBOL", "TRIGGER_DATE"]].drop_duplicates().shape[0])
        entry_weeks = int(cand_df["DATE_DT"].dt.to_period("W-SUN").nunique())
    else:
        distinct_opps = 0
        entry_weeks = 0

    nse, bse = _load_recent_raw_panels(
        max_sess_dt, nse_raw_dir=nse_raw_dir, bse_raw_dir=bse_raw_dir, bse_deliv_dir=bse_deliv_dir, min_dt=start_dt,
    )
    nse_lu = {(r.SYMBOL, r.DATE): {"OPEN": r.OPEN, "HIGH": r.HIGH, "LOW": r.LOW, "CLOSE": r.CLOSE, "VOLUME": r.VOLUME} for r in nse.itertuples(index=False)} if not nse.empty else {}
    bse_lu = {(r.SYMBOL, r.DATE): {"OPEN": r.OPEN, "HIGH": r.HIGH, "LOW": r.LOW, "CLOSE": r.CLOSE, "VOLUME": r.VOLUME} for r in bse.itertuples(index=False)} if not bse.empty else {}

    sim_dates = sorted(set(sess_df["DATE_DT"]) | (set(nse["DATE"]) if not nse.empty else set()))
    sim_dates = [d for d in sim_dates if start_dt <= d <= max_sess_dt]
    sess_map = {r.DATE_DT: r._asdict() for r in sess_df.itertuples(index=False)}
    cands_by_date = {dt: grp for dt, grp in cand_df.groupby("DATE_DT")} if not cand_df.empty else {}
    base_keys_by_date = {dt: set(zip(grp["SYMBOL"], grp["TRIGGER_DATE"])) for dt, grp in cands_by_date.items()}

    arm_specs = [
        ("ALPHA_CONTROL", "PASS_ALPHA_CONTROL", False),
        ("ALPHA_IC_TIEBREAK", "PASS_ALPHA_CONTROL", True),
        ("ADDITIVE_SCORECARD", "PASS_SCORECARD", False),
        ("ALPHA_LOW_ATW", "PASS_LOW_ATW", False),
    ]
    all_trades = []
    summary_arms = {}

    for bps in (10.0, 25.0):
        ctrl_res = _replay_frozen_arm(
            "ALPHA_CONTROL", "PASS_ALPHA_CONTROL", bps, sim_dates, sess_map, cands_by_date, base_keys_by_date, nse_lu, bse_lu
        )
        for aname, pcol, use_ic_tb in arm_specs:
            res = ctrl_res if aname == "ALPHA_CONTROL" else _replay_frozen_arm(
                aname, pcol, bps, sim_dates, sess_map, cands_by_date, base_keys_by_date, nse_lu, bse_lu,
                use_ic_tiebreaker=use_ic_tb,
            )
            mb = _moving_block_ci_weekly(res["equity_df"], ctrl_res["equity_df"]) if aname != "ALPHA_CONTROL" else {"n_weeks": 0, "mean_wk_diff": 0.0, "ci_lo": 0.0, "ci_hi": 0.0}
            key = f"{aname}_{int(bps)}bp"
            summary_arms[key] = {
                "arm": aname,
                "cost_bps": int(bps),
                "n_closed": res["n_closed"],
                "n_open": res["n_open"],
                "realized_pnl": res["realized_pnl"],
                "open_marks_pnl": res["open_marks_pnl"],
                "total_pnl": res["total_pnl"],
                "inc_vs_control": round(res["total_pnl"] - ctrl_res["total_pnl"], 2),
                "max_dd_pct": res["max_dd_pct"],
                "weekly_uplift_ci": mb,
            }
            if not res["trades_df"].empty:
                all_trades.append(res["trades_df"])

    trades_out = pd.concat(all_trades, ignore_index=True) if all_trades else pd.DataFrame()
    if paper_trades_csv:
        os.makedirs(os.path.dirname(paper_trades_csv), exist_ok=True)
        trades_out.to_csv(paper_trades_csv, index=False)

    # Observational breakdown of INTEREST_COVERAGE_IMPROVING within ALPHA_CONTROL
    ic_obs = {}
    if not trades_out.empty:
        for bps in (10, 25):
            sub_b = trades_out[(trades_out["ARM"] == "ALPHA_CONTROL") & (trades_out["COST_BPS"] == bps)]
            ic_obs[f"{bps}bp"] = {}
            for lbl in ("YES", "NO", "UNKNOWN"):
                g = sub_b[sub_b["INTEREST_COVERAGE_IMPROVING"] == lbl]
                g_cl = g[g["EXIT_REASON"].isin(["HIT_TP", "HIT_SL", "HIT_TP_GAP", "HIT_SL_GAP", "MOMENTUM_LOST"])]
                ic_obs[f"{bps}bp"][lbl] = {
                    "n_trades": int(len(g)),
                    "n_closed": int(len(g_cl)),
                    "n_wins_closed": int((g_cl["NET_PNL"] > 0).sum()) if len(g_cl) else 0,
                    "total_net_pnl": round(float(g["NET_PNL"].sum()), 2) if len(g) else 0.0,
                    "mean_net_r": round(float(g["NET_R"].mean()), 4) if len(g) else None,
                }

    summary = {
        "as_of_session": max_sess_dt.strftime("%Y-%m-%d"),
        "n_sessions_logged": int(len(sess_df)),
        "run_status_counts": sess_df["RUN_STATUS"].value_counts().to_dict(),
        "decision_gate": {
            "distinct_forward_opps": distinct_opps,
            "target_opps": MIN_GATE_OPPS,
            "entry_weeks": entry_weeks,
            "target_weeks": MIN_GATE_WEEKS,
            "ready_for_review": bool(distinct_opps >= MIN_GATE_OPPS and entry_weeks >= MIN_GATE_WEEKS),
        },
        "arms": summary_arms,
        "interest_coverage_observational": ic_obs,
    }
    if paper_summary_json:
        os.makedirs(os.path.dirname(paper_summary_json), exist_ok=True)
        with open(paper_summary_json, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
    return summary


def capture_and_update_prospective(
    preledger_watchlist: pd.DataFrame,
    latest_prices_df: pd.DataFrame,
    session_date: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run evening pre-ledger capture and refresh frozen prospective paper evaluation."""
    sess_row, _ = capture_preledger_snapshot(preledger_watchlist, latest_prices_df, session_date)
    summary = update_prospective_paper_books()
    return sess_row, summary
