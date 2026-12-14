"""Lossless tabular alignment, auditable cleaning, inference and distribution plots."""
import csv
from collections import Counter
import math
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
from scipy import stats


def _snapshot(path):
    path = Path(path).resolve()
    if any(Path(str(path) + s).exists() for s in ("-wal", "-journal")):
        raise sqlite3.OperationalError("provide a closed, checkpointed SQLite snapshot")
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.25)


def audit_sqlite_joins(db_path, join_specs=None):
    """Audit inner joins. Specs use left_table, left_key, right_table, right_key.
    Keys may be lists. Count distinct non-null orphan keys and affected rows.
    Retention counts matched left rows once. Expansion divides pairs by all left rows.
    """
    def quote(name):
        return '"' + name.replace('"', '""') + '"'

    with closing(_snapshot(db_path)) as db:
        db.execute("BEGIN")
        tables = {name.casefold(): name for name, in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")}
        columns = {t: list(db.execute(f"PRAGMA table_info({quote(t)})")) for t in tables.values()}
        if join_specs is None:
            join_specs = []
            for t in columns:
                groups = {}
                for row in db.execute(f"PRAGMA foreign_key_list({quote(t)})"):
                    groups.setdefault(row[0], []).append(row)
                for rows in groups.values():
                    rows.sort(key=lambda r: r[1])
                    parent = tables[rows[0][2].casefold()]
                    pk = [r[1] for r in sorted(columns[parent], key=lambda r: r[5]) if r[5]]
                    join_specs.append((t, [r[3] for r in rows], parent,
                                       [r[4] for r in rows] if rows[0][4] else pk))
        if isinstance(join_specs, dict):
            join_specs = [join_specs]
        results = []
        for spec in join_specs:
            if isinstance(spec, dict):
                spec = (spec.get("left_table", spec.get("left")), spec["left_key"],
                        spec.get("right_table", spec.get("right")), spec["right_key"])
            left, lk, right, rk = spec
            left, right = tables[left.casefold()], tables[right.casefold()]
            lk = [lk] if isinstance(lk, str) else list(lk)
            rk = [rk] if isinstance(rk, str) else list(rk)
            if not lk or len(lk) != len(rk):
                raise ValueError("invalid join key width")
            for table, keys in ((left, lk), (right, rk)):
                if not set(keys) <= {c[1] for c in columns[table]}:
                    raise ValueError("missing join column")
            # Aggregate duplicates before joining so large fanouts never materialize.
            keys = ", ".join(f"k{i}" for i in range(len(lk)))
            def counts(table, fields):
                cols = ", ".join(map(quote, fields))
                return f"SELECT {cols}, count(*) FROM {quote(table)} GROUP BY {cols}"
            valid = " AND ".join(f"a.k{i} IS NOT NULL" for i in range(len(lk)))
            condition = " AND ".join(f"b.k{i}=a.k{i}" for i in range(len(lk)))
            query = f"""WITH audit_left_counts({keys}, n) AS ({counts(left, lk)}),
                             audit_right_counts({keys}, m) AS ({counts(right, rk)}),
                        matches AS (SELECT a.n, ({valid}) AS valid_key,
                            sum(b.m) AS hits FROM audit_left_counts a LEFT JOIN audit_right_counts b ON {condition}
                            GROUP BY {', '.join(f'a.k{i}' for i in range(len(lk)))})
                        SELECT sum(n), (SELECT sum(m) FROM audit_right_counts), sum(n*hits),
                            sum(iif(hits IS NULL,0,n)),
                            sum(valid_key AND hits IS NULL),
                            sum(iif(valid_key AND hits IS NULL,n,0)),
                            max(n>1 AND hits>1) FROM matches"""
            l, r, pairs, kept, orphans, lost, many = (v or 0 for v in db.execute(query).fetchone())
            results.append(dict(left_table=left, right_table=right, left_key=lk, right_key=rk,
                                left_rows=l, right_rows=r, joined_rows=pairs,
                                retention_rate=kept/l if l else None,
                                expansion_factor=pairs/l if l else None,
                                fanout_ratio=pairs/kept if kept else None,
                                orphan_keys=orphans, orphan_rows=lost, many_to_many=bool(many)))
        return results


def _read(path, table=None, sheet=None, encoding=None):
    ext = path.suffix.lower()
    if ext in (".csv", ".tsv"):
        for codec in ([encoding] if encoding else ["utf-8-sig", "gbk", "latin-1"]):
            try:
                with path.open(encoding=codec, newline="") as stream:
                    rows = csv.reader(stream, delimiter="\t" if ext == ".tsv" else ",", strict=True)
                    return next(rows, []), list(rows), codec
            except UnicodeDecodeError:
                if encoding:
                    raise
    if ext == ".xlsx":
        import openpyxl
        with closing(openpyxl.load_workbook(path, read_only=True, data_only=False)) as book:
            ws = book[sheet] if sheet else book.active
            rows = []
            for cells in ws.iter_rows():
                if any(c.data_type == "f" for c in cells):
                    raise ValueError("export spreadsheet formulas as values before import")
                rows.append([c.value for c in cells])
            return (rows[0] if rows else []), rows[1:], ws.title
    if ext in (".sqlite", ".sqlite3", ".db"):
        with closing(_snapshot(path)) as db:
            names = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")]
            if table is None and len(names) == 1:
                table = names[0]
            if table not in names:
                raise ValueError("specify an existing SQLite table")
            cur = db.execute('SELECT * FROM "' + table.replace('"', '""') + '"')
            return [d[0] for d in cur.description], list(cur), table
    raise ValueError(f"unsupported input {ext}")


def _text(x):
    if isinstance(x, bytes):
        raise ValueError("binary column requires an explicit conversion")
    return "" if x is None else str(x)


def ingest(paths, aliases=None, table=None, sheet=None, encoding=None):
    """Align the union by stripped, case-insensitive headers. Keep source row offsets."""
    fields, rows, sources = [], [], []
    mapping = {k.strip().casefold(): v.strip() for k, v in (aliases or {}).items()}
    canonical = {}
    for path in paths:
        header, data, selection = _read(Path(path), table, sheet, encoding)
        if not header or not data:
            raise ValueError("empty table")
        codec = selection if Path(path).suffix.lower() in (".csv", ".tsv") else None
        if codec:
            selection = None
        raw = [_text(c) for c in header]
        names = []
        for label in raw:
            name = mapping.get(label.strip().casefold(), label.strip())
            names.append(canonical.setdefault(name.casefold(), name))
        if not names or "" in names or len(set(names)) != len(names):
            raise ValueError("empty or duplicate aligned field")
        fields.extend(k for k in names if k not in fields)
        sources.append(dict(path=str(path), selection=selection, encoding=codec, headers=raw,
                            fields=names, offset=len(rows), count=len(data)))
        for row in data:
            if len(row) > len(names):
                raise ValueError(f"extra fields in record {len(rows) + 1}")
            rows.append(dict(zip(names, map(_text, row))))
    return fields, [{k: r.get(k, "") for k in fields} for r in rows], sources


def write_csv(path, fields, rows):
    with Path(path).open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path):
    with Path(path).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream, strict=True))


