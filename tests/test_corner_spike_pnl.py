import os
import sys
import pandas as pd
import pytest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dash_app_v2  # noqa: F401 - initializes Dash app registry
import dash_pages.institutional_signals as inst_sig


def _extract_text(node):
    """Recursively collect visible text from a Dash component tree."""
    if node is None or isinstance(node, (bool, int, float)):
        return "" if node is None or isinstance(node, bool) else str(node)
    if isinstance(node, str):
        return node
    if isinstance(node, (list, tuple)):
        return " ".join(t for t in (_extract_text(x) for x in node) if t)
    children = getattr(node, "children", None)
    return _extract_text(children)


def test_corner_table_uses_ledger_entry_price_for_pnl_and_sl_tp(tmp_path, monkeypatch):
    """Verify corner_table reconciles active ledger params and computes PnL from ENTRY_PRICE, not CLOSE."""
    wl_path = tmp_path / "corner_wl.csv"
    ledger_path = tmp_path / "corner_ledger.csv"
    cloud_path = tmp_path / "cloud.csv"

    # Simulate watchlist overwritten on re-trigger (CLOSE=204.75, stale SL/TP)
    pd.DataFrame([{
        "DATE": "2026-12-03",
        "SYMBOL": "NOVUS",
        "EXCHANGE": "BSE",
        "CLOSE": 204.75,
        "ARCHETYPE": "MICRO_CAP_SQUEEZE",
        "MARKET_CAP_CR": 320.0,
        "FREE_FLOAT_CR": 96.0,
        "FLOAT_ABSORBED_PCT": 1.03,
        "ATW": 138165.0,
        "PROMOTER_DIRECTION": "flat",
        "RISK_FLAGS": "Clean Setup",
        "STOP_LOSS": 186.55,
        "TAKE_PROFIT": 230.54,
        "ATR14": 9.16,
        "ATR_PCT": 4.51,
        "CONVINCING_REASON": "Test setup",
    }]).to_csv(wl_path, index=False)

    # Authoritative ledger entry (entered 2026-10-14 at 186.40)
    pd.DataFrame([{
        "ENTRY_DATE": "2026-10-14",
        "SYMBOL": "NOVUS",
        "ENTRY_PRICE": 186.40,
        "ATR14": 12.83,
        "STOP_LOSS": 163.31,
        "TAKE_PROFIT": 224.89,
        "ARCHETYPE": "MICRO_CAP_SQUEEZE",
        "MARKET_CAP_CR": 320.0,
        "FLOAT_ABSORBED_PCT": 6.87,
        "STATUS": "ACTIVE",
        "EXIT_DATE": None,
        "EXIT_PRICE": None,
    }]).to_csv(ledger_path, index=False)

    pd.DataFrame([{
        "SYMBOL": "NOVUS",
        "CLOSE": 204.75,
    }]).to_csv(cloud_path, index=False)

    monkeypatch.setattr(inst_sig, "CORNER_FILE", str(wl_path))
    monkeypatch.setattr(inst_sig, "CLOUD_FILE", str(cloud_path))
    monkeypatch.setattr(
        inst_sig,
        "get_live_quotes",
        lambda *a, **kw: {"NOVUS": {"cmp": 204.75, "source": "live_yfinance"}},
    )

    table = inst_sig.corner_table(ledger_path=str(ledger_path))
    rendered = _extract_text(table)

    # PnL must be (204.75 - 186.40) / 186.40 = +9.8%, NOT +0.0%
    assert "+9.8%" in rendered
    assert "(+0.0%)" not in rendered
    # Must show authoritative ledger ENTRY_PRICE, DATE, SL, and TP
    assert "₹186.40" in rendered
    assert "14 Oct 2026" in rendered
    assert "₹163.31 (-12.4%)" in rendered
    assert "₹224.89 (+20.6%)" in rendered


def test_velocity_simulation_overlays_live_quotes_for_unrealized_pnl(tmp_path, monkeypatch):
    """Verify velocity_simulation uses live quotes when available and falls back to CLOUD_FILE."""
    ledger_path = tmp_path / "corner_ledger.csv"
    cloud_path = tmp_path / "cloud.csv"

    pd.DataFrame([
        {
            "ENTRY_DATE": "2026-09-22",
            "SYMBOL": "MGEL",
            "ENTRY_PRICE": 15.52,
            "STOP_LOSS": 14.54,
            "TAKE_PROFIT": 19.40,
            "STATUS": "HIT_TP",
            "EXIT_DATE": "2026-12-10",
            "EXIT_PRICE": 19.40,
        },
        {
            "ENTRY_DATE": "2026-10-14",
            "SYMBOL": "NOVUS",
            "ENTRY_PRICE": 186.40,
            "STOP_LOSS": 163.31,
            "TAKE_PROFIT": 224.89,
            "STATUS": "ACTIVE",
            "EXIT_DATE": None,
            "EXIT_PRICE": None,
        },
    ]).to_csv(ledger_path, index=False)

    # Cloud EOD price is stale (186.40) while live quote moved to 204.75
    pd.DataFrame([{"SYMBOL": "NOVUS", "CLOSE": 186.40}]).to_csv(cloud_path, index=False)
    monkeypatch.setattr(inst_sig, "CLOUD_FILE", str(cloud_path))

    # Realized: 2000 / (15.52 - 14.54) * (19.40 - 15.52) = +7,918
    # Unrealized: 2000 / (186.40 - 163.31) * (204.75 - 186.40) = +1,589
    comp = inst_sig.velocity_simulation(
        str(ledger_path),
        risk_pct=0.002,
        title="Corner Test",
        quotes={"NOVUS": {"cmp": 204.75}},
    )
    rendered = _extract_text(comp)
    assert "+₹7,918" in rendered
    assert "+₹1,589" in rendered
    assert "+9.8%" in rendered
    assert "100.0%" in rendered


