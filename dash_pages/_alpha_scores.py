"""Score open Alpha positions against the latest market snapshot for display."""
from functools import lru_cache
import logging
from pathlib import Path
from pickle import UnpicklingError

import joblib
import numpy as np
import pandas as pd


logger = logging.getLogger(__name__)
MODEL_FEATURES = ["SIS", "Whale_Density", "Implied_Trades"]
SCORE_COLUMNS = [*MODEL_FEATURES, "AI_WIN_PROBABILITY"]
ACTIVITY = ["ATW", "DELIVERY_TURNOVER", "DELIV_PER"]
INPUT_COLUMNS = [*ACTIVITY, *(f"{col}_3M" for col in ACTIVITY)]
MARKET = Path("data/combined_dashboard_live.csv")
SURVIVORS = Path("data/survivors_archive.csv")
MODEL = Path("shadow_box_model.pkl")


def score_snapshot(market, survivors, model):
    """Reproduce Path A's 45-trigger-date peer ranks, including repeated triggers."""
    dates = pd.to_datetime(market["DATE"], format="mixed", errors="coerce").dt.normalize()
    session = dates.max()
    latest = market.loc[dates.eq(session)]
    if "ISIN" in latest:
        latest = latest.loc[latest["ISIN"].astype("string").str.startswith("INE", na=False)]
    latest = latest.set_index("SYMBOL", verify_integrity=True)[INPUT_COLUMNS]
    latest = latest.apply(pd.to_numeric, errors="coerce")

    dates = pd.to_datetime(survivors["DATE"], format="mixed", errors="coerce").dt.normalize()
    eligible_dates = pd.Index(dates[dates.le(session)].unique()).sort_values()[-45:]
    pool = survivors.loc[dates.isin(eligible_dates)].copy()
    # The engine fills gaps in the ranking population from the survivor archive.
    # Only symbols with complete, positive session inputs can receive a current score.
    inputs = latest.reindex(pool["SYMBOL"]).set_axis(pool.index)
    has_current_inputs = (np.isfinite(inputs) & inputs.gt(0)).all(axis=1)
    archive_inputs = pool.reindex(columns=INPUT_COLUMNS).apply(pd.to_numeric, errors="coerce")
    inputs = inputs.fillna(archive_inputs)
    ranks = {}
    for col in ACTIVITY:
        baseline = inputs[f"{col}_3M"]
        ratio = inputs[col].div(baseline.where(baseline.gt(0))).where(baseline.gt(0), 0)
        ranks[col] = ratio.rank(pct=True, na_option="bottom")

    sis = (
        (1 + ranks["ATW"]) ** 0.50
        * (1 + ranks["DELIVERY_TURNOVER"]) ** 0.30
        * (1 + ranks["DELIV_PER"]) ** 0.20 - 1
    )
    # Traded symbols have identical current inputs on each of their trigger rows.
    inputs = inputs.loc[has_current_inputs]
    features = pd.DataFrame({"SIS": sis.loc[inputs.index]})
    features["Whale_Density"] = inputs["ATW"] / inputs["DELIVERY_TURNOVER"] * 100_000
    features["Implied_Trades"] = inputs["DELIVERY_TURNOVER"] / inputs["ATW"]
    features.index = pool.loc[has_current_inputs, "SYMBOL"]
    scores = features.loc[~features.index.duplicated()].copy()
    scores["AI_WIN_PROBABILITY"] = np.nan
    if not scores.empty:
        scores["AI_WIN_PROBABILITY"] = model.predict_proba(scores[MODEL_FEATURES])[:, 1] * 100
    return session, scores


@lru_cache(maxsize=1)
def _load_snapshot(market_version, archive_version, model_version):
    return score_snapshot(
        pd.read_csv(market_version[0]),
        pd.read_csv(archive_version[0]),
        joblib.load(model_version[0]),
    )


def latest_alpha_scores():
    try:
        versions = [(path, path.stat().st_mtime_ns) for path in (MARKET, SURVIVORS, MODEL)]
        return _load_snapshot(*versions)
    except (OSError, ValueError, KeyError, EOFError, UnpicklingError) as exc:
        logger.warning("Current Alpha scores unavailable: %s", exc)
        return pd.NaT, pd.DataFrame(columns=SCORE_COLUMNS, dtype=float)