def _number(text):
    try:
        x = float(text)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def clean(rows, value=None, group=None, missing=("", "NA", "N/A", "null", "nan")):
    """No deletions or imputation. Invalid observations stay in the table."""
    if not rows:
        raise ValueError("empty table")
    if group and group not in rows[0]:
        raise ValueError("empty dataset or unknown group")
    markers = {x.strip().casefold() for x in missing} | {""}
    changes, cleaned = [], []
    for i, row in enumerate(rows):
        out = {}
        for key, old in row.items():
            text = old.strip()
            null = text.casefold() in markers
            out[key] = "" if null else text
            if old != out[key]:
                changes.append(dict(row=i, field=key, before=old, after=out[key],
                                    reason="missing" if null else "trim"))
        cleaned.append(out)
    if value is None:
        candidates = [k for k in rows[0] if k != group and
                      any(_number(r[k]) is not None for r in cleaned)]
        preferred = [k for k in candidates if k.casefold() in ("value", "score", "outcome")]
        if len(preferred or candidates) != 1:
            raise ValueError("specify one numeric value field")
        value = (preferred or candidates)[0]
    if value not in rows[0] or value == group:
        raise ValueError("invalid value field")
    excluded = []
    for i, row in enumerate(cleaned):
        reasons = []
        if _number(row[value]) is None:
            reasons.append("invalid_number" if row[value] else "missing_value")
        if group and not row[group]:
            reasons.append("missing_group")
        if reasons:
            excluded.append(dict(row=i, reasons=reasons))
    summary = dict(quarantined_rows=len(excluded), retained_rows=len(rows)-len(excluded),
                   retention_rate=(len(rows)-len(excluded))/len(rows),
                   reasons=dict(Counter(r for item in excluded for r in item["reasons"])))
    return cleaned, dict(quarantine_summary=summary, value=value, group=group, rows=len(rows), changes=changes,
                         missing_markers=sorted(markers), excluded=excluded, imputed=0)


def undo_clean(rows, audit):
    restored = [r.copy() for r in rows]
    for event in reversed(audit["changes"]):
        row, key = restored[event["row"]], event["field"]
        if row[key] != event["after"]:
            raise ValueError("cleaned value disagrees with audit")
        row[key] = event["before"]
    return restored


