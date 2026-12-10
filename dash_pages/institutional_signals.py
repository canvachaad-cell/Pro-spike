import dash
from dash import html, dcc, Input, Output
import json
import pandas as pd
import os
import time
from functools import lru_cache

from dash_pages._alpha_scores import SCORE_COLUMNS, latest_alpha_scores
from prospective_alpha_logger import _load_pre_signal_fundamental_info
from live_price_fetcher import (
    get_live_quotes,
    compute_trade_proximity,
)

dash.register_page(__name__, path='/institutional-signals', name='Institutional Signals', title='Pro Spike - Institutional Signals', description='Multi-Strategy Execution Engine — high-conviction data signals for professional trading.')

LEGACY_FILE = os.path.join("data", "legacy_watchlist.csv")
ALPHA_FILE = os.path.join("data", "sbia_alpha_watchlist.csv")
FLEXGATE_FILE = os.path.join("data", "sbia_flexgate_watchlist.csv")
FLEXGATE2_FILE = os.path.join("data", "sbia_flexgate2_watchlist.csv")
SBIA_LEDGER = os.path.join("data", "sbia_ledger.csv")
FLEXGATE_LEDGER = os.path.join("data", "flexgate_ledger.csv")
FLEXGATE2_LEDGER = os.path.join("data", "flexgate2_ledger.csv")
CORNER_FILE = os.path.join("data", "corner_engine_watchlist.csv")
CORNER_LEDGER = os.path.join("data", "corner_engine_ledger.csv")
CLOUD_FILE = os.path.join("data", "dashboard_cloud.csv")

# Display caps: keep tab payloads small (Tailwind CDN JIT rescans every DOM
# injection, so huge tables freeze the browser). Most recent rows are kept.
MAX_SIM_ROWS = 40
MAX_COMPLETED_ROWS = 40

TAB_STYLE = {
    "background": "rgba(255,255,255,0.03)",
    "border": "1px solid rgba(255,255,255,0.08)",
    "borderRadius": "12px",
    "padding": "10px 16px",
    "marginRight": "8px",
    "marginBottom": "0",
    "color": "var(--text-secondary)",
    "fontWeight": "600",
    "fontSize": "13px",
    "letterSpacing": "0.02em",
    "minHeight": "44px",
    "display": "flex",
    "alignItems": "center",
    "whiteSpace": "nowrap",
    "flex": "0 0 auto",
    "width": "auto",
}
TAB_STYLE_SELECTED = {
    **TAB_STYLE,
    "background": "rgba(255,255,255,0.06)",
    "borderColor": "rgba(90,240,179,0.4)",
    "color": "var(--text-primary)",
}


@lru_cache(maxsize=16)
def _read_csv(path, mtime):
    """Cached CSV reader keyed on file mtime so renders stay cheap."""
    try:
        return pd.read_csv(path)
    except Exception:
        return None


def load_csv(path):
    if not os.path.exists(path):
        return None
    try:
        return _read_csv(path, os.path.getmtime(path))
    except OSError:
        return None


def _get_count(path):
    df = load_csv(path)
    if df is None:
        return ""
    return f" · {len(df)}"

def _empty_panel(msg):
    return html.Div(msg, className="glass-panel rounded-xl p-6 font-body-md text-outline text-center")


def _f(v, template, pre=""):
    try:
        if v is None or pd.isna(v):
            return "-"
        return pre + template.format(float(v))
    except (TypeError, ValueError):
        return "-"


def _section_header(text, accent="#5af0b3", size="15px"):
    return html.Div(
        text,
        className="font-label-caps uppercase tracking-widest font-bold text-on-surface-variant mt-6 mb-3",
        style={"borderLeft": f"3px solid {accent}", "paddingLeft": "10px", "fontSize": size},
    )


def _template(columns, wide=None):
    """Grid track template: per-column overrides (by column name) for wide content."""
    wide = wide or {}
    return " ".join(wide.get(c, "minmax(0, 1fr)") for c in columns)


NUMERIC_COLS = {
    "CMP", "STOP_LOSS", "TAKE_PROFIT", "ENTRY_PRICE", "EXIT_PRICE",
    "CLOSE", "ATR14", "ATR_PCT", "REC_POS_SIZE_INR", "FREE_FLOAT_CR",
    "FLOAT_ABSORBED_PCT", "TURNOVER", "DELIVERY_TURNOVER", "DELIV_PER", "ATW"
}


def _grid_table(columns, rows, min_width=760, wide=None, labels=None):
    style = {"gridTemplateColumns": _template(columns, wide)}
    labels = labels or {}
    
    header_cells = []
    for i, c in enumerate(columns):
        display_label = labels.get(c, c)
        align_cls = " text-right" if c in NUMERIC_COLS else ""
        if i == 0:
            header_cells.append(html.Div(display_label, className="sticky left-0 z-30 bg-[#0a0a0a] pr-2 border-r border-white/10 -ml-4 pl-4 max-md:pl-3 py-3 max-md:py-2 -my-3 shadow-[8px_0_12px_-8px_rgba(0,0,0,0.55)]"))
        else:
            header_cells.append(html.Div(display_label, className=align_cls.strip() or None))
            
    header = html.Div(
        className="grid gap-2 px-4 max-md:px-3 py-3 max-md:py-2 font-label-caps text-xs text-on-surface-variant uppercase tracking-wider border-b border-outline-variant break-words sticky top-0 z-20 bg-[#0a0a0a]",
        style=style,
        children=header_cells,
    )
    inner_wrapper = html.Div(
        style={"minWidth": f"{min_width}px"},
        children=[header] + rows,
    )
    return html.Div(
        className="glass-panel rounded-2xl overflow-x-auto table-edge-fade relative",
        tabIndex="0",
        **{"aria-label": "Data table"},
        children=[inner_wrapper],
    )


def _grid_row(cells, tpl, row_class=""):
    style = {"gridTemplateColumns": tpl}
    if cells:
        cells[0] = html.Div(cells[0], className="sticky left-0 z-10 bg-[#0a0a0a] pr-2 border-r border-white/10 -ml-4 pl-4 max-md:pl-3 py-3 max-md:py-2 -my-3 shadow-[8px_0_12px_-8px_rgba(0,0,0,0.55)]")
    return html.Div(
        className=f"grid gap-2 px-4 max-md:px-3 py-3 max-md:py-2 items-center font-data-md text-sm border-b border-outline-variant/40 hover:bg-white/5 transition-colors break-words {row_class}",
        style=style,
        children=cells,
    )


def _fmt_date(series):
    dt_val = pd.to_datetime(series, format="mixed", errors="coerce")
    if hasattr(dt_val, "dt"):
        return dt_val.dt.strftime("%d %b %Y")
    return dt_val.strftime("%d %b %Y")


def _sl_tp_str(v, entry, sign_prefix=""):
    try:
        if pd.isna(v):
            return "N/A"
        if pd.notna(entry) and float(entry) > 0:
            pct = (float(v) - float(entry)) / float(entry) * 100
            return f"₹{float(v):.2f} ({sign_prefix}{pct:.1f}%)"
        return f"₹{float(v):.2f}"
    except (TypeError, ValueError):
        return "N/A"


def _num(v, default=None):
    try:
        f = float(v)
        return default if pd.isna(f) else f
    except (TypeError, ValueError):
        return default


def _alpha_score_cell(v, session, entry_score):
    pct = _num(v)
    score_date = session.strftime("%d %b %Y") if pd.notna(session) else "unavailable"
    entry = f"{entry_score:.2f}" if entry_score is not None else "unavailable"
    detail = f"Market session {score_date} · Entry score {entry}"
    if pct is None:
        value = html.Span("—", className="text-on-surface-variant")
        label = "Current Alpha score unavailable"
    else:
        bar = "bg-primary" if pct >= 80 else ("bg-secondary" if pct >= 60 else "bg-on-surface-variant")
        txt = "text-primary" if pct >= 80 else ("text-secondary" if pct >= 60 else "text-on-surface-variant")
        value = html.Div([
            html.Div(className=f"h-1.5 rounded-full {bar}", style={"width": f"{min(pct, 100)}%", "minWidth": "4px"}),
            html.Span(f"{pct:.2f}", className=txt),
        ], className="flex items-center gap-2")
        label = f"Current Alpha score {pct:.2f} out of 100"
    return html.Div(
        [value, html.Span(detail, role="tooltip", className="alpha-score-detail")],
        className="alpha-score-cell",
        tabIndex=0,
        **{"aria-label": f"{label}. {detail}"},
    )


