"""Read-only tabular inventory. Import load_data(path, table=None) or run inspect PATH."""
import argparse
import itertools
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd


DATABASES = {".db", ".db3", ".sqlite", ".sqlite3"}
SUPPORTED = DATABASES | {".csv", ".tsv", ".xlsx", ".json"}


def _database(path):
    if Path(str(path) + "-wal").exists() and Path(str(path) + "-wal").stat().st_size:
        raise ValueError("Active WAL: supply a consistent SQLite snapshot")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _decode(path):
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue


def distinct_paths(*paths):
    seen = []
    for path in paths:
        if path is None:
            continue
        p = Path(path).resolve()
        if any(p == q or (p.exists() and q.exists() and p.samefile(q)) for q in seen):
            raise ValueError(f"Output would overwrite another file: {path}")
        seen.append(p)


def _tables(path, selected=None):
    ext = path.suffix.lower()
    if ext in DATABASES:
        with closing(_database(path)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            names = db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                               "AND name NOT GLOB 'sqlite_*' ORDER BY name").fetchall()
            for (name,) in names:
                if selected is None or name == selected:
                    quoted = _quote(name)
                    schema = [dict(zip(("cid", "name", "type", "notnull", "default", "pk"), row))
                              for row in db.execute(f"PRAGMA table_info({quoted})")]
                    yield name, pd.read_sql_query(f"SELECT * FROM {quoted}", db), schema
    elif ext == ".xlsx":
        with pd.ExcelFile(path, engine="openpyxl") as book:
            for name in book.sheet_names:
                if selected is None or selected == name:
                    yield name, book.parse(name), None
    elif ext == ".json":
        data = json.loads(_decode(path)[0])
        if isinstance(data, dict):
            records = {k: v for k, v in data.items() if isinstance(v, list)
                       and (not v or isinstance(v[0], dict))}
            if records:
                for name, rows in records.items():
                    if selected is None or selected == name:
                        yield name, pd.json_normalize(rows), None
                return
            if data and all(pd.api.types.is_scalar(v) for v in data.values()):
                data = [data]
        yield path.stem, pd.DataFrame(data), None
    elif ext in {".csv", ".tsv"}:
        from io import StringIO
        content, encoding = _decode(path)
        try:
            df = pd.read_csv(StringIO(content), sep="\t" if ext == ".tsv" else ",",
                             skip_blank_lines=False, on_bad_lines="error")
        except pd.errors.EmptyDataError:
            df = pd.DataFrame()
        df.attrs["encoding"] = encoding
        yield path.stem, df, None
    else:
        raise ValueError(f"Unsupported source: {ext}")


def load_data(path, table=None):
    """Explicit selection is required for a multi-table source."""
    tables = _tables(Path(path), table)
    with closing(tables):
        first = next(tables, None)
        if first is None or (table is not None and first[0] != table):
            raise ValueError(f"No such table: {table}")
        if table is None and next(tables, None) is not None:
            raise ValueError("Multiple tables: specify table")
        df = first[1]
        df.columns = df.columns.map(str)
        return df


def iqr_mask(series):
    q1, q3 = series.quantile([.25, .75])
    span = 1.5 * (q3 - q1)
    return ((series < q1 - span) | (series > q3 + span)).fillna(False)


def profile(df):
    df = df.copy()
    columns = {}
    outliers, repeated = {}, []
    hashes = {}
    for key in df:
        col = df[key]
        if col.dtype == object:
            col = df[key] = col.map(lambda v: json.dumps(v, ensure_ascii=False, sort_keys=True)
                                    if isinstance(v, (list, dict)) else v)
        match = re.search(r"[（(\[]([^）)\]]+)[）)\]]|(?:^|[_ /])(kg|mg|g|cm|mm|mL|L|ms|s|Hz|°C|%)$",
                          str(key), re.I)
        info = {"dtype": str(col.dtype), "n_missing": int(col.isna().sum()),
                "n_unique": int(col.nunique()), "unit_hint": None,
                "zero_variance": col.nunique() == 1, "iqr_outliers": None}
        if match:
            info["unit_hint"] = match[1] or match[2]
        if pd.api.types.is_numeric_dtype(col) and not pd.api.types.is_bool_dtype(col):
            clean = col.replace([np.inf, -np.inf], np.nan)
            info.update(n_nonfinite=int(clean.isna().sum() - col.isna().sum()),
                        iqr_outliers=int(iqr_mask(clean).sum()), zero_variance=clean.nunique() == 1)
            outliers[str(key)] = np.flatnonzero(iqr_mask(clean)).tolist()
        digest = pd.util.hash_pandas_object(col, index=False).sum()
        for other in hashes.setdefault(digest, []):
            if col.equals(df[other]):
                repeated.append([str(other), str(key)])
                break
        else:
            hashes[digest].append(key)
        info["missing_rows"] = np.flatnonzero(col.isna()).tolist()
        columns[str(key)] = info
    return {"rows": len(df), "duplicates": int(df.duplicated().sum()), "columns": columns,
            "row_index_base": 0, "duplicate_rows": np.flatnonzero(df.duplicated()).tolist(),
            "duplicate_columns": repeated, "iqr_rows": outliers, "encoding": df.attrs.get("encoding")}


