"""Read-only table profiling. Run with SOURCE [--table NAME | --sheet NAME] --goal auto."""
import argparse
import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd

SQLITE = (".sqlite", ".sqlite3", ".db", ".db3")


def _tables(db):
    return [row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
    )]


def read_table(source, *, table=None, sheet=0, encoding="utf-8-sig"):
    """Read one table. Ambiguous databases require an explicit table name."""
    path = Path(source).resolve(strict=True)
    suffix = path.suffix.lower()
    if suffix in (".csv", ".tsv"):
        frame = pd.read_csv(path, sep="\t" if suffix == ".tsv" else ",", encoding=encoding,
                            float_precision="round_trip")
    elif suffix == ".xlsx":
        frame = pd.read_excel(path, sheet_name=sheet, engine="openpyxl")
    elif suffix in (".json", ".jsonl", ".ndjson"):
        with path.open(encoding=encoding) as stream:
            if suffix == ".json":
                obj = json.load(stream)
                frame = pd.json_normalize(obj) if isinstance(obj, list) else pd.DataFrame(obj)
            else:
                frame = pd.json_normalize([json.loads(s) for s in stream if s.strip()])
    elif suffix in SQLITE:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            names = _tables(db)
            if table is None and len(names) == 1:
                table = names[0]
            if table not in names:
                raise ValueError(f"Select one SQLite table from {names}")
            quoted = table.replace('"', '""')
            frame = pd.read_sql_query(f'SELECT * FROM "{quoted}"', db)
    else:
        raise ValueError(f"Unsupported source type {suffix}")
    frame.columns = frame.columns.map(str)
    if not frame.columns.is_unique:
        raise ValueError("Duplicate column names")
    return frame


def select_rows(frame, where=None):
    """Equality filters joined by AND. JSON null selects missing entries."""
    for key, value in (where or {}).items():
        col = frame[key]
        frame = frame.loc[col.isna() if value is None else col.eq(value)]
    return frame


def _column(series):
    valid = series.dropna()
    distinct = int(valid.nunique())
    info = dict(dtype=str(series.dtype), cardinality=distinct, missing=len(series)-len(valid),
                missing_ratio=(len(series)-len(valid))/len(series) if len(series) else None)
    if valid.empty:
        kind = "empty"
    elif pd.api.types.is_bool_dtype(series):
        kind = "categorical"
    elif pd.api.types.is_datetime64_any_dtype(series):
        kind = "datetime"
    elif pd.api.types.is_numeric_dtype(series):
        kind = "numeric"
        values = valid.to_numpy(dtype=float)
        finite = values[np.isfinite(values)]
        info.update(nonfinite=int(values.size - finite.size), outliers=0, consider_log=False)
        if finite.size:
            lo, q1, q3, hi = map(float, np.percentile(finite, [0, 25, 75, 100]))
            fence = 1.5 * (q3 - q1)
            magnitude = np.abs(finite[finite != 0])
            decades = (math.log10(magnitude.max()) - math.log10(magnitude.min())
                       if magnitude.size else 0.0)
            info.update(min=lo, max=hi, orders_of_magnitude=decades,
                        outliers=int(((finite < q1 - fence) | (finite > q3 + fence)).sum()),
                        consider_log=lo > 0 and decades >= 2 - 1e-12)
            if lo <= 0:
                info["log_warning"] = "Nonpositive values present. Avoid ordinary log axes."
            info["axis_scale"] = ("log10" if info["consider_log"] else
                                  "symlog" if lo <= 0 and decades >= 2 else "linear")
            info["nonpositive"] = int((finite <= 0).sum())
    elif isinstance(series.dtype, pd.CategoricalDtype) and series.dtype.ordered:
        kind = "ordinal"
    elif (valid.astype(str).str.match(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}").all()
          and pd.to_datetime(valid, errors="coerce", utc=True).notna().all()):
        kind = "datetime"
    else:
        kind = "categorical" if distinct <= max(20, len(valid) ** 0.5) else "text"
    info["type"] = kind
    if kind in ("categorical", "ordinal") and distinct <= 50:
        info["group_sizes"] = {str(k): int(n) for k, n in valid.value_counts().items() if n}
    return info


def recommend(columns, goal="auto"):
    by_kind = {}
    for key, info in columns.items():
        by_kind.setdefault(info["type"], []).append(key)
    numeric = by_kind.get("numeric", [])
    groups = by_kind.get("categorical", []) + by_kind.get("ordinal", [])
    ordered = by_kind.get("datetime", []) + by_kind.get("ordinal", [])
    choices = {
        "distribution": (["histogram", "ECDF", "box + raw points"] if numeric
                         else ["frequency dot plot"] if groups else []),
        "comparison": (["grouped dot + interval", "box + raw points"] if groups and numeric
                       else ["count bar"] if groups else ["aligned dot plot"] if numeric else []),
        "relationship": ["scatter", "hexbin (dense data)"] if len(numeric) >= 2 else [],
        "trend": (["sorted line + markers (keep missing gaps)"] if numeric and ordered
                  else ["scatter (join only if x is ordered)"] if len(numeric) >= 2 else []),
        "composition": ["100% stacked bar (verify common denominator)"] if groups else [],
    }
    if goal != "auto" and goal not in choices:
        raise ValueError(f"Choose auto or one of {list(choices)}")
    selected = {k: v for k, v in choices.items() if v and goal in ("auto", k)}
    warnings = ["Never truncate the zero baseline of a bar chart.",
                "Do not drop flagged IQR outliers without a scientific justification."]
    if by_kind.get("categorical") or by_kind.get("text"):
        warnings.append("For unordered categories do not use a line chart or pie chart.")
    if not selected:
        warnings.append("No compatible encoding. Check variable roles and the requested goal.")
    return selected, warnings


def profile_data(source, goal="auto", *, all_tables=False, **options):
    """Profile every table of an ambiguous DB, keeping read_table unambiguous."""
    if not isinstance(source, pd.DataFrame) and Path(source).suffix.lower() in SQLITE:
        path = Path(source).resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            names = _tables(db)
        if all_tables or (options.get("table") is None and len(names) != 1):
            return dict(source=str(path), table_count=len(names),
                        tables={name: profile_data(path, goal, table=name) for name in names})
    goal = {"compare": "comparison", "correlation": "relationship"}.get(goal, goal)
    frame = source if isinstance(source, pd.DataFrame) else read_table(source, **options)
    columns = {str(k): _column(v) for k, v in frame.items()}
    charts, warnings = recommend(columns, goal)
    missing = int(frame.isna().sum().sum())
    return dict(rows=len(frame), duplicate_rows=int(frame.duplicated().sum()),
                missing=missing, missing_ratio=missing/frame.size if frame.size else None,
                missing_rows=int(frame.isna().any(axis=1).sum()), columns=columns, goal=goal,
                axis_suggestions={k: v["axis_scale"] for k, v in columns.items() if "axis_scale" in v},
                recommendations=charts, warnings=warnings, outlier_rule="1.5 IQR, finite values")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--goal", default="auto")
    tables = parser.add_mutually_exclusive_group()
    tables.add_argument("--table")
    tables.add_argument("--all-tables", action="store_true")
    parser.add_argument("--sheet", default=0)
    parser.add_argument("--encoding", default="utf-8-sig")
    try:
        print(json.dumps(profile_data(**vars(parser.parse_args())), separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False))
    except Exception as exc:
        print(json.dumps(dict(ok=False, errors=[str(exc)])))
        raise SystemExit(1)