def legacy_table():
    df = load_csv(LEGACY_FILE)
    if df is None:
        return _empty_panel("Legacy watchlist not found.")
    if df.empty:
        return _empty_panel("No legacy signals found.")

    is_today = pd.Series([False] * len(df))
    if "DATE" in df.columns:
        date_raw = pd.to_datetime(df["DATE"], format="mixed", errors="coerce")
        df = df.assign(DATE=date_raw.dt.strftime("%d %b %Y"))
        if date_raw.notna().any():
            is_today = date_raw == date_raw.max()

    cols = ["SYMBOL", "AI_SCORE", "DATE", "EXCHANGE", "CLOSE", "SIS", "Whale_Density", "Implied_Trades", "STABILITY_RAW", "TRIGGER_COUNT_30D", "DELIV_PER", "DELIVERY_TURNOVER", "ATW"]
    avail = [c for c in cols if c in df.columns]
    wide = {"SYMBOL": "minmax(160px, 1.6fr)", "AI_SCORE": "minmax(90px, 0.9fr)", "DATE": "minmax(110px, 1fr)"}
    tpl = _template(avail, wide)
    fmt = {
        "CLOSE": lambda v: _f(v, "{:.2f}", "₹"),
        "AI_SCORE": lambda v: _f(v, "{:.2f}"),
        "SIS": lambda v: _f(v, "{:.2f}"),
        "Whale_Density": lambda v: _f(v, "{:.2f}"),
        "Implied_Trades": lambda v: _f(v, "{:,.0f}"),
        "STABILITY_RAW": lambda v: _f(v, "{:.2f}"),
        "TRIGGER_COUNT_30D": lambda v: "-" if pd.isna(v) else (f"{int(v)}" if _num(v) is not None else "-"),
        "DELIV_PER": lambda v: _f(v, "{:.2f}%"),
        "DELIVERY_TURNOVER": lambda v: _f(v, "{:,.0f}", "₹"),
        "ATW": lambda v: _f(v, "{:,.0f}", "₹"),
    }

    rows = []
    for i, (_, r) in enumerate(df.reset_index(drop=True).iterrows()):
        sym = str(r.get("SYMBOL", ""))
        if i < len(is_today) and bool(is_today.iloc[i]):
            sym = f"🆕 {sym}"
        if "REPEAT_FLAG" in df.columns and "TRIGGER_COUNT_30D" in df.columns:
            tc_raw = _num(r.get("TRIGGER_COUNT_30D"))
            try:
                if bool(r.get("REPEAT_FLAG")) and tc_raw is not None:
                    sym = f"{sym} 🔥({int(tc_raw)})"
            except (TypeError, ValueError):
                pass

        row_class = "bg-[rgba(72,187,120,0.12)]" if (i < len(is_today) and bool(is_today.iloc[i])) else ""
        tc = r.get("TRIGGER_COUNT_30D")
        stab = r.get("STABILITY_RAW")
        try:
            if tc is not None and pd.notna(tc) and float(tc) > 2:
                row_class = "bg-[rgba(255,76,76,0.12)] text-[#ff4c4c]"
            elif tc is not None and pd.notna(tc) and float(tc) == 1 and stab is not None and pd.notna(stab) and float(stab) > 3.16:
                row_class = "bg-[rgba(0,255,204,0.10)] text-[#00ffcc] font-bold"
        except (TypeError, ValueError):
            row_class = row_class

        cells = []
        for c in avail:
            if c == "SYMBOL":
                cells.append(html.Div(sym, className="font-semibold text-on-surface"))
            elif c == "DATE":
                cells.append(html.Div(str(r.get(c, "-")) if pd.notna(r.get(c)) else "-", className="text-on-surface-variant"))
            elif c == "EXCHANGE":
                cells.append(html.Div(str(r.get(c, "-")), className="text-on-surface-variant uppercase text-xs"))
            elif c in fmt:
                cells.append(html.Div(fmt[c](r.get(c)), className="text-on-surface"))
            else:
                raw = r.get(c)
                cells.append(html.Div("-" if raw is None or pd.isna(raw) else str(raw), className="text-on-surface"))
        rows.append(_grid_row(cells, tpl, row_class))

    return _grid_table(avail, rows, min_width=1140, wide=wide)