def inspect_source(path):
    path = Path(path)
    out = {"source": str(path), "tables": [], "warnings": []}
    try:
        for name, df, schema in _tables(path):
            summary = profile(df)
            out["tables"].append({"name": name, "schema": schema or
                                  [{"name": k, "type": v["dtype"]} for k, v in summary["columns"].items()],
                                  **summary})
            if summary["encoding"] not in (None, "utf-8-sig"):
                out["warnings"].append(f"Check fallback encoding {summary['encoding']} for {name}")
            if df.empty:
                out["warnings"].append(f"Empty table: {name}")
        if not out["tables"]:
            out["warnings"].append("No tables")
    except Exception as exc:
        out["warnings"].append(str(exc))
        out["status"] = "not_applicable"
    out.setdefault("status", "ok" if any(t["rows"] for t in out["tables"]) else "not_applicable")
    return out


def inspect_sources(path="/input"):
    path = Path(path)
    if path.is_dir():
        return [inspect_source(p) for p in sorted(path.iterdir()) if p.is_file()
                and p.suffix.lower() in SUPPORTED and p.name != "case.json"]
    return [inspect_source(path)]


def suggest_suite(inventory):
    """Propose exploratory jobs, never assume row pairing or infer causality."""
    jobs, candidates = [], []
    for source in inventory:
        for t in source["tables"]:
            context = dict(source=source["source"], table=t["name"])
            cols = t["columns"]
            nums = list(t["iqr_rows"])
            varying = [c for c in nums if cols[c]["n_unique"] > 1]
            groups = [c for c, v in cols.items() if 2 <= v["n_unique"] <= min(20, t["rows"]//2)
                      and (c not in nums or v["n_unique"] <= max(3, t["rows"]//10))]
            groups.sort(key=lambda c: (c in nums, cols[c]["n_unique"]))
            pairs = list(itertools.islice(itertools.combinations(varying, 2), 100))
            cells = list(itertools.islice(itertools.combinations(groups, 2), 100))
            candidates.append(dict(**context, group_candidates=groups, numeric_outcomes=nums,
                                   correlation_pairs=pairs, contingency_pairs=cells,
                                   iqr_rows={c: v for c, v in t["iqr_rows"].items() if v},
                                   duplicate_columns=t["duplicate_columns"], duplicate_rows=t["duplicate_rows"]))
            if nums:
                jobs.append(dict(**context, kind="describe", columns=nums))
            if groups:
                jobs.extend(dict(**context, kind="compare", group=groups[0], value=c)
                            for c in varying if c != groups[0])
            if pairs:
                jobs.append(dict(**context, kind="correlation", columns=varying[:8]))
            if cells:
                jobs.append(dict(**context, kind="categorical", columns=cells[0]))
    return dict(seed=42, analyses=jobs, candidates=candidates,
                warnings=["Exploratory candidates only. Check units, identifiers, grouping and independence."])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["inspect"])
    parser.add_argument("path", nargs="?", default="/input")
    parser.add_argument("--suggest-suite")
    args = parser.parse_args(argv)
    try:
        inventory = inspect_sources(args.path)
        result = inventory
        if args.suggest_suite:
            for src in inventory:
                distinct_paths(src["source"], args.suggest_suite)
            plan = suggest_suite(inventory)
            dest = Path(args.suggest_suite)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(plan, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
            result = dict(ok=bool(plan["candidates"]), sources=len(inventory), tables=len(plan["candidates"]),
                          analyses=len(plan["analyses"]), suggested_suite=str(dest),
                          warnings=[w for s in inventory for w in s["warnings"]])
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
        return 0
    except Exception as exc:
        print(json.dumps(dict(ok=False, status="not_applicable", warnings=[str(exc)])))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
