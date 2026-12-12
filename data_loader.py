"""
data_loader.py  --  fetch Google Sheet tabs and turn them into typed DataFrames.

Nothing here assumes a column exists unless the Apps Script is the source of it
(post-test / AI tabs: the script defines their headers). Columns of the form are
discovered from the CSV itself.

Requirements:  pip install pandas requests
Sheets must be shared as "Anyone with the link: Viewer".
"""

from __future__ import annotations

import io
import logging
import re
from collections import Counter
from pathlib import Path

import pandas as pd
import requests

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- CONFIG ----
FORM_SHEET_ID = "1u-VxHsjEw0qoIZzlyaMS4peOC54i2Vdo0jaR6EqB5KY"
FORM_GID = "143891669"

WEBSITE_SHEET_ID = "14RulE2oZtleyMyaRalyjQmcrN2qyZ-5WraHEonOh0Ic"
RESPONSES_GID = "1768106765"
AI_GID = "752662686"

CACHE_DIR = Path("data_cache")

# Optional cosmetic short names: (substring of the original header, short name).
# A hint that matches nothing is simply ignored; anything unmatched gets a slug.
NAME_HINTS = [
    ("what a condition", "condition"), ("what a loop", "loop"),
    ("what a function", "function"), ("recursive call", "recursion"),
    ("what an algorithm", "algorithm"), ("what algorithmic complexity", "complexity"),
    ("big o notation", "bigo_notation"), ("identify the big o", "bigo_identify"),
    ("think about your confidence", "open_confidence_change"),
    ("describe a moment that felt", "open_demanding_easy"),
    ("how did you decide", "open_prediction_reasoning"),
    ("where, if anywhere", "open_stuck"),
    ("(optional) if the ai tutor", "open_ai_question"),
    ("on the website you just visited", "used_chatbot"),
]

# Columns the Apps Script is guaranteed to write (see Code.gs)
POSTTEST_REQUIRED = ["Timestamp", "ParticipantID", "Group"]
AI_REQUIRED = ["Timestamp", "ParticipantID", "Seq"]


# -------------------------------------------------------------- fetching ----
def fetch_csv(sheet_id: str, gid: str, offline: bool = False) -> pd.DataFrame:
    """Download one tab as raw strings (cached to disk). offline=True reads the cache."""
    CACHE_DIR.mkdir(exist_ok=True)
    cache_file = CACHE_DIR / f"{sheet_id[:10]}_{gid}.csv"

    if offline:
        raw = cache_file.read_bytes()
    else:
        resp = requests.get(
            f"https://docs.google.com/spreadsheets/d/{sheet_id}/export",
            params={"format": "csv", "gid": gid}, timeout=30,
        )
        resp.raise_for_status()
        if "text/csv" not in resp.headers.get("Content-Type", ""):
            raise PermissionError(
                f"Sheet {sheet_id} (gid={gid}) did not return CSV. "
                "Is it shared as 'Anyone with the link can view'?"
            )
        raw = resp.content
        cache_file.write_bytes(raw)

    return pd.read_csv(io.StringIO(raw.decode("utf-8")), dtype=str,
                       keep_default_na=False, na_values=[""])


# -------------------------------------------------------------- cleaning ----
_DATE_RE = re.compile(r"^\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}[ T]\d{1,2}:\d{2}")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T")


def drop_empty(df: pd.DataFrame, name: str) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    df = df.dropna(how="all")
    empty_cols = [c for c in df.columns if df[c].isna().all()]
    if empty_cols:
        log.info("[%s] dropped %d empty column(s): %s", name, len(empty_cols),
                 [c[:40] for c in empty_cols])
    return df.drop(columns=empty_cols).reset_index(drop=True)


def infer_types(df: pd.DataFrame) -> pd.DataFrame:
    """Datetime if every value looks like a date, numeric if every value parses, else text."""
    df = df.copy()
    for c in df.columns:
        s = df[c]
        vals = s.dropna().astype(str)
        if vals.empty:
            continue
        is_date = vals.str.match(_DATE_RE)
        if is_date.all():
            if vals.str.match(_ISO_RE).all():
                df[c] = pd.to_datetime(s, utc=True, errors="coerce")
            else:
                df[c] = pd.to_datetime(s, dayfirst=True, errors="coerce")
            continue
        if is_date.any():  # partly date-like: tell the user which values blocked the conversion
            log.warning("Column %r looks like a date but %d value(s) don't match: %s",
                        c[:40], (~is_date).sum(), vals[~is_date].head(5).tolist())
            continue
        num = pd.to_numeric(vals.str.replace(",", ".", regex=False), errors="coerce")
        if num.notna().all():
            df[c] = pd.to_numeric(s.str.replace(",", ".", regex=False), errors="coerce")
    return df