def alpha_table(ledger_path=None):
    df = load_csv(ALPHA_FILE)
    entry_scores = {}

    if ledger_path and os.path.exists(ledger_path):
        ledger_df = load_csv(ledger_path)
        if ledger_df is not None and "STATUS" in ledger_df.columns:
            active_ledger = ledger_df[ledger_df["STATUS"] == "ACTIVE"].copy()
            if not active_ledger.empty:
                if df is None:
                    df = pd.DataFrame()
                existing_keys = set(zip(df["SYMBOL"], pd.to_datetime(df["DATE"], format="mixed", errors="coerce").dt.strftime("%Y-%m-%d"))) if (not df.empty and "SYMBOL" in df.columns and "DATE" in df.columns) else set()
                
                cloud_df = load_csv(CLOUD_FILE)
                cloud_prices = {}
                cloud_exch = {}
                if cloud_df is not None and {"SYMBOL", "CLOSE"}.issubset(cloud_df.columns):
                    cloud_prices = cloud_df.drop_duplicates("SYMBOL").set_index("SYMBOL")["CLOSE"].to_dict()
                    if "EXCHANGE" in cloud_df.columns:
                        cloud_exch = cloud_df.drop_duplicates("SYMBOL").set_index("SYMBOL")["EXCHANGE"].to_dict()
                
                missing_records = []
                for _, a_row in active_ledger.iterrows():
                    s = a_row.get("SYMBOL", "")
                    entry_dt = pd.to_datetime(a_row.get("ENTRY_DATE"), format="mixed", errors="coerce")
                    d = entry_dt.strftime("%Y-%m-%d") if pd.notna(entry_dt) else ""
                    if d:
                        entry_scores[(s, d)] = _num(a_row.get("ENTRY_AI_PROB"))
                    if (s, d) not in existing_keys:
                        missing_records.append({
                            "SYMBOL": s,
                            "DATE": d,
                            "EXCHANGE": cloud_exch.get(s, "NSE"),
                            "CLOSE": cloud_prices.get(s, a_row.get("ENTRY_PRICE", 0.0)),
                            "ENTRY_PRICE": a_row.get("ENTRY_PRICE", 0.0),
                            "STOP_LOSS": a_row.get("STOP_LOSS", 0.0),
                            "TAKE_PROFIT": a_row.get("TAKE_PROFIT", 0.0),
                            "REC_POS_SIZE_INR": 100000.0,
                            "ATR14": a_row.get("ATR14", 0.0),
                        })
                if missing_records:
                    df = pd.concat([df, pd.DataFrame(missing_records)], ignore_index=True)

    if df is None:
        return _empty_panel("Run calculate_active_signals.py to generate the Alpha Watchlist.")
    if df.empty:
        return _empty_panel("⚠️ No stocks passed the Path A ML Gate today.")

    df = df.copy()
    date_values = df.get("DATE", pd.Series(pd.NaT, index=df.index))
    trigger_dates = pd.to_datetime(date_values, format="mixed", errors="coerce").dt.normalize()
    df["_newest"] = trigger_dates.eq(trigger_dates.max())
    entry_keys = zip(df["SYMBOL"], trigger_dates.dt.strftime("%Y-%m-%d"))
    df["_entry_score"] = [entry_scores.get(key) for key in entry_keys]
    df["DATE"] = trigger_dates.dt.strftime("%d %b %Y")
    df["_signal_epoch"] = (trigger_dates + pd.Timedelta(hours=15, minutes=30)).map(
        lambda d: d.timestamp() if pd.notna(d) else 0.0
    )

    loaded_fund_caches = []
    for fpath in (
        os.path.join("data", "fundamental_cache.json"),
        os.path.join("data", "fundamental_analysis_cache.json"),
    ):
        if os.path.exists(fpath):
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    loaded_fund_caches.append(json.load(f))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[WARNING] Unable to read fundamental cache {fpath}: {exc}")

    ic_trends = []
    for sym_v, ep_v in zip(df["SYMBOL"].astype(str).str.strip().str.upper(), df["_signal_epoch"]):
        info = _load_pre_signal_fundamental_info(sym_v, float(ep_v), caches=loaded_fund_caches)
        ic_trends.append(info.get("INTEREST_COVERAGE_TREND", "UNKNOWN"))
    df["INT_COV"] = ic_trends

    session, scores = latest_alpha_scores()
    for column in SCORE_COLUMNS:
        df[column] = df["SYMBOL"].map(scores[column])
    df = df.sort_values(["AI_WIN_PROBABILITY", "SYMBOL"], ascending=[False, True], na_position="last")

    quotes = get_live_quotes()
    cols = ["SYMBOL", "AI_WIN_PROBABILITY", "INT_COV", "DATE", "EXCHANGE", "ENTRY_PRICE", "CMP", "SL_PROXIMITY", "SIS", "Whale_Density", "Implied_Trades", "STOP_LOSS", "TAKE_PROFIT", "REC_POS_SIZE_INR", "ATR14"]
    avail = [c for c in cols if c in df.columns or c in ("CMP", "SL_PROXIMITY", "INT_COV")]
    wide = {
        "SYMBOL": "minmax(140px, 1.4fr)",
        "AI_WIN_PROBABILITY": "minmax(110px, 1.1fr)",
        "INT_COV": "minmax(115px, 1fr)",
        "DATE": "minmax(105px, 1fr)",
        "CMP": "minmax(125px, 1.2fr)",
        "SL_PROXIMITY": "minmax(145px, 1.4fr)",
        "STOP_LOSS": "minmax(135px, 1.2fr)",
        "TAKE_PROFIT": "minmax(135px, 1.2fr)",
    }
    labels = {
        "AI_WIN_PROBABILITY": "Alpha Model Score",
        "INT_COV": "INT. COV",
        "CMP": "CMP (LIVE)",
        "SL_PROXIMITY": "SL PROXIMITY",
    }
    tpl = _template(avail, wide)

    rows = []
    for _, r in df.iterrows():
        sym = str(r.get("SYMBOL", "")).strip().upper()
        entry = r.get("ENTRY_PRICE")
        sl = r.get("STOP_LOSS")
        tp = r.get("TAKE_PROFIT")
        chand = r.get("CHANDELIER_EXIT")
        q = quotes.get(sym, {})
        cmp_val = q.get("cmp") or r.get("CLOSE") or entry
        prox = compute_trade_proximity(sym, entry, sl, tp, chand, cmp=cmp_val)

        cells = []
        for c in avail:
            if c == "SYMBOL":
                hint = {"title": "Newest signal date", "aria-label": f"{sym}, newest signal date"} if r["_newest"] else {}
                cells.append(html.Div(sym, className="font-semibold text-on-surface", **hint))
            elif c == "CMP":
                pnl_str = f" ({'+' if prox['pnl_pct'] >= 0 else ''}{prox['pnl_pct']:.1f}%)" if prox['pnl_pct'] is not None else ""
                color_cls = "text-[#2ecc71]" if (prox['pnl_pct'] is not None and prox['pnl_pct'] >= 0) else ("text-[#e74c3c]" if (prox['pnl_pct'] is not None and prox['pnl_pct'] < 0) else "text-on-surface")
                cells.append(html.Div([
                    html.Span(f"₹{cmp_val:.2f}" if cmp_val else "-", className="font-semibold text-on-surface font-mono tabular-nums"),
                    html.Span(pnl_str, className=f"text-xs ml-1 font-bold {color_cls}")
                ]))
            elif c == "SL_PROXIMITY":
                cells.append(html.Div(
                    prox["badge_text"],
                    className="text-xs font-bold px-2.5 py-0.5 rounded-full w-fit whitespace-nowrap",
                    style={"backgroundColor": prox["badge_bg"], "color": prox["badge_fg"]}
                ))
            elif c == "DATE":
                cells.append(html.Div(str(r.get(c, "-")) if pd.notna(r.get(c)) else "-", className="text-on-surface-variant"))
            elif c == "EXCHANGE":
                cells.append(html.Div(str(r.get(c, "-")), className="text-on-surface-variant uppercase text-xs"))
            elif c == "AI_WIN_PROBABILITY":
                cells.append(_alpha_score_cell(r[c], session, _num(r["_entry_score"])))
            elif c == "INT_COV":
                ic_raw = str(r.get("INT_COV", "UNKNOWN")).strip().lower()
                if ic_raw == "improving":
                    ic_lbl, ic_cls = "Improving", "text-xs font-semibold px-2 py-0.5 rounded-full bg-[#2ecc71]/15 text-[#2ecc71] w-fit"
                elif ic_raw == "deteriorating":
                    ic_lbl, ic_cls = "Deteriorating", "text-xs font-medium px-2 py-0.5 rounded-full bg-[#f39c12]/15 text-[#f39c12] w-fit"
                elif ic_raw == "stable":
                    ic_lbl, ic_cls = "Stable", "text-xs font-medium text-on-surface-variant"
                else:
                    ic_lbl, ic_cls = "Unknown", "text-xs text-on-surface-variant/70"
                cells.append(html.Div(ic_lbl, className=ic_cls))
            elif c == "STOP_LOSS":
                cells.append(html.Div(_sl_tp_str(r.get(c), entry), className="text-error text-right font-mono tabular-nums"))
            elif c == "TAKE_PROFIT":
                cells.append(html.Div(_sl_tp_str(r.get(c), entry, "+"), className="text-[#2ecc71] text-right font-mono tabular-nums font-semibold"))
            elif c in ("ENTRY_PRICE", "CLOSE", "ATR14"):
                cells.append(html.Div(_f(r.get(c), "{:.2f}", "₹"), className="text-on-surface text-right font-mono tabular-nums"))
            elif c == "REC_POS_SIZE_INR":
                cells.append(html.Div(_f(r.get(c), "{:,.0f}", "₹"), className="text-on-surface text-right font-mono tabular-nums"))
            elif c in ("SIS", "Whale_Density"):
                cells.append(html.Div(_f(r.get(c), "{:.2f}"), className="text-on-surface text-right font-mono tabular-nums"))
            elif c == "Implied_Trades":
                cells.append(html.Div(_f(r.get(c), "{:,.0f}"), className="text-on-surface text-right font-mono tabular-nums"))
            else:
                raw = r.get(c)
                cells.append(html.Div("-" if raw is None or pd.isna(raw) else str(raw), className="text-on-surface"))
        rows.append(_grid_row(cells, tpl, "alpha-newest-signal" if r["_newest"] else ""))

    return _grid_table(avail, rows, min_width=1495, wide=wide, labels=labels)


_STATUS_BADGE = {
    "HIT_TP": "text-[#2ecc71] font-semibold",
    "HIT_SL": "text-[#e74c3c] font-semibold",
    "SUSPENDED": "text-[#f39c12]",
    "MOMENTUM_LOST": "text-[#95a5a6]",
}