def test_corner_tab_renders_live_data_without_zero_pnl_bug(monkeypatch):
    """Smoke-test _tab_corner against repository data with mocked live quotes equal to EOD close."""
    cloud = pd.read_csv(inst_sig.CLOUD_FILE, usecols=["SYMBOL", "CLOSE"])
    px_map = cloud.drop_duplicates("SYMBOL").set_index("SYMBOL")["CLOSE"].to_dict()
    monkeypatch.setattr(
        inst_sig,
        "get_live_quotes",
        lambda *a, **kw: {
            sym: {"cmp": float(px_map[sym]), "source": "eod_fallback"}
            for sym in ("ACESOFT", "GUJJUBHAI", "GTPL", "NOVUS")
            if sym in px_map
        },
    )

    tab_children = inst_sig._tab_corner()
    rendered = _extract_text(tab_children)
    # NOVUS entered at 186.40, current 204.75 -> +9.8%
    assert "+9.8%" in rendered
    # GUJJUBHAI entered at 80.22, current 75.01 -> -6.5%
    assert "-6.5%" in rendered


def test_corner_scanner_preserves_active_ledger_entry_params_on_retrigger(tmp_path, monkeypatch):
    """Verify run_corner_spike_scanner does not overwrite active trade ENTRY_PRICE/SL/TP on re-trigger."""
    import json
    import corner_spike_scanner as css

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    live_file = data_dir / "combined_dashboard_live.csv"
    ranked_file = data_dir / "winner_archetypes_ranked.csv"
    wl_file = data_dir / "corner_engine_watchlist.csv"
    ledger_file = data_dir / "corner_engine_ledger.csv"

    # Existing active trade in ledger (entered 2026-10-14 @ 186.40)
    pd.DataFrame([{
        "ENTRY_DATE": "2026-10-14",
        "SYMBOL": "NOVUS",
        "ENTRY_PRICE": 186.40,
        "ATR14": 12.83,
        "STOP_LOSS": 163.31,
        "TAKE_PROFIT": 224.89,
        "ARCHETYPE": "MICRO_CAP_SQUEEZE",
        "MARKET_CAP_CR": 320.0,
        "FLOAT_ABSORBED_PCT": 6.87,
        "STATUS": "ACTIVE",
        "EXIT_DATE": None,
        "EXIT_PRICE": None,
    }]).to_csv(ledger_file, index=False)

    # Re-trigger day (2026-12-03) where NOVUS passes Corner Spike filters again at 204.75
    pd.DataFrame([{
        "DATE": "2026-12-03",
        "SYMBOL": "NOVUS",
        "EXCHANGE": "BSE",
        "CLOSE": 204.75,
        "DELIV_PER": 75.0,
        "DELIVERY_TURNOVER": 10_000_000.0,
        "ATW": 138_165.0,
    }]).to_csv(live_file, index=False)
    pd.DataFrame(columns=["DATE", "SYMBOL"]).to_csv(ranked_file, index=False)

    with open(data_dir / "fundamental_cache.json", "w", encoding="utf-8") as f:
        json.dump({
            "NOVUS": {
                "data": {
                    "market_cap_cr": 320.0,
                    "free_float_cr": 96.0,
                    "promoter_trend": "Sep 2026: 65.0% -> Dec 2026: 65.0%",
                    "pledge_trend": [0.0],
                    "pledge_direction": "flat",
                    "fcf_pat_ratio": 1.2,
                }
            }
        }, f)

    monkeypatch.setattr(css, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(css, "LIVE_FILE", str(live_file))
    monkeypatch.setattr(css, "RANKED_FILE", str(ranked_file))
    monkeypatch.setattr(css, "WATCHLIST_FILE", str(wl_file))
    monkeypatch.setattr(css, "LEDGER_FILE", str(ledger_file))
    monkeypatch.setattr(css, "check_recent_runup", lambda *a, **kw: False)

    def _fake_atr(df):
        out = df.copy()
        out["ATR14"] = 9.16
        out["STOP_LOSS"] = 186.55
        out["TAKE_PROFIT"] = 230.54
        out["ATR_PCT"] = 4.51
        return out

    monkeypatch.setattr(css, "calculate_real_atr14", _fake_atr)

    wl = css.run_corner_spike_scanner("2026-12-03")
    assert len(wl) == 1
    row = wl.iloc[0]
    assert row["DATE"] == "2026-10-14"
    assert float(row["ENTRY_PRICE"]) == pytest.approx(186.40)
    assert float(row["CLOSE"]) == pytest.approx(204.75)
    assert float(row["STOP_LOSS"]) == pytest.approx(163.31)
    assert float(row["TAKE_PROFIT"]) == pytest.approx(224.89)
    assert float(row["ATR14"]) == pytest.approx(12.83)