def _require(df: pd.DataFrame, required: list[str], name: str) -> None:
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise KeyError(f"[{name}] missing column(s) {missing}. "
                       f"Columns found: {list(df.columns)}. Wrong gid?")


# ------------------------------------------------------------ form names ----
def _slug(text: str, n: int = 40) -> str:
    return re.sub(r"[^0-9a-z]+", "_", text.lower()).strip("_")[:n].strip("_")


def _short(text: str, hints) -> str:
    low = text.lower()
    return next((s for k, s in hints if k in low), None) or _slug(text)


def rename_form_columns(df: pd.DataFrame, hints=NAME_HINTS) -> tuple[pd.DataFrame, pd.Series]:
    """Names derived from the real headers. Likert items ('... [item]') get a prefix:
    appears once -> pre_, twice -> pre_/post_ (by column order), more -> t1_, t2_, ...
    The first datetime column becomes 'form_timestamp'. Returns (df, mapping)."""
    items = {c: c[c.index("[") + 1: c.rindex("]")] for c in df.columns if "[" in c and "]" in c}
    totals, seen, names = Counter(items.values()), Counter(), {}

    for c in df.columns:
        if c in items:
            item = items[c]
            seen[item] += 1
            k = seen[item]
            prefix = "pre" if totals[item] == 1 else ("pre" if k == 1 else "post") \
                if totals[item] == 2 else f"t{k}"
            names[c] = f"{prefix}_{_short(item, hints)}"
        elif pd.api.types.is_datetime64_any_dtype(df[c]) and "form_timestamp" not in names.values():
            names[c] = "form_timestamp"
        else:
            names[c] = _short(c, hints)

    used, final = Counter(), {}
    for c, n in names.items():
        used[n] += 1
        final[c] = n if used[n] == 1 else f"{n}_{used[n]}"

    return df.rename(columns=final), pd.Series(final, name="new_name").rename_axis("original_header")


# --------------------------------------------------------------- loaders ----
def load_form(sheet_id=FORM_SHEET_ID, gid=FORM_GID, offline=False):
    """Returns (form_df, column_mapping)."""
    df = infer_types(drop_empty(fetch_csv(sheet_id, gid, offline), "form"))
    if not any(pd.api.types.is_datetime64_any_dtype(df[c]) for c in df.columns):
        raise ValueError(f"[form] no timestamp-like column found. Columns: {list(df.columns)}")
    return rename_form_columns(df)


def load_posttest(sheet_id=WEBSITE_SHEET_ID, gid=RESPONSES_GID, offline=False):
    df = infer_types(drop_empty(fetch_csv(sheet_id, gid, offline), "posttest"))
    _require(df, POSTTEST_REQUIRED, "posttest")
    df = df[df["ParticipantID"].notna() & (df["ParticipantID"] != "TEST")]
    return df.rename(columns={"Timestamp": "posttest_timestamp"}).reset_index(drop=True)


def _snake(c: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", c).lower()


def load_ai(sheet_id=WEBSITE_SHEET_ID, gid=AI_GID, offline=False):
    """One row per AI exchange; all columns except ParticipantID get an 'ai_' prefix."""
    df = infer_types(drop_empty(fetch_csv(sheet_id, gid, offline), "ai"))
    _require(df, AI_REQUIRED, "ai")
    df = df[df["ParticipantID"].notna() & (df["ParticipantID"] != "TEST")]
    df = df.rename(columns={c: f"ai_{_snake(c)}" for c in df.columns if c != "ParticipantID"})
    return df.sort_values(["ParticipantID", "ai_seq"]).reset_index(drop=True)


def describe(df: pd.DataFrame, name: str) -> pd.DataFrame:
    """Schema report: dtype and non-empty count per column."""
    rep = pd.DataFrame({"dtype": df.dtypes.astype(str), "non_null": df.notna().sum()})
    print(f"\n=== {name}: {len(df)} rows, {df.shape[1]} columns ===")
    print(rep.to_string())
    return rep


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    pd.set_option("display.width", 250, "display.max_colwidth", 90, "display.max_rows", 200)
    form, mapping = load_form()
    print("\nForm header -> column name:\n", mapping.to_string())
    describe(form, "form")
    describe(load_posttest(), "posttest")
    describe(load_ai(), "ai")