def completed_trades():
    df = load_csv(SBIA_LEDGER)
    if df is None or "STATUS" not in df.columns:
        return None
    completed = df[df["STATUS"] != "ACTIVE"].copy()
    if completed.empty:
        return html.Div("No completed trades recorded yet.", className="p-4 font-body-md text-outline text-center")

    if "ENTRY_DATE" in completed.columns:
        completed = completed.sort_values("ENTRY_DATE", ascending=False)
    total_completed = len(completed)
    if total_completed > MAX_COMPLETED_ROWS:
        completed = completed.head(MAX_COMPLETED_ROWS)

    if "ENTRY_DATE" in completed.columns:
        completed["ENTRY_DATE"] = _fmt_date(completed["ENTRY_DATE"])
    if "EXIT_DATE" in completed.columns:
        completed["EXIT_DATE"] = _fmt_date(completed["EXIT_DATE"])

    cols = ["SYMBOL", "ENTRY_AI_PROB", "STATUS", "ENTRY_DATE", "ENTRY_PRICE", "EXIT_PRICE", "EXIT_DATE", "ENTRY_WHALE_DENSITY", "STOP_LOSS", "TAKE_PROFIT"]
    avail = [c for c in cols if c in completed.columns]
    wide = {"SYMBOL": "minmax(150px, 1.5fr)", "ENTRY_AI_PROB": "minmax(110px, 1fr)", "ENTRY_DATE": "minmax(110px, 1fr)", "EXIT_PRICE": "minmax(140px, 1.2fr)", "STOP_LOSS": "minmax(140px, 1.2fr)", "TAKE_PROFIT": "minmax(140px, 1.2fr)"}
    tpl = _template(avail, wide)

    rows = []
    for _, r in completed.iterrows():
        entry = r.get("ENTRY_PRICE")
        cells = []
        for c in avail:
            if c == "SYMBOL":
                cells.append(html.Div(str(r.get(c, "")), className="font-semibold text-on-surface"))
            elif c == "STATUS":
                badge = _STATUS_BADGE.get(str(r.get(c, "")), "text-on-surface-variant")
                cells.append(html.Div(str(r.get(c, "-")), className=f"{badge}"))
            elif c in ("ENTRY_DATE", "EXIT_DATE"):
                cells.append(html.Div(str(r.get(c, "-")) if pd.notna(r.get(c)) else "-", className="text-on-surface-variant"))
            elif c == "ENTRY_AI_PROB":
                cells.append(html.Div(_f(r.get(c), "{:.1f}%"), className="text-on-surface"))
            elif c == "ENTRY_WHALE_DENSITY":
                cells.append(html.Div(_f(r.get(c), "{:.2f}"), className="text-on-surface"))
            elif c == "ENTRY_PRICE":
                cells.append(html.Div(_f(r.get(c), "{:.2f}", "₹"), className="text-on-surface text-right font-mono tabular-nums"))
            elif c == "EXIT_PRICE":
                exit_n = _num(r.get(c))
                entry_n = _num(entry)
                if exit_n is None:
                    cells.append(html.Div("N/A", className="text-on-surface-variant text-right font-mono tabular-nums"))
                else:
                    if entry_n is not None and entry_n > 0:
                        sign = "+" if exit_n >= entry_n else ""
                        s = f"₹{exit_n:.2f} ({sign}{(exit_n - entry_n) / entry_n * 100:.1f}%)"
                    else:
                        s = f"₹{exit_n:.2f}"
                    color = "text-[#2ecc71] font-semibold" if (entry_n is not None and exit_n >= entry_n) else "text-error"
                    cells.append(html.Div(s, className=f"{color} text-right font-mono tabular-nums"))
            elif c == "STOP_LOSS":
                cells.append(html.Div(_sl_tp_str(r.get(c), entry), className="text-error text-right font-mono tabular-nums"))
            elif c == "TAKE_PROFIT":
                cells.append(html.Div(_sl_tp_str(r.get(c), entry, "+"), className="text-[#2ecc71] text-right font-mono tabular-nums font-semibold"))
            else:
                raw = r.get(c)
                cells.append(html.Div("-" if raw is None or pd.isna(raw) else str(raw), className="text-on-surface"))
        rows.append(_grid_row(cells, tpl))

    completed_footer = []
    if total_completed > MAX_COMPLETED_ROWS:
        completed_footer.append(
            html.Div(
                f"Showing {MAX_COMPLETED_ROWS} most recent of {total_completed} completed trades.",
                className="px-4 py-2 font-label-caps text-xs text-outline uppercase tracking-wider",
            )
        )

    header_cells = [
        html.Div(c, className="sticky left-0 z-30 bg-[#0a0a0a] pr-2 border-r border-white/10 -ml-4 pl-4 max-md:pl-3 py-3 max-md:py-2 -my-3 shadow-[8px_0_12px_-8px_rgba(0,0,0,0.55)]") if i == 0 else html.Div(c, className="text-right" if c in NUMERIC_COLS else None)
        for i, c in enumerate(avail)
    ]

    return html.Details(
        className="glass-panel rounded-2xl mt-4 overflow-x-auto",
        tabIndex="0",
        **{"aria-label": "Completed trades data table"},
        children=[
            html.Summary("🕰️ Historical / Completed Trades", className="px-4 py-3 font-label-caps text-on-surface-variant uppercase tracking-wider text-xs cursor-pointer select-none"),
            html.Div(
                style={"minWidth": "1150px"},
                children=[
                    html.Div(
                        className="grid gap-2 px-4 max-md:px-3 py-3 max-md:py-2 font-label-caps text-xs text-on-surface-variant uppercase tracking-wider border-b border-outline-variant break-words sticky top-0 z-20 bg-[#0a0a0a]",
                        style={"gridTemplateColumns": tpl},
                        children=header_cells,
                    )
                ] + rows + completed_footer,
            ),
        ],
    )


def flexgate_table(path, missing_msg, empty_msg, ledger_path=None):
    df = load_csv(path)

    # Defense-in-depth: Reconcile against all open ACTIVE ledger positions
    if ledger_path and os.path.exists(ledger_path):
        ledger_df = load_csv(ledger_path)
        if ledger_df is not None and "STATUS" in ledger_df.columns:
            active_ledger = ledger_df[ledger_df["STATUS"] == "ACTIVE"].copy()
            if not active_ledger.empty:
                if df is None:
                    df = pd.DataFrame()
                existing_keys = set(zip(df["SYMBOL"], pd.to_datetime(df["DATE"], format="mixed", errors="coerce").dt.strftime("%Y-%m-%d"))) if (not df.empty and "SYMBOL" in df.columns and "DATE" in df.columns) else set()
                
                cloud_df = load_csv(CLOUD_FILE)
                cloud_prices = {}
                cloud_exch = {}
                if cloud_df is not None and {"SYMBOL", "CLOSE"}.issubset(cloud_df.columns):
                    cloud_prices = cloud_df.drop_duplicates("SYMBOL").set_index("SYMBOL")["CLOSE"].to_dict()
                    if "EXCHANGE" in cloud_df.columns:
                        cloud_exch = cloud_df.drop_duplicates("SYMBOL").set_index("SYMBOL")["EXCHANGE"].to_dict()
                
                missing_records = []
                for _, a_row in active_ledger.iterrows():
                    s = a_row.get("SYMBOL", "")
                    entry_dt = pd.to_datetime(a_row.get("ENTRY_DATE", ""))
                    d = entry_dt.strftime("%Y-%m-%d") if pd.notna(entry_dt) else ""
                    if (s, d) not in existing_keys:
                        missing_records.append({
                            "SYMBOL": s,
                            "DATE": d,
                            "EXCHANGE": cloud_exch.get(s, "NSE"),
                            "CLOSE": cloud_prices.get(s, a_row.get("ENTRY_PRICE", 0.0)),
                            "ENTRY_PRICE": a_row.get("ENTRY_PRICE", 0.0),
                            "STOP_LOSS": a_row.get("STOP_LOSS", 0.0),
                            "CHANDELIER_EXIT": a_row.get("STOP_LOSS", 0.0),
                            "AI_WIN_PROBABILITY": a_row.get("ENTRY_AI_PROB", 60.0),
                            "AI_APPROVED": bool(a_row.get("ENTRY_AI_PROB", 60.0) >= 60.0),
                            "SIS": a_row.get("ENTRY_SIS", np.nan),
                            "Whale_Density": a_row.get("ENTRY_WHALE_DENSITY", 0.0),
                            "Implied_Trades": a_row.get("ENTRY_IMPLIED_TRADES", 0.0),
                            "REC_POS_SIZE_INR": 100000.0,
                            "ATR14": a_row.get("ATR14", 0.0),
                        })
                if missing_records:
                    df = pd.concat([df, pd.DataFrame(missing_records)], ignore_index=True)

    if df is None:
        return _empty_panel(missing_msg)
    if df.empty:
        return _empty_panel(empty_msg)

    if "DATE" in df.columns:
        df["_DATE_SORT"] = pd.to_datetime(df["DATE"], format="mixed", errors="coerce")
        df = df.sort_values(by="_DATE_SORT", ascending=False).drop(columns=["_DATE_SORT"])
        df = df.assign(DATE=_fmt_date(df["DATE"]))

    has_ai = ("AI_WIN_PROBABILITY" in df.columns) and ("AI_APPROVED" in df.columns)
    quotes = get_live_quotes()
    cols = ["SYMBOL", "AI_STATUS", "DATE", "EXCHANGE", "ENTRY_PRICE", "CMP", "SL_PROXIMITY", "SIS", "Whale_Density", "Implied_Trades", "CHANDELIER_EXIT", "REC_POS_SIZE_INR", "ATR14"]
    avail = [c for c in cols if c in df.columns or c in ("AI_STATUS", "ENTRY_PRICE", "CMP", "SL_PROXIMITY")]
    if not has_ai:
        avail = [c for c in avail if c != "AI_STATUS"]
    wide = {
        "SYMBOL": "minmax(140px, 1.4fr)",
        "AI_STATUS": "minmax(110px, 1fr)",
        "DATE": "minmax(105px, 1fr)",
        "CMP": "minmax(125px, 1.2fr)",
        "SL_PROXIMITY": "minmax(145px, 1.4fr)",
        "CHANDELIER_EXIT": "minmax(130px, 1.2fr)",
    }
    labels = {
        "CMP": "CMP (LIVE)",
        "SL_PROXIMITY": "SL PROXIMITY",
        "CHANDELIER_EXIT": "CHANDELIER SL",
    }
    tpl = _template(avail, wide)

    rows = []
    for _, r in df.iterrows():
        sym = str(r.get("SYMBOL", "")).strip().upper()
        entry = r.get("ENTRY_PRICE")
        sl = r.get("STOP_LOSS")
        chand = r.get("CHANDELIER_EXIT")
        q = quotes.get(sym, {})
        cmp_val = q.get("cmp") or r.get("CLOSE") or entry
        prox = compute_trade_proximity(sym, entry, sl, None, chand, cmp=cmp_val)

        cells = []
        for c in avail:
            if c == "SYMBOL":
                cells.append(html.Div(sym, className="font-semibold text-on-surface"))
            elif c == "DATE":
                cells.append(html.Div(str(r.get(c, "-")) if pd.notna(r.get(c)) else "-", className="text-on-surface-variant"))
            elif c == "EXCHANGE":
                cells.append(html.Div(str(r.get(c, "-")), className="text-on-surface-variant uppercase text-xs"))
            elif c == "AI_STATUS":
                prob = _num(r.get("AI_WIN_PROBABILITY"))
                approved = bool(r.get("AI_APPROVED"))
                if prob is None:
                    cells.append(html.Div("-", className="text-on-surface-variant"))
                elif approved:
                    cells.append(html.Div(f"✅ {prob:.1f}%", className="text-[#2ecc71] font-semibold bg-[rgba(46,204,113,0.10)] px-2 py-0.5 rounded-full w-fit text-xs"))
                else:
                    cells.append(html.Div(f"❌ {prob:.1f}%", className="text-[#e74c3c] italic bg-[rgba(231,76,60,0.08)] px-2 py-0.5 rounded-full w-fit text-xs"))
            elif c == "ENTRY_PRICE":
                cells.append(html.Div(_f(entry, "{:.2f}", "₹"), className="text-on-surface"))
            elif c == "CMP":
                pnl_str = f" ({'+' if prox['pnl_pct'] >= 0 else ''}{prox['pnl_pct']:.1f}%)" if prox['pnl_pct'] is not None else ""
                color_cls = "text-[#2ecc71]" if (prox['pnl_pct'] is not None and prox['pnl_pct'] >= 0) else ("text-[#e74c3c]" if (prox['pnl_pct'] is not None and prox['pnl_pct'] < 0) else "text-on-surface")
                cells.append(html.Div([
                    html.Span(f"₹{cmp_val:.2f}" if cmp_val else "-", className="font-semibold text-on-surface font-mono tabular-nums"),
                    html.Span(pnl_str, className=f"text-xs ml-1 font-bold {color_cls}")
                ]))
            elif c == "SL_PROXIMITY":
                cells.append(html.Div(
                    prox["badge_text"],
                    className="text-xs font-bold px-2.5 py-0.5 rounded-full w-fit whitespace-nowrap",
                    style={"backgroundColor": prox["badge_bg"], "color": prox["badge_fg"]}
                ))
            elif c in ("CLOSE", "ATR14", "CHANDELIER_EXIT"):
                cells.append(html.Div(_f(r.get(c), "{:.2f}", "₹"), className="text-on-surface"))
            elif c == "REC_POS_SIZE_INR":
                cells.append(html.Div(_f(r.get(c), "{:,.0f}", "₹"), className="text-on-surface"))
            elif c in ("SIS", "Whale_Density"):
                cells.append(html.Div(_f(r.get(c), "{:.2f}"), className="text-on-surface"))
            elif c == "Implied_Trades":
                cells.append(html.Div(_f(r.get(c), "{:,.0f}"), className="text-on-surface"))
            else:
                raw = r.get(c)
                cells.append(html.Div("-" if raw is None or pd.isna(raw) else str(raw), className="text-on-surface"))
        rows.append(_grid_row(cells, tpl))

    return _grid_table(avail, rows, min_width=1320, wide=wide, labels=labels)