def samples(rows, audit):
    skip = {item["row"] for item in audit["excluded"]}
    groups = {}
    for i, row in enumerate(rows):
        if i not in skip:
            key = row[audit["group"]] if audit["group"] else "All"
            groups.setdefault(key, []).append(float(row[audit["value"]]))
    if not groups or (audit["group"] and len(groups) != 2):
        raise ValueError("need usable observations and exactly two levels for a contrast")
    return {k: np.asarray(v) for k, v in sorted(groups.items())}


def _rank_effect(a, b):
    # Positive when observations in the second group tend to exceed the first.
    ordered = np.sort(a)
    ranks = np.searchsorted(ordered, b) + np.searchsorted(ordered, b, side="right")
    return float(ranks.mean() / len(a) - 1)


def analyze(rows, audit, seed=1729, draws=2000):
    """Independent observations assumed. Stratified nonparametric percentile intervals."""
    groups = samples(rows, audit)
    arrays = list(groups.values())
    if draws < 100:
        raise ValueError("at least 100 bootstrap draws required")
    n = sum(map(len, arrays))
    normality = {}
    summaries = {}
    for label, x in groups.items():
        normality[label] = (float(stats.shapiro(x).pvalue)
                            if 3 <= len(x) <= 5000 and np.ptp(x) > 0 else None)
        summaries[label] = dict(n=len(x), mean=float(x.mean()), median=float(np.median(x)),
                                sd=float(x.std(ddof=1)) if len(x) > 1 else None)
    method, effect_name, p = "descriptive", "mean", None
    estimator = np.mean
    if len(arrays) == 2:
        a, b = arrays
        if all(v is not None and v >= .05 for v in normality.values()):
            method, effect_name = "Welch t", "mean difference (second minus first)"
            p = float(stats.ttest_ind(b, a, equal_var=False).pvalue)

            def estimator(first, second):
                return second.mean() - first.mean()
        else:
            method, effect_name = "Mann–Whitney U", "rank-biserial correlation (second vs first)"
            estimator = _rank_effect
            p = float(stats.mannwhitneyu(b, a, alternative="two-sided",
                                        method="asymptotic").pvalue)
    effect = float(estimator(*arrays))
    rng = np.random.default_rng(seed)
    low = high = None
    if min(map(len, arrays)) >= 2:
        boot = [estimator(*(rng.choice(x, size=len(x)) for x in arrays)) for _ in range(draws)]
        low, high = map(float, np.quantile(boot, [.025, .975]))
    return dict(n=n, n_total=len(rows), n_excluded=len(rows)-n, value=audit["value"],
                group_a=list(groups)[0], group_b=list(groups)[-1],
                group=audit["group"], groups=summaries, group_order=list(groups),
                mean=float(np.concatenate(arrays).mean()), method=method, p_value=p,
                assumptions=dict(independence="assumed", shapiro_p=normality, alpha=.05),
                effect_name=effect_name, effect=effect, ci_low=low, ci_high=high,
                ci_level=95, seed=seed, draws=draws if low is not None else 0)


def visualize(rows, audit, metrics, directory, bins="sturges", title=None):
    """Show the distribution of included observations with shared histogram bins."""
    import matplotlib as mpl
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    groups = samples(rows, audit)
    if sum(map(len, groups.values())) != metrics["n"]:
        raise ValueError("sample size mismatch")
    with mpl.rc_context({"font.size": 8, "svg.fonttype": "none", "pdf.fonttype": 42,
                         "svg.hashsalt": "distribution",
                         "axes.spines.right": False, "axes.spines.top": False,
                         "axes.linewidth": .8, "font.family": "sans-serif",
                         "font.sans-serif": ["Arial", "Helvetica", "DejaVu Sans"]}):
        fig = Figure(figsize=(89/25.4, 70/25.4), facecolor="white")
        FigureCanvasAgg(fig)
        ax = fig.subplots()
        bins = np.histogram_bin_edges(np.concatenate(list(groups.values())), bins=bins)
        for i, x in enumerate(groups.values()):
            label = ("All" if len(groups) == 1 else ("A", "B")[i]) + f" (n = {len(x)})"
            ax.hist(x, bins=bins, histtype="step", color=("#0072B2", "#D55E00")[i],
                    linestyle=("-", "--")[i], linewidth=1.5, label=label)
        ax.set(xlabel="Observed value", ylabel="Observations per bin")
        ax.yaxis.get_major_locator().set_params(integer=True)
        ax.set_ylim(bottom=0)
        if title:
            fig.suptitle(title)
        ax.legend(loc="lower center", bbox_to_anchor=(.5, 1), frameon=False, ncol=2)
        fig.tight_layout(pad=1)
        fig.savefig(Path(directory) / "figure.png", dpi=600)
        fig.savefig(Path(directory) / "figure.svg", metadata={"Date": None})
