"""
matcher.py  --  match form rows to post-test rows, attach AI exchanges.

Uses only columns that exist in the DataFrames produced by data_loader.py.
Requirements: pip install scipy
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
from scipy.optimize import linear_sum_assignment

import data_loader as dl

log = logging.getLogger(__name__)

MAX_DELAY_S = 2 * 3600     # form submitted at most 2 h after the post-test
CLOCK_SKEW_S = 600         # ...or up to 10 min before it
BIG = 1e12                 # cost of a forbidden pair (costs are squared seconds)

# Participants to flag (not drop): {ParticipantID: reason}
EXCLUDE = {"P-GSY6-AZHR": "answered yes to everything, incl. a chatbot that did not exist"}


def match_form_to_posttest(form, post, form_ts="form_timestamp", post_ts="posttest_timestamp",
                           form_score_col=None, post_score_col="Score",
                           max_delay_s=MAX_DELAY_S, clock_skew_s=CLOCK_SKEW_S):
    """One-to-one matching on timestamps (optionally also on equal score).
    Returns [(form_idx, post_idx, delay_s)]. Squared delay breaks ties between permutations."""
    f = form[form_ts].to_numpy(dtype="datetime64[ns]")
    p = post[post_ts].to_numpy(dtype="datetime64[ns]")
    delta = (f[:, None] - p[None, :]) / np.timedelta64(1, "s")   # form - post, seconds

    forbidden = np.isnan(delta) | (delta < -clock_skew_s) | (delta > max_delay_s)

    if form_score_col and form_score_col in form.columns and post_score_col in post.columns:
        fs = form[form_score_col].to_numpy(dtype=float)[:, None]
        ps = post[post_score_col].to_numpy(dtype=float)[None, :]
        forbidden |= ~np.isnan(fs) & ~np.isnan(ps) & (fs != ps)
        log.info("Score check enabled (%s vs %s)", form_score_col, post_score_col)
    else:
        log.info("No usable form score column: matching on timestamps only")

    cost = np.where(forbidden, BIG, np.nan_to_num(delta, nan=0.0) ** 2)
    rows, cols = linear_sum_assignment(cost)
    return [(i, j, float(delta[i, j])) for i, j in zip(rows, cols) if cost[i, j] < BIG]


def summarise_ai(ai: pd.DataFrame) -> pd.DataFrame:
    g = ai.groupby("ParticipantID")
    out = {"ai_n_rows": g.size()}
    if "ai_question" in ai:
        out["ai_questions"] = g["ai_question"].agg(lambda s: " || ".join(s.dropna().astype(str)))
    if "ai_reply" in ai:
        out["ai_replies"] = g["ai_reply"].agg(lambda s: " || ".join(s.dropna().astype(str)))
    if "ai_latency_ms" in ai:
        out["ai_mean_latency_ms"] = g["ai_latency_ms"].mean()
    if "ai_reply_ok" in ai:
        out["ai_n_reply_failed"] = g["ai_reply_ok"].agg(lambda s: int((s == 0).sum()))
    return pd.DataFrame(out).reset_index()


def build_dataset(form, post, ai, exclude=EXCLUDE, **match_kwargs):
    """Returns (participants, ai_long)."""
    pairs = match_form_to_posttest(form, post, **match_kwargs)
    pair_df = pd.DataFrame(pairs, columns=["_f", "_p", "delay_s"])

    merged = (form.assign(_f=form.index).merge(pair_df, on="_f", how="left")
              .merge(post.assign(_p=post.index), on="_p", how="outer", indicator=True))
    merged["match_status"] = merged["_merge"].map(
        {"both": "matched", "left_only": "form_only", "right_only": "posttest_only"})
    merged = merged.drop(columns=["_f", "_p", "_merge"])

    # AI summary: exact join on ParticipantID
    merged = merged.merge(summarise_ai(ai), on="ParticipantID", how="left")
    has_post = merged["ParticipantID"].notna()
    for c in ("ai_n_rows", "ai_n_reply_failed"):
        if c in merged:
            merged.loc[has_post, c] = merged.loc[has_post, c].fillna(0)
    if "AI_Count" in merged:
        merged["ai_count_mismatch"] = has_post & (merged["AI_Count"].fillna(0) != merged["ai_n_rows"])

    merged["excluded"] = merged["ParticipantID"].isin(exclude)
    merged["exclusion_reason"] = merged["ParticipantID"].map(exclude)

    sort_key = merged["form_timestamp"].fillna(merged["posttest_timestamp"])
    participants = merged.assign(_s=sort_key).sort_values("_s").drop(columns="_s").reset_index(drop=True)

    # one row per AI exchange + participant-level columns
    ai_cols = {"ai_n_rows", "ai_questions", "ai_replies", "ai_mean_latency_ms",
                "ai_n_reply_failed", "ai_count_mismatch"}
    part = participants[participants["ParticipantID"].notna()]
    part = part.drop(columns=[c for c in part.columns
                              if c in ai_cols or (c in ai.columns and c != "ParticipantID")])
    ai_long = ai.merge(part, on="ParticipantID", how="left")
    ai_long["match_status"] = ai_long["match_status"].fillna("no_response_row")

    log.info("Matching: %s", participants["match_status"].value_counts().to_dict())
    if "ai_count_mismatch" in participants and participants["ai_count_mismatch"].any():
        log.warning("AI_Count != logged exchanges for: %s",
                    participants.loc[participants["ai_count_mismatch"], "ParticipantID"].tolist())
    if (ai_long["match_status"] == "no_response_row").any():
        log.warning("%d AI exchanges have no Responses row", (ai_long["match_status"] == "no_response_row").sum())
    return participants, ai_long


def load_all(offline=False, **kwargs):
    form, _ = dl.load_form(offline=offline)
    post = dl.load_posttest(offline=offline)
    ai = dl.load_ai(offline=offline)
    log.info("form=%d  posttest=%d  ai=%d", len(form), len(post), len(ai))
    return build_dataset(form, post, ai, **kwargs)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    pd.set_option("display.width", 250, "display.max_columns", None)
    participants, ai_long = load_all()

    # ---- quick sanity check -------------------------------------------------
    matched = participants[participants["match_status"] == "matched"]

    # 1) columns that are 100% NaN everywhere = always a bug
    dead = [c for c in participants.columns if participants[c].isna().all()]
    print("Fully empty columns:", dead or "none")

    # 2) NaN inside matched rows (should only be the optional questions)
    nan_matched = matched.isna().sum()
    nan_matched = nan_matched[nan_matched > 0]
    print("\nNaN in matched rows (expected: open_* questions, used_chatbot, AI-only cols for control):")
    print(nan_matched.to_string() if len(nan_matched) else "none")

    # 3) simple consistency checks
    print("\nChecks:")
    print(" - every form row used once:      ", participants["form_timestamp"].notna().sum() == len(dl.load_form(offline=True)[0]))
    print(" - ParticipantID unique:          ", participants["ParticipantID"].dropna().is_unique)
    print(" - AI_Count == logged exchanges:  ", (matched["AI_Count"] == matched["ai_n_rows"]).all())
    print(" - Score == sum of Q*_ok:         ", (matched[[f"Q{i}_ok" for i in range(1, 11)]].sum(axis=1) == matched["Score"]).all())
    print(" - AI exchanges all kept:         ", len(ai_long) == len(dl.load_ai(offline=True)))

    print("\nMatch status:", participants["match_status"].value_counts().to_dict())