def _sim_tile(title, accent, stat_a_label, stat_a_value, stat_b_label, stat_b_value, stat_b_class=""):
    return html.Div(
        className="glass-panel rounded-2xl p-5",
        style={"borderTop": f"3px solid {accent}"},
        children=[
            html.Div(title, className="font-label-sm text-[10px] font-bold uppercase tracking-widest mb-3", style={"color": accent}),
            html.Div(
                className="flex justify-between items-end gap-4",
                children=[
                    html.Div(
                        children=[
                            html.Div(stat_a_label, className="font-body-md text-[11px] text-on-surface-variant font-semibold mb-1"),
                            html.Div(stat_a_value, className="font-headline-md text-[24px] font-semibold text-on-surface tracking-tight"),
                        ]
                    ),
                    html.Div(
                        className="text-right",
                        children=[
                            html.Div(stat_b_label, className="font-body-md text-[11px] text-on-surface-variant font-semibold mb-1"),
                            html.Div(stat_b_value, className=f"text-[18px] font-semibold font-data-md {stat_b_class}"),
                        ]
                    ),
                ],
            ),
        ],
    )


def velocity_simulation(ledger_csv, risk_pct, ai_threshold=None, title="₹10L Velocity Simulation Status", quotes=None):
    """Port of dashboard_full.py render_velocity_simulation — arithmetic verbatim."""
    capital = 1000000.0
    risk_per_trade = capital * risk_pct
    sim_records = []
    total_realized = 0.0
    total_unrealized = 0.0
    wins = 0
    losses = 0
    total_allocated = 0.0
    active_trades_count = 0
    current_equity = capital
    win_rate = 0.0

    ledger_full = load_csv(ledger_csv)
    if ledger_full is not None:
        if ai_threshold is not None and "ENTRY_AI_PROB" in ledger_full.columns:
            ledger_full = ledger_full[ledger_full["ENTRY_AI_PROB"] >= ai_threshold]
        if len(ledger_full) > 0:
            latest_prices = {}
            live = load_csv(CLOUD_FILE)
            if live is not None and {"SYMBOL", "CLOSE"}.issubset(live.columns):
                try:
                    live_clean = live.copy()
                    live_clean["SYMBOL"] = live_clean["SYMBOL"].astype(str).str.strip().str.upper()
                    latest_prices = live_clean.drop_duplicates(subset=["SYMBOL"]).set_index("SYMBOL")["CLOSE"].to_dict()
                except Exception:
                    latest_prices = {}
            live_quotes = quotes if quotes is not None else get_live_quotes()
            for q_sym, q_info in (live_quotes or {}).items():
                q_cmp = _num(q_info.get("cmp"))
                if q_cmp is not None and q_cmp > 0:
                    latest_prices[str(q_sym).strip().upper()] = q_cmp

            for _, row in ledger_full.iterrows():
                sym = str(row.get("SYMBOL", "")).strip().upper()
                entry = row.get("ENTRY_PRICE")
                sl = row.get("STOP_LOSS")
                status = row.get("STATUS", "")
                entry = _num(entry, float("nan"))
                sl = _num(sl, float("nan"))

                if pd.isna(entry) or pd.isna(sl) or entry <= sl:
                    invested = capital * 0.10
                    shares = invested / entry if entry > 0 else 0
                else:
                    sl_dist = entry - sl
                    shares = risk_per_trade / sl_dist
                    invested = shares * entry
                    if invested > capital * 0.10:
                        invested = capital * 0.10
                        shares = invested / entry

                r_pnl = 0.0
                u_pnl = 0.0
                current_value = invested
                if status != "ACTIVE":
                    exit_px = _num(row.get("EXIT_PRICE", entry), entry)
                    r_pnl = shares * (exit_px - entry)
                    total_realized += r_pnl
                    current_value = invested + r_pnl
                    if status in ("HIT_TP", "MOMENTUM_LOST") and r_pnl > 0:
                        wins += 1
                    elif status == "HIT_SL" or r_pnl < 0:
                        losses += 1
                else:
                    current_px = _num(latest_prices.get(sym, entry), entry)
                    u_pnl = shares * (current_px - entry)
                    total_unrealized += u_pnl
                    current_value = invested + u_pnl
                    total_allocated += invested
                    active_trades_count += 1

                sim_records.append({
                    "DATE": row.get("ENTRY_DATE", ""),
                    "SYMBOL": sym,
                    "STATUS": status,
                    "INVESTED": invested,
                    "CURR_VALUE": current_value,
                    "REALIZED_PNL": r_pnl,
                    "UNREALIZED_PNL": u_pnl,
                    "TOTAL_PNL": r_pnl + u_pnl,
                    "PNL_%": ((r_pnl + u_pnl) / invested * 100) if invested > 0 else 0,
                })

            total_trades = wins + losses
            win_rate = (wins / total_trades * 100) if total_trades > 0 else 0.0
            current_equity = capital + total_realized + total_unrealized

    realized_class = "text-[#00E5FF]" if total_realized >= 0 else "text-[#F50057]"
    unrealized_class = "text-[#00E5FF]" if total_unrealized >= 0 else "text-[#F50057]"

    tiles = html.Div(
        className="grid grid-cols-1 md:grid-cols-3 gap-4 mt-4",
        children=[
            _sim_tile(
                "Portfolio Health", "#00E5FF",
                "Current Value", f"₹{current_equity:,.0f}",
                "Realized PnL", f"{'+' if total_realized >= 0 else ''}₹{total_realized:,.0f}",
                realized_class,
            ),
            _sim_tile(
                "Live Exposure", "#FFB300",
                "Active Trades", f"{active_trades_count}",
                "Allocated Cap", f"₹{total_allocated:,.0f}",
                "text-[#FFB300]",
            ),
            _sim_tile(
                "System Efficiency", "#F50057",
                "Strategy Win Rate", f"{win_rate:.1f}%",
                "Unrealized MTM", f"{'+' if total_unrealized >= 0 else ''}₹{total_unrealized:,.0f}",
                unrealized_class,
            ),
        ],
    )

    ledger_section = []
    if sim_records:
        sim_df = pd.DataFrame(sim_records)
        sim_df = sim_df.sort_values(by="DATE", ascending=False)
        sim_cols = ["SYMBOL", "STATUS", "DATE", "INVESTED", "CURR_VALUE", "REALIZED_PNL", "UNREALIZED_PNL", "TOTAL_PNL", "PNL_%"]
        sim_wide = {"SYMBOL": "minmax(150px, 1.4fr)", "DATE": "minmax(110px, 1fr)"}
        sim_tpl = _template(sim_cols, sim_wide)
        sim_status_class = {
            "ACTIVE": "text-[#f1c40f] font-semibold",
            "HIT_TP": "text-[#2ecc71] font-semibold",
            "HIT_SL": "text-[#e74c3c] font-semibold",
        }
        rows = []
        for _, r in sim_df.head(MAX_SIM_ROWS).iterrows():
            cells = []
            for c in sim_cols:
                v = r.get(c)
                if c == "SYMBOL":
                    cells.append(html.Div("-" if v is None or pd.isna(v) else str(v), className="text-on-surface font-semibold"))
                elif c == "DATE":
                    cells.append(html.Div("-" if v is None or pd.isna(v) else str(v), className="text-on-surface-variant"))
                elif c == "STATUS":
                    cells.append(html.Div("-" if v is None or pd.isna(v) else str(v), className=sim_status_class.get(str(v), "text-[#95a5a6]")))
                elif c in ("INVESTED", "CURR_VALUE"):
                    cells.append(html.Div(_f(v, "{:,.0f}", "₹"), className="text-on-surface"))
                elif c == "PNL_%":
                    n = _num(v)
                    cls = "text-[#2ecc71]" if (n is not None and n > 0) else ("text-[#e74c3c]" if (n is not None and n < 0) else "text-[#95a5a6]")
                    cells.append(html.Div(_f(v, "{:+.1f}%"), className=cls))
                else:
                    n = _num(v)
                    cls = "text-[#2ecc71]" if (n is not None and n > 0) else ("text-[#e74c3c]" if (n is not None and n < 0) else "text-[#95a5a6]")
                    cells.append(html.Div(f"{'+' if (n is not None and n >= 0) else ''}₹{n:,.0f}" if n is not None else "-", className=cls))
            rows.append(_grid_row(cells, sim_tpl))

        if len(sim_df) > MAX_SIM_ROWS:
            rows.append(
                html.Div(
                    f"Showing {MAX_SIM_ROWS} most recent of {len(sim_df)} simulated trades.",
                    className="px-4 py-2 font-label-caps text-[10px] text-outline uppercase tracking-wider",
                )
            )

        sim_header_cells = [
            html.Div(c, className="sticky left-0 z-30 bg-[#0a0a0a] pr-2 border-r border-white/10 -ml-4 pl-4 max-md:pl-3 py-3 max-md:py-2 -my-3 shadow-[8px_0_12px_-8px_rgba(0,0,0,0.55)]") if i == 0 else html.Div(c)
            for i, c in enumerate(sim_cols)
        ]

        ledger_section.append(
            html.Details(
                className="glass-panel rounded-2xl mt-4 overflow-x-auto",
                tabIndex="0",
                **{"aria-label": "Simulation ledger data table"},
                children=[
                    html.Summary("📝 View Trade-by-Trade Simulation Ledger", className="px-4 py-3 font-label-caps text-on-surface-variant uppercase tracking-wider text-xs cursor-pointer select-none outline-none"),
                    html.Div(
                        style={"minWidth": "950px"},
                        children=[
                            html.Div(
                                className="grid gap-2 px-4 max-md:px-3 py-3 max-md:py-2 font-label-caps text-xs text-on-surface-variant uppercase tracking-wider border-b border-outline-variant break-words sticky top-0 z-20 bg-[#0a0a0a]",
                                style={"gridTemplateColumns": sim_tpl},
                                children=sim_header_cells,
                            )
                        ] + rows,
                    ),
                ],
            )
        )

    return html.Details(
        className="glass-panel rounded-2xl mt-6 font-body-md",
        open=True,
        children=[
            html.Summary(f"📊 {title}", className="px-4 py-3 font-label-caps text-on-surface-variant uppercase tracking-wider text-xs cursor-pointer select-none outline-none"),
            html.Div(
                className="px-4 pb-4 border-t border-white/10 pt-2",
                children=[
                    tiles,
                ] + ledger_section
            )
        ]
    )


def _tab_legacy():
    return [
        _section_header("🔬 Phase 1: Institutional Screener (Raw ATW Unverified)"),
        legacy_table(),
    ]


def _tab_alpha():
    return [
        _section_header("Path A: Alpha Markups", "#FFB300"),
        alpha_table(ledger_path=SBIA_LEDGER),
        velocity_simulation(SBIA_LEDGER, risk_pct=0.003),
    ]


def _tab_flexgate():
    return [
        html.Details(
            className="glass-panel rounded-2xl mt-6 mb-2 font-body-md",
            style={"borderLeft": "3px solid #8ea2ff"},
            children=[
                html.Summary("ℹ️ About Path B: Base-Loading (FlexGate)", className="px-4 py-3 font-headline-sm text-[#8ea2ff] font-semibold cursor-pointer select-none outline-none"),
                html.P("These signals survived the ICT Box anomalies (exactly 2 alerts in 10 days). Trend-Following Notice: No Fixed Profit Target. Use the Chandelier Exit.", className="text-on-surface-variant text-sm px-4 pb-4 mb-0 border-t border-white/10 pt-3"),
            ],
        ),
        flexgate_table(FLEXGATE_FILE, "Run calculate_active_signals.py to generate the FlexGate Watchlist.", "⚠️ No stocks passed the strict FlexGate logic today.", ledger_path=FLEXGATE_LEDGER),
        velocity_simulation(FLEXGATE_LEDGER, risk_pct=0.002, ai_threshold=65.0, title="₹10L FlexGate Simulation Status"),
    ]


def _tab_flexgate2():
    return [
        html.Details(
            className="glass-panel rounded-2xl mt-6 mb-2 font-body-md",
            style={"borderLeft": "3px solid #e74c3c"},
            children=[
                html.Summary("ℹ️ About FlexGate 2.0 (ML Engine)", className="px-4 py-3 font-headline-sm text-[#ffb4ab] font-semibold cursor-pointer select-none outline-none"),
                html.P("These signals survived the ML Heuristic Bouncer (ATR > 3.5%) and scored ≥ 60% on the Random Forest engine.", className="text-on-surface-variant text-sm px-4 pb-4 mb-0 border-t border-white/10 pt-3"),
            ],
        ),
        flexgate_table(FLEXGATE2_FILE, "Run flexgate_2_scanner.py to generate the FlexGate 2.0 Watchlist.", "⚠️ No stocks passed the strict FlexGate 2.0 ML logic today.", ledger_path=FLEXGATE2_LEDGER),
        velocity_simulation(FLEXGATE2_LEDGER, risk_pct=0.002, ai_threshold=60.0, title="₹10L FlexGate 2.0 Simulation Status"),
    ]


def corner_table(ledger_path=None):
    df = load_csv(CORNER_FILE)

    # Reconcile against authoritative ACTIVE trades in corner_engine_ledger.csv
    if ledger_path and os.path.exists(ledger_path):
        ledger_df = load_csv(ledger_path)
        if ledger_df is not None and "STATUS" in ledger_df.columns:
            active_ledger = ledger_df[ledger_df["STATUS"] == "ACTIVE"].copy()
            if not active_ledger.empty:
                if df is None:
                    df = pd.DataFrame()
                else:
                    df = df.copy()
                    if "SYMBOL" in df.columns:
                        df["SYMBOL"] = df["SYMBOL"].astype(str).str.strip().str.upper()

                cloud_df = load_csv(CLOUD_FILE)
                cloud_prices = {}
                if cloud_df is not None and {"SYMBOL", "CLOSE"}.issubset(cloud_df.columns):
                    c_clean = cloud_df.copy()
                    c_clean["SYMBOL"] = c_clean["SYMBOL"].astype(str).str.strip().str.upper()
                    cloud_prices = c_clean.drop_duplicates("SYMBOL").set_index("SYMBOL")["CLOSE"].to_dict()

                wl_by_sym = (
                    df.drop_duplicates("SYMBOL").set_index("SYMBOL").to_dict("index")
                    if (not df.empty and "SYMBOL" in df.columns)
                    else {}
                )
                reconciled = []
                for _, a_row in active_ledger.iterrows():
                    s = str(a_row.get("SYMBOL", "")).strip().upper()
                    base = dict(wl_by_sym.get(s, {}))
                    entry_dt = pd.to_datetime(a_row.get("ENTRY_DATE", ""), format="mixed", errors="coerce")
                    base["SYMBOL"] = s
                    base["DATE"] = entry_dt.strftime("%Y-%m-%d") if pd.notna(entry_dt) else str(a_row.get("ENTRY_DATE", ""))
                    base["ENTRY_PRICE"] = a_row.get("ENTRY_PRICE")
                    base["CLOSE"] = cloud_prices.get(s, base.get("CLOSE", a_row.get("ENTRY_PRICE", 0.0)))
                    base["STOP_LOSS"] = a_row.get("STOP_LOSS")
                    base["TAKE_PROFIT"] = a_row.get("TAKE_PROFIT")
                    base["ATR14"] = a_row.get("ATR14", base.get("ATR14"))
                    if not base.get("ARCHETYPE") or pd.isna(base.get("ARCHETYPE")):
                        base["ARCHETYPE"] = a_row.get("ARCHETYPE", "")
                    if base.get("FLOAT_ABSORBED_PCT") is None or pd.isna(base.get("FLOAT_ABSORBED_PCT")):
                        base["FLOAT_ABSORBED_PCT"] = a_row.get("FLOAT_ABSORBED_PCT")
                    if not base.get("PROMOTER_DIRECTION") or pd.isna(base.get("PROMOTER_DIRECTION")):
                        base["PROMOTER_DIRECTION"] = "unknown"
                    if not base.get("RISK_FLAGS") or pd.isna(base.get("RISK_FLAGS")):
                        base["RISK_FLAGS"] = "Clean Setup"
                    if not base.get("CONVINCING_REASON") or pd.isna(base.get("CONVINCING_REASON")):
                        base["CONVINCING_REASON"] = "-"
                    reconciled.append(base)
                if reconciled:
                    df = pd.DataFrame(reconciled)

    if df is None:
        return _empty_panel("Run corner_spike_scanner.py to generate the Corner Spike Watchlist.")
    if df.empty:
        return _empty_panel("⚠️ No stocks passed the strict Corner Spike filters today (all clean/disciplined).")

    if "DATE" in df.columns:
        df["_DATE_SORT"] = pd.to_datetime(df["DATE"], format="mixed", errors="coerce")
        df = df.sort_values(by="_DATE_SORT", ascending=False).drop(columns=["_DATE_SORT"])
        df = df.assign(DATE=_fmt_date(df["DATE"]))

    quotes = get_live_quotes()
    cols = ["SYMBOL", "ARCHETYPE", "DATE", "PROMOTER_DIRECTION", "ENTRY_PRICE", "CMP", "SL_PROXIMITY", "STOP_LOSS", "TAKE_PROFIT", "ATR_PCT", "FREE_FLOAT_CR", "FLOAT_ABSORBED_PCT", "ATW", "RISK_FLAGS", "CONVINCING_REASON"]
    avail = [c for c in cols if c in df.columns or c in ("CMP", "SL_PROXIMITY")]
    wide = {
        "SYMBOL": "minmax(130px, 1.3fr)",
        "ARCHETYPE": "minmax(150px, 1.5fr)",
        "DATE": "minmax(105px, 1fr)",
        "PROMOTER_DIRECTION": "minmax(120px, 1.2fr)",
        "ENTRY_PRICE": "minmax(110px, 1.1fr)",
        "CMP": "minmax(125px, 1.2fr)",
        "SL_PROXIMITY": "minmax(145px, 1.4fr)",
        "STOP_LOSS": "minmax(140px, 1.4fr)",
        "TAKE_PROFIT": "minmax(140px, 1.4fr)",
        "ATR_PCT": "minmax(85px, 0.85fr)",
        "FREE_FLOAT_CR": "minmax(95px, 0.95fr)",
        "FLOAT_ABSORBED_PCT": "minmax(95px, 0.95fr)",
        "ATW": "minmax(105px, 1.05fr)",
        "RISK_FLAGS": "minmax(190px, 1.9fr)",
        "CONVINCING_REASON": "minmax(260px, 2.6fr)",
    }
    labels = {
        "CMP": "CMP (LIVE)",
        "SL_PROXIMITY": "SL PROXIMITY",
        "PROMOTER_DIRECTION": "PROMOTER",
        "STOP_LOSS": "STOP LOSS",
        "TAKE_PROFIT": "TAKE PROFIT",
        "ATR_PCT": "ATR (%)",
        "FREE_FLOAT_CR": "FLOAT (CR)",
        "FLOAT_ABSORBED_PCT": "ABSORBED %",
        "ATW": "WHALE TICKET",
        "RISK_FLAGS": "RISK FLAGS",
        "CONVINCING_REASON": "BUY THESIS",
    }
    tpl = _template(avail, wide)

    prom_badges = {
        "increasing": "bg-[rgba(46,204,113,0.15)] text-[#2ecc71] border border-[rgba(46,204,113,0.3)]",
        "flat": "bg-white/5 text-on-surface-variant border border-white/10",
        "decreasing": "bg-[rgba(231,76,60,0.15)] text-[#e74c3c] border border-[rgba(231,76,60,0.3)]",
        "unknown": "text-on-surface-variant",
    }
    archetype_badges = {
        "MICRO_CAP_SQUEEZE": "bg-[rgba(90,240,179,0.15)] text-[#5af0b3] border border-[rgba(90,240,179,0.35)]",
        "SMALL_CAP_BREAKOUT": "bg-[rgba(142,162,255,0.15)] text-[#8ea2ff] border border-[rgba(142,162,255,0.35)]",
    }

    rows = []
    for _, r in df.iterrows():
        sym = str(r.get("SYMBOL", "")).strip().upper()
        entry = r.get("ENTRY_PRICE") if pd.notna(r.get("ENTRY_PRICE")) else r.get("CLOSE")
        close = r.get("CLOSE")
        sl = r.get("STOP_LOSS")
        tp = r.get("TAKE_PROFIT")
        q = quotes.get(sym, {})
        cmp_val = q.get("cmp") or close or entry
        prox = compute_trade_proximity(sym, entry, sl, tp, None, cmp=cmp_val)

        cells = []
        for c in avail:
            if c == "SYMBOL":
                cells.append(html.Div(sym, className="font-semibold text-on-surface"))
            elif c == "CMP":
                pnl_str = f" ({'+' if prox['pnl_pct'] >= 0 else ''}{prox['pnl_pct']:.1f}%)" if prox['pnl_pct'] is not None else ""
                color_cls = "text-[#2ecc71]" if (prox['pnl_pct'] is not None and prox['pnl_pct'] >= 0) else ("text-[#e74c3c]" if (prox['pnl_pct'] is not None and prox['pnl_pct'] < 0) else "text-on-surface")
                cells.append(html.Div([
                    html.Span(f"₹{cmp_val:.2f}" if cmp_val else "-", className="font-semibold text-on-surface font-mono tabular-nums"),
                    html.Span(pnl_str, className=f"text-xs ml-1 font-bold {color_cls}")
                ]))
            elif c == "SL_PROXIMITY":
                cells.append(html.Div(
                    prox["badge_text"],
                    className="text-xs font-bold px-2.5 py-0.5 rounded-full w-fit whitespace-nowrap",
                    style={"backgroundColor": prox["badge_bg"], "color": prox["badge_fg"]}
                ))
            elif c == "ARCHETYPE":
                arch = str(r.get(c, ""))
                badge = archetype_badges.get(arch, "text-on-surface")
                cells.append(html.Div(f"⚡ {arch.replace('_', ' ')}", className=f"px-2 py-0.5 rounded-full text-xs font-semibold w-fit {badge}"))
            elif c == "PROMOTER_DIRECTION":
                pdir = str(r.get(c, "")).lower()
                badge = prom_badges.get(pdir, "text-on-surface")
                icon = "▲ " if pdir == "increasing" else ("▼ " if pdir == "decreasing" else "▬ ")
                cells.append(html.Div(f"{icon}{pdir.upper()}", className=f"px-2 py-0.5 rounded-full text-xs font-semibold w-fit {badge}"))
            elif c == "RISK_FLAGS":
                flags = str(r.get(c, "Clean Setup"))
                if "⚠️" in flags:
                    cells.append(html.Div(flags, className="px-2 py-0.5 rounded-md text-xs font-medium w-fit bg-[rgba(245,158,11,0.15)] text-[#f59e0b] border border-[rgba(245,158,11,0.3)]"))
                else:
                    cells.append(html.Div("✓ Clean", className="px-2 py-0.5 rounded-md text-xs font-medium w-fit bg-[rgba(46,204,113,0.15)] text-[#2ecc71] border border-[rgba(46,204,113,0.3)]"))
            elif c == "STOP_LOSS":
                cells.append(html.Div(_sl_tp_str(r.get(c), entry), className="text-error font-medium whitespace-nowrap font-mono tabular-nums text-right"))
            elif c == "TAKE_PROFIT":
                cells.append(html.Div(_sl_tp_str(r.get(c), entry, "+"), className="text-[#2ecc71] font-medium whitespace-nowrap font-mono tabular-nums text-right"))
            elif c in ("ENTRY_PRICE", "CLOSE", "ATR14"):
                cells.append(html.Div(_f(r.get(c), "{:.2f}", "₹"), className="text-on-surface whitespace-nowrap font-mono tabular-nums text-right"))
            elif c == "ATR_PCT":
                cells.append(html.Div(_f(r.get(c), "{:.2f}%"), className="text-primary font-semibold whitespace-nowrap font-mono tabular-nums text-right"))
            elif c == "FREE_FLOAT_CR":
                cells.append(html.Div(_f(r.get(c), "{:,.1f} Cr", "₹"), className="text-on-surface whitespace-nowrap font-mono tabular-nums text-right"))
            elif c == "FLOAT_ABSORBED_PCT":
                cells.append(html.Div(_f(r.get(c), "{:.2f}%"), className="text-on-surface font-semibold whitespace-nowrap font-mono tabular-nums text-right"))
            elif c == "ATW":
                cells.append(html.Div(_f(r.get(c), "{:,.0f}", "₹"), className="text-on-surface whitespace-nowrap font-mono tabular-nums text-right"))
            elif c == "CONVINCING_REASON":
                cells.append(html.Div(str(r.get(c, "-")), className="text-on-surface text-xs leading-relaxed"))
            else:
                raw = r.get(c)
                cells.append(html.Div("-" if raw is None or pd.isna(raw) else str(raw), className="text-on-surface"))
        rows.append(_grid_row(cells, tpl))

    return _grid_table(avail, rows, min_width=1800, wide=wide, labels=labels)


def _tab_corner():
    df = load_csv(CORNER_FILE)
    active_count = len(df) if df is not None and not df.empty else 0
    top_conviction = "👑 #1 Conviction: GUJJUBHAI (Founder Stake +36.4%)"
    if df is not None and not df.empty and "SYMBOL" in df.columns:
        top_sym = str(df.iloc[0]["SYMBOL"])
        top_conviction = f"👑 #1 Conviction: {top_sym}"
        if top_sym == "GUJJUBHAI":
            top_conviction += " (Founder Stake +36.4%)"

    return [
        html.Details(
            className="glass-panel rounded-2xl mt-6 mb-2 font-body-md",
            style={"borderLeft": "3px solid #5af0b3"},
            open=True,
            children=[
                html.Summary("⚡ Corner Spike Engine (Micro-Cap Squeeze & Small-Cap Quiet Breakout)", className="px-4 py-3 font-headline-sm text-[#5af0b3] font-semibold cursor-pointer select-none outline-none"),
                html.Div(
                    className="px-4 pb-4 border-t border-white/10 pt-3",
                    children=[
                        html.P("Empirical microstructure engine combining float scarcity, founder accumulation (increasing promoter stake), real ATR14 trailing stops, and anti-crowding concurrency throttles.", className="text-on-surface-variant text-sm mb-3"),
                        html.Div(
                            className="flex flex-wrap items-center gap-2 pt-1",
                            children=[
                                html.Span(f"🟢 {active_count} Active Setups", className="px-2.5 py-1 rounded-full text-xs font-semibold bg-[rgba(46,204,113,0.15)] text-[#2ecc71] border border-[rgba(46,204,113,0.3)]"),
                                html.Span(top_conviction, className="px-2.5 py-1 rounded-full text-xs font-semibold bg-[rgba(90,240,179,0.15)] text-[#5af0b3] border border-[rgba(90,240,179,0.35)]"),
                                html.Span("🛡️ Real ATR-14 Volatility Stops", className="px-2.5 py-1 rounded-full text-xs font-semibold bg-[rgba(142,162,255,0.15)] text-[#8ea2ff] border border-[rgba(142,162,255,0.3)]"),
                            ],
                        ),
                    ],
                ),
            ],
        ),
        corner_table(ledger_path=CORNER_LEDGER),
        velocity_simulation(CORNER_LEDGER, risk_pct=0.002, title="₹10L Corner Spike Simulation Status"),
    ]


TAB_BUILDERS = {
    "legacy": _tab_legacy,
    "alpha": _tab_alpha,
    "flexgate": _tab_flexgate,
    "flexgate2": _tab_flexgate2,
    "corner": _tab_corner,
}


@dash.callback(
    Output("engine-tab-content", "children"),
    Input("engine-tabs", "value"),
    prevent_initial_call=True,
)
def render_engine_tab(tab_value):
    builder = TAB_BUILDERS.get(tab_value)
    if builder is None:
        return html.Div("Unknown engine tab.", className="glass-panel rounded-xl p-6 font-body-md text-outline text-center")
    return builder()


def layout():
    legacy_count = _get_count(LEGACY_FILE)
    alpha_count = _get_count(ALPHA_FILE)
    flexgate_count = _get_count(FLEXGATE_FILE)
    flexgate2_count = _get_count(FLEXGATE2_FILE)
    corner_count = _get_count(CORNER_FILE)

    return html.Div(
        className="px-4 md:px-6 pt-6 pb-32 w-full flex flex-col gap-4 relative",
        children=[
            html.Section(
                className="flex flex-col gap-1",
                children=[
                    html.H1("Institutional Signals", className="font-display-lg text-headline-lg md:text-[36px] text-on-surface tracking-tight"),
                    html.P("Multi-Strategy Execution Engine — high-conviction data signals for professional trading.", className="font-body-md text-on-surface-variant"),
                ],
            ),
            html.Details(
                className="glass-panel rounded-2xl font-body-md text-on-surface-variant",
                children=[
                    html.Summary("ℹ️ Path A: High-Velocity Alpha Markups · Path B: Quiet Base-Loading Breakouts", className="px-4 py-2.5 font-label-caps text-on-surface-variant uppercase tracking-wider text-xs cursor-pointer select-none outline-none min-h-[44px] flex items-center"),
                    html.Div(
                        className="px-4 pb-4 border-t border-white/10 pt-3",
                        children=[
                            "This dual-engine system isolates distinct institutional profiles: ",
                            html.Strong("High-Velocity Alpha Markups (Path A)", className="text-on-surface"),
                            " and ",
                            html.Strong("Quiet Base-Loading Breakouts (Path B)", className="text-on-surface"),
                            ".",
                        ]
                    )
                ],
            ),
            html.Div(
                className="w-full overflow-x-auto hide-scrollbar touch-pan-x mb-2 sticky top-0 z-20 bg-[#0a0a0a]/90 backdrop-blur-xl py-2",
                tabIndex="0",
                **{"aria-label": "Engine selection tabs"},
                children=[
                    dcc.Tabs(
                        id="engine-tabs",
                        value="alpha",
                        parent_className="w-full",
                        className="flex flex-row gap-2 pb-2",
                        parent_style={"borderBottom": "none", "backgroundColor": "transparent", "overflowX": "auto"},
                        children=[
                            dcc.Tab(label=f"🏆 SBIA Alpha{alpha_count}", value="alpha", style=TAB_STYLE, selected_style=TAB_STYLE_SELECTED),
                            dcc.Tab(label=f"🔭 FlexGate{flexgate_count}", value="flexgate", style=TAB_STYLE, selected_style=TAB_STYLE_SELECTED),
                            dcc.Tab(label=f"🤖 FlexGate 2.0{flexgate2_count}", value="flexgate2", style=TAB_STYLE, selected_style=TAB_STYLE_SELECTED),
                            dcc.Tab(label=f"⚡ Corner Spike{corner_count}", value="corner", style=TAB_STYLE, selected_style=TAB_STYLE_SELECTED),
                            dcc.Tab(label=f"🔬 Legacy{legacy_count}", value="legacy", style=TAB_STYLE, selected_style=TAB_STYLE_SELECTED),
                        ],
                    )
                ]
            ),
            html.Div(id="engine-tab-content", children=_tab_alpha()),
        ],
    )
