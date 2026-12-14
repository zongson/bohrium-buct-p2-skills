"""Independent disk audit: verify SOURCE STATS REPORT RESULT [--case /input/case.json].

Supports exact JSON pointers and labelled values in prose or Markdown tables.
"""
import argparse
import html
import itertools
import json
import math
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats


def _check(condition, label):
    if not condition:
        raise ValueError(label)


def _same(got, expected, label):
    if isinstance(expected, dict):
        _check(isinstance(got, dict), label)
        for key, value in expected.items():
            _check(key in got, f"{label}/{key} missing")
            _same(got[key], value, f"{label}/{key}")
    elif isinstance(expected, (list, tuple, np.ndarray)):
        _check(isinstance(got, list) and len(got) == len(expected), label)
        for i, value in enumerate(expected):
            _same(got[i], value, f"{label}/{i}")
    elif isinstance(expected, (bool, np.bool_)):
        _check(got is bool(expected), label)
    elif isinstance(expected, (float, np.floating)):
        if np.isfinite(expected):
            _check(type(got) in (float, int) and math.isclose(got, expected, rel_tol=2e-8, abs_tol=1e-12), label)
        else:
            _check(got is None, label)
    else:
        _check(got == expected and not (isinstance(got, bool) and isinstance(expected, int)), label)


def _load(path):
    def unique(pairs):
        _check(len(pairs) == len(dict(pairs)), f"duplicate key in {path}")
        return dict(pairs)
    def invalid(value):
        raise ValueError("Nonfinite JSON constant: "+value)
    obj = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=unique, parse_constant=invalid)
    json.dumps(obj, allow_nan=False)  # Also reject overflow such as 1e999.
    return obj


def _read(source, table):
    path = Path(source)
    if path.suffix.lower() in {".csv", ".tsv"}:
        _check(table in (None, path.stem), "table name mismatch")
        for encoding in ("utf-8-sig", "gbk", "latin-1"):
            try:
                frame = pd.read_csv(path, encoding=encoding, skip_blank_lines=False,
                                    sep="," if path.suffix.lower() == ".csv" else "\t")
            except UnicodeDecodeError:
                continue
            except pd.errors.EmptyDataError:
                frame = pd.DataFrame()
            frame.attrs["encoding"] = encoding
            return frame
    if path.suffix.lower() in {".sqlite", ".sqlite3", ".db", ".db3"}:
        wal = Path(str(path)+"-wal")
        _check(not wal.exists() or not wal.stat().st_size, "SQLite snapshot required")
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            names = [row[0] for row in db.execute("SELECT name FROM sqlite_master "
                                                  "WHERE type='table' AND name NOT GLOB 'sqlite_*'")]
            if table is None and len(names) == 1:
                table = names[0]
            _check(table in names, "Missing or ambiguous source table")
            cursor = db.execute('SELECT * FROM "' + table.replace('"', '""') + '"')
            return pd.DataFrame.from_records(cursor.fetchall(), columns=[d[0] for d in cursor.description])
    if __package__:
        from .inspect_data_sources import load_data
    else:
        from inspect_data_sources import load_data
    return load_data(path, table)


def _moments(col):
    a = col.dropna().to_numpy(float)
    n = len(a)
    out = dict(n=n, n_total=len(col), n_valid=n, n_missing=len(col)-n, **dict.fromkeys(
        "mean sd median iqr q25 q75 min max skew kurtosis".split()))
    if n:
        l, m, h = np.percentile(a, [25, 50, 75])
        out.update(mean=a.mean(), sd=a.std(ddof=1) if n > 1 else None, median=m, iqr=h-l,
                   q25=l, q75=h, min=a.min(), max=a.max())
        if np.ptp(a) and n >= 3:
            out.update(skew=stats.skew(a, bias=False))
            if n >= 4:
                out.update(kurtosis=stats.kurtosis(a, bias=False))
    return out


def _test(t):
    return dict(statistic=t[0], p_value=t[1])


def _screen(xs, cfg, grouped=False):
    tests = [_test(stats.shapiro(x)) for x in xs]
    rank = any(len(x) <= 5000 and r["p_value"] < cfg["alpha"] for x, r in zip(xs, tests))
    diag = {"shapiro": tests}
    if grouped:
        lv = stats.levene(*xs, center="median")
        diag["levene_median"] = _test(lv) if np.isfinite(lv.pvalue) else {"status": "not_applicable"}
    return diag, rank


def _adjust(rows, cfg):
    order = sorted((row for row in rows if "p_value" in row), key=lambda r: r["p_value"])
    n = len(order)
    p = np.array([row["p_value"] for row in order])
    if cfg["adjust"] == "holm":
        adj = np.maximum.accumulate(p*np.arange(n, 0, -1))
    else:
        adj = np.minimum.accumulate((p*n/np.arange(1, n+1))[::-1])[::-1]
    for row, value in zip(order, adj):
        row.update(p_adjusted=min(1., value), reject_adjusted=value <= cfg["alpha"])


def _shift_ranks(a, b, index):
    """Reconstruct central and CI ranks, bounding storage for large samples."""
    size = len(a)*len(b)
    if size <= 2_000_000:
        ordered = np.sort((a[:, None]-b).ravel())
        at = ordered.__getitem__
    else:
        # Count entries in each sorted row via vectorized binary searches.
        # Compare actual differences to avoid cancellation in shifted cutoffs.
        if len(a) > len(b):
            a, b = -b, -a
        b = np.sort(b)[::-1]

        def at(rank):
            lo = np.zeros(len(a), dtype=np.int64)
            hi = np.full_like(lo, len(b))
            while True:
                active = hi > lo
                middle = ((lo+hi)//2)[active]
                candidates = a[active]-b[middle]
                mid = len(candidates)//2
                pivot = np.partition(candidates, mid)[mid]
                # Locate first >= pivot and first > pivot in every active row.
                left, right = np.tile(lo, (2, 1)), np.tile(hi, (2, 1))
                while (left < right).any():
                    pos = (left+right)//2
                    values = a-b[np.minimum(pos, len(b)-1)]
                    advance = values < pivot
                    advance[1] |= values[1] == pivot
                    left = np.where(advance & (left < right), pos+1, left)
                    right = np.where(advance, right, pos)
                if rank < left[0].sum():
                    hi = left[0]
                elif rank >= left[1].sum():
                    lo = left[1]
                else:
                    return pivot
    center = (at((size-1)//2)+at(size//2))/2
    interval = [at(index-1), at(size-index)] if index else None
    return dict(hodges_lehmann=center, shift_ci=interval, ci_unbounded=not index)


def _two(a, b, method, alpha, main=True):
    n, m = len(a), len(b)
    if method == "mann_whitney":
        u = stats.mannwhitneyu(a, b, alternative="two-sided")
        sorted_b = np.sort(b)
        wins = np.searchsorted(sorted_b, a, "left").sum()
        losses = n*m-np.searchsorted(sorted_b, a, "right").sum()
        delta = (wins-losses)/(n*m)
        out = dict(**_test(u), cliffs_delta=delta, rank_biserial=delta)
        if main:
            if n+m <= 64:
                # Dynamic programming over subsets of the pooled ranks.
                k = min(n, m)
                counts = np.zeros((k+1, k*(n+m)+1), dtype=np.int64)
                counts[0, 0] = 1
                for rank in range(1, n+m+1):
                    counts[1:, rank:] += counts[:-1, :-rank].copy()
                dist = counts[k, k*(k+1)//2:][:n*m+1]
                index = np.searchsorted(dist.cumsum(), alpha*dist.sum()/2, side="right")
            else:
                index = max(0, round(n*m/2-stats.norm.isf(alpha/2)*math.sqrt(n*m*(n+m+1)/12)))
            out.update(_shift_ranks(a, b, index))
        return out
    if method == "wilcoxon":
        d = (a-b)[a != b]
        ranks = stats.rankdata(abs(d))
        pos = ranks[d > 0].sum()
        return dict(statistic=min(pos, ranks.sum()-pos), p_value=stats.wilcoxon(d).pvalue,
                    n_zero=n-len(d), rank_biserial=2*pos/ranks.sum()-1)
    if method == "paired_t":
        diff = np.mean(a-b)
        se = stats.sem(a-b)
        df = n-1
        effects = {"cohen_dz": diff/se/math.sqrt(n)}
    else:
        v, w = stats.sem(a)**2, stats.sem(b)**2
        diff = a.mean()-b.mean()
        se = math.sqrt(v+w)
        df = (v+w)**2/(v*v/(n-1)+w*w/(m-1))
        pooled = math.sqrt((np.sum((a-a.mean())**2)+np.sum((b-b.mean())**2))/(n+m-2))
        effects = {"hedges_g": diff/pooled*(1-3/(4*(n+m)-9))}
    t = diff/se
    width = stats.t.isf(alpha/2, df)*se
    return dict(statistic=t, p_value=2*stats.t.sf(abs(t), df), df=df, mean_difference=diff,
                mean_difference_ci=[diff-width, diff+width], **effects)


def _multi(arrays, labels, method, cfg):
    k = len(arrays)
    sizes = np.array(list(map(len, arrays)))
    n = sizes.sum()
    if method == "kruskal":
        h = stats.kruskal(*arrays)
        out = dict(**_test(h), df=k-1, epsilon_squared=h.statistic/(n-1))
        pair = "mann_whitney"
    else:
        means = np.array([a.mean() for a in arrays])
        variances = np.array([a.var(ddof=1) for a in arrays])
        ssb = sizes @ (means-np.average(means, weights=sizes))**2
        sse = (sizes-1) @ variances
        mse = sse/(n-k)
        out = dict(eta_squared=ssb/(ssb+sse), omega_squared=(ssb-(k-1)*mse)/(ssb+sse+mse))
        if method == "anova":
            out.update(**_test(stats.f_oneway(*arrays)), df=[k-1, n-k])
        else:
            w = sizes/variances
            term = np.sum((1-w/w.sum())**2/(sizes-1))/(k*k-1)
            f = (w @ (means-np.average(means, weights=w))**2)/(k-1)/(1+2*(k-2)*term)
            df2 = 1/(3*term)
            out.update(statistic=f, df=[k-1, df2], p_value=stats.f.sf(f, k-1, df2))
        pair = "welch_t"
    rows = [dict(groups=[labels[i], labels[j]], method=pair,
                 **_two(arrays[i], arrays[j], pair, cfg["alpha"], True))
            for i, j in itertools.combinations(range(k), 2)]
    _adjust(rows, cfg)
    return dict(**out, posthoc=rows)


def _correlation(data, cfg):
    rows = []
    for cols in itertools.combinations(data.columns, 2):
        a, b = data[list(cols)].dropna().to_numpy().T
        n = len(a)
        row = dict(columns=cols, n_used=n, n_excluded=len(data)-n)
        rows.append(row)
        if n < 3 or not np.ptp(a) or not np.ptp(b):
            row.update(status="not_applicable")
            continue
        diag, rank = _screen([a, b], cfg)
        rec = "spearman" if rank else "pearson"
        method = rec if cfg["method"] == "auto" else cfg["method"]
        row.update(method=method, status="ok", recommended=rec, assumptions=diag)
        if method == "pearson":
            r = stats.pearsonr(a, b)
            row.update(**_test(r), r=r.statistic, ci=list(r.confidence_interval(1-cfg["alpha"])))
        else:
            r = stats.spearmanr(a, b)
            row.update(**_test(r), rho=r.statistic)
            rng = np.random.default_rng(cfg["seed"])
            values = []
            for start in range(0, cfg["bootstrap"], 64):
                ii = rng.integers(n, size=(min(cfg["bootstrap"]-start, 64), n))
                x, y = [stats.rankdata(arr[ii], axis=1) for arr in (a, b)]
                for u, v in zip(x, y):
                    if np.ptp(u) and np.ptp(v):
                        values.append(np.corrcoef(u, v)[0, 1])
            tail = cfg["alpha"]/2
            if not values:
                row.clear()
                row.update(columns=cols, n_used=n, n_excluded=len(data)-n, status="not_applicable")
                continue
            row.update(bootstrap_valid=len(values), bootstrap_degenerate=cfg["bootstrap"]-len(values),
                       ci=np.quantile(values, [tail, 1-tail]) if values else None)
    _adjust(rows, cfg)
    return dict(pairs=rows, status="ok" if any(r["status"] == "ok" for r in rows) else "not_applicable")


def _ols(data, cfg):
    y = data.iloc[:, 0].to_numpy()
    x = np.column_stack((np.ones(len(y)), data.iloc[:, 1:]))
    beta, _, rank, _ = np.linalg.lstsq(x, y, rcond=None)
    df = len(y)-rank
    err = y-x @ beta
    if df <= 0 or rank < x.shape[1] or not np.ptp(y) or (
            np.linalg.norm(err) <= np.finfo(float).eps*len(y)*np.linalg.norm(y)):
        return {"status": "not_applicable"}
    rss = err @ err
    tss = np.sum((y-y.mean())**2)
    inverse = np.linalg.pinv(x)
    se = np.sqrt(np.sum(inverse**2, axis=1)*rss/df)
    width = stats.t.isf(cfg["alpha"]/2, df)*se
    f = (tss-rss)/(rank-1)/(rss/df)
    coefs = [dict(term=key, estimate=b, beta=b, se=s, t=b/s, p_value=2*stats.t.sf(abs(b/s), df), ci=[b-w, b+w])
             for key, b, s, w in zip([None, *data.columns[1:]], beta, se, width)]
    vif = {}
    for j, c in enumerate(data.columns[1:], 1):
        a = np.delete(x, j, axis=1)
        v = x[:, j]
        residual = v-a @ np.linalg.lstsq(a, v, rcond=None)[0]
        factor = np.sum((v-v.mean())**2)/(residual @ residual)
        vif[c] = factor
        coefs[j].update(vif=factor, vif_flag="VIF > 10" if factor > 10 else "VIF > 5" if factor > 5 else "ok")
    sq = err**2
    bp = {"status": "not_applicable"}
    if np.linalg.norm(sq-sq.mean()) > np.finfo(float).eps*len(y)*rss:
        prediction = x @ np.linalg.lstsq(x, sq, rcond=None)[0]
        lm = len(y)*np.sum((prediction-sq.mean())**2)/np.sum((sq-sq.mean())**2)
        bp = dict(statistic=lm, df=rank-1, p_value=stats.chi2.sf(lm, rank-1))
    h = np.einsum("ij,ji->i", x, inverse)
    cook = [None if 1-v <= 1e-12 else e*v*df/(rank*rss*(1-v)**2) for e, v in zip(sq, h)]
    ht, ct = 2*rank/len(y), 4/len(y)
    flagged = [idx for idx, v, d in zip(data.index, h, cook) if v > ht or d is None or d > ct]
    normal = _test(stats.shapiro(err))
    return dict(method="ols", coefficients=coefs, r_squared=1-rss/tss, vif=vif,
                adj_r_squared=1-rss/tss*(len(y)-1)/df, df=[rank-1, df], statistic=f,
                p_value=stats.f.sf(f, rank-1, df), residual_shapiro=normal, breusch_pagan=bp,
                assumptions=dict(residual_shapiro=normal, breusch_pagan=bp),
                influence=dict(row_indices=data.index.tolist(), leverage=h, cooks_d=cook,
                               leverage_threshold=ht, cooks_d_threshold=ct, influential_rows=flagged))


def _category(data, method):
    table = pd.crosstab(data.iloc[:, 0], data.iloc[:, 1])
    counts = table.to_numpy()
    if min(counts.shape) < 2:
        return {"status": "not_applicable"}
    expected = np.outer(counts.sum(1), counts.sum(0))/counts.sum()
    chi = np.sum((counts-expected)**2/expected)
    rec = "fisher" if expected.min() < 5 and counts.shape == (2, 2) else "chi_square"
    if method == "auto":
        method = rec
    out = dict(method=method, recommended=rec, counts=counts, expected_min=expected.min(),
               rows=table.index.tolist(), levels=table.columns.tolist(),
               cramers_v=np.sqrt(chi/counts.sum()/(min(counts.shape)-1)))
    if method == "fisher":
        if counts.shape != (2, 2):
            return {"status": "not_applicable"}
        out.update(**_test(stats.fisher_exact(counts)))
    else:
        df = (counts.shape[0]-1)*(counts.shape[1]-1)
        out.update(statistic=chi, df=df, p_value=stats.chi2.sf(chi, df))
    return out


def _interval(groups, cfg, target):
    """Replay the seeded draws and reconstruct rank/ordinary between-group sums of squares."""
    rng = np.random.default_rng(cfg["seed"])
    samples = []
    if target == "cramers_v":
        counts = groups[0]
        n = counts.sum()
        for _ in range(cfg["bootstrap"]):
            table = rng.multinomial(n, counts.flatten()/n).reshape(counts.shape)
            if table.sum(0).min() and table.sum(1).min():
                expected = table.sum(1)[:, None]*table.sum(0)/n
                samples.append(np.sqrt(((table-expected)**2/expected).sum()/(n*(min(table.shape)-1))))
    else:
        lengths = list(map(len, groups))
        n = sum(lengths)
        batch = max(1, min(256, 250000//n))
        for i in range(0, cfg["bootstrap"], batch):
            count = min(batch, cfg["bootstrap"]-i)
            blocks = [g[rng.integers(len(g), size=(count, len(g)))] for g in groups]
            if target == "mean":
                values = np.average(blocks[0], axis=1)
            elif target == "mean_difference":
                values = np.average(blocks[0], axis=1)-np.average(blocks[1], axis=1)
            elif target == "median_difference":
                values = np.percentile(blocks[0], 50, axis=1)
            else:
                pooled = np.hstack(blocks)
                if target == "epsilon_squared":
                    pooled = stats.rankdata(pooled, axis=1)
                    blocks = np.hsplit(pooled, np.cumsum(lengths)[:-1])
                grand = pooled.mean(axis=1)
                ss = ((pooled-grand[:, None])**2).sum(axis=1)
                between = sum(l*(b.mean(1)-grand)**2 for l, b in zip(lengths, blocks))
                values = between[ss > 0]/ss[ss > 0]
            samples.extend(values)
    return np.percentile(samples, [50*cfg["alpha"], 100-50*cfg["alpha"]]) if samples else None


def _audit_frame(frame, result, cfg, path):
    kind, cols, group = cfg["kind"], cfg["columns"], cfg["group"]
    allowed = {"describe": (), "independent": ("welch_t", "mann_whitney"),
               "paired": ("paired_t", "wilcoxon"), "multigroup": ("anova", "welch_anova", "kruskal"),
               "correlation": ("pearson", "spearman"), "categorical": ("chi_square", "fisher"),
               "ols": ("ols",)}
    _check(kind in allowed and cfg["method"] in ("auto", *allowed[kind]), "unknown method or design")
    _check(isinstance(cols, list) and cols and len(set(cols)) == len(cols)
           and group not in cols, "invalid columns")
    if kind in ("independent", "multigroup"):
        _check(group and len(cols) == 1, "invalid group design")
    elif kind != "describe":
        _check(not group and (len(cols) == 2 if kind in ("paired", "categorical") else len(cols) >= 2),
               "invalid column count")
    data = frame[cols].copy()
    flags = np.zeros(len(data), dtype=bool)
    expected = dict(status="ok", n_total=len(frame), n_duplicates=int(frame.duplicated().sum()),
                    missing_by_column={c: int(frame[c].isna().sum()) for c in cols+([group] if group else [])})
    if kind != "categorical":
        for c in cols:
            data[c] = pd.to_numeric(data[c], errors="coerce").astype(float)
        data = data.where(np.isfinite(data))
        expected.update(invalid_by_column=(data.isna().sum()-frame[cols].isna().sum()).to_dict(),
                        descriptive={c: _moments(data[c]) for c in cols})
        blocks = frame.groupby(group, dropna=False, observed=True).indices.values() if group else [np.arange(len(data))]
        for pos in blocks:
            for c in cols:
                x = data[c].to_numpy()[pos]
                if np.isfinite(x).any():
                    lo, hi = np.nanpercentile(x, [25, 75])
                    flags[pos] |= (x < lo-1.5*(hi-lo)) | (x > hi+1.5*(hi-lo))
    minimum = {"describe": 1, "correlation": 2}.get(kind, len(cols))
    valid = data.count(axis=1) >= minimum
    if group:
        valid &= frame[group].notna()
        labels = frame[group].dropna().unique().tolist()
        frames = [data.loc[frame[group] == label] for label in labels]
        expected["groups"] = [dict(label=label, n_rows=len(part),
                                   descriptive={c: _moments(part[c]) for c in cols})
                              for label, part in zip(labels, frames)]
    clean = data[valid]
    expected.update(n_used=len(clean), n_excluded=len(frame)-len(clean), n_iqr_outliers=int(flags.sum()))
    expected.update(n_valid=len(clean), n_missing=len(data)-len(clean),
                    excluded_rows=np.where(~valid)[0].tolist(), iqr_rows=np.where(flags)[0].tolist(),
                    duplicate_rows=np.where(frame.duplicated())[0].tolist(), imputed_rows=[])
    if not valid.all() or any(expected.get("invalid_by_column", {}).values()):
        _check(result.get("warnings"), path+" undisclosed exclusions")
    method = cfg["method"]
    if len(clean) < (1 if kind == "describe" else 3):
        expected.update(status="not_applicable")
    elif kind == "describe":
        expected.update(method="describe", mean_bootstrap_ci={
            c: _interval([data[c].dropna().to_numpy()], cfg, "mean") for c in cols
            if data[c].count() >= 3 and data[c].nunique() > 1})
    elif kind == "correlation":
        expected.update(_correlation(data, cfg))
    elif kind == "ols":
        expected.update(_ols(clean, cfg))
    elif kind == "categorical":
        expected.update(_category(clean, method))
        if "counts" in expected:
            ci = _interval([expected["counts"]], cfg, "cramers_v")
            if ci is None:
                for key in ("counts", "expected_min", "rows", "levels", "method", "recommended",
                            "cramers_v", "statistic", "p_value", "df"):
                    expected.pop(key, None)
                expected["status"] = "not_applicable"
            else:
                expected.update(bootstrap_target="cramers_v", bootstrap_ci=ci,
                                assumptions=dict(expected_min=expected["expected_min"]))
    else:
        paired = kind == "paired"
        if paired:
            a, b = clean.to_numpy().T
            arrays = [a-b]
        else:
            arrays = [part.iloc[:, 0].dropna().to_numpy() for part in frames]
        if ((kind == "independent" and len(arrays) != 2) or (kind == "multigroup" and len(arrays) < 3)
                or any(len(x) < 3 or not np.ptp(x) for x in arrays)):
            expected.update(status="not_applicable")
        else:
            diag, rank = _screen(arrays, cfg, not paired)
            if paired:
                rec = "wilcoxon" if rank else "paired_t"
            elif kind == "independent":
                rec = "mann_whitney" if rank else "welch_t"
            else:
                homogeneous = diag["levene_median"].get("p_value", 0) >= cfg["alpha"]
                rec = "kruskal" if rank else ("anova" if homogeneous else "welch_anova")
            method = rec if method == "auto" else method
            expected.update(assumptions=diag, recommended=rec, method=method)
            if kind == "multigroup":
                expected.update(_multi(arrays, labels, method, cfg))
            elif paired and method == "wilcoxon" and np.count_nonzero(a-b) < 3:
                expected.update(status="not_applicable")
            else:
                x, y = (a, b) if paired else arrays
                expected.update(_two(x, y, method, cfg["alpha"]))
            if "p_value" in expected:
                target = {"kruskal": "epsilon_squared", "anova": "eta_squared",
                          "welch_anova": "eta_squared", "wilcoxon": "median_difference"}.get(method, "mean_difference")
                if method == "wilcoxon":
                    expected["median_difference"] = np.median(a-b)
                if method == "mann_whitney":
                    expected["mean_difference"] = x.mean()-y.mean()
                expected.update(bootstrap_target=target, bootstrap_ci=_interval(
                    arrays, cfg, "mean" if method == "paired_t" else target))
    _same(result, expected, path)
    # Reject fabricated quantitative claims even when the rest of the record agrees.
    for field in ("statistic", "p_value", "df", "coefficients", "posthoc", "pairs", "assumptions",
                  "hedges_g", "cliffs_delta", "cohen_dz", "mean_difference_ci", "r_squared",
                  "cramers_v", "omega_squared", "epsilon_squared", "eta_squared", "bootstrap_ci"):
        _check(field not in result or field in expected, f"{path} unexpected {field}")
    if expected["status"] == "not_applicable":
        _check(bool(result.get("warnings")) and "p_value" not in result, path+" invalid failure state")
    if path == "primary":
        _same(result, {"confidence_level": 1-cfg["alpha"]}, path)
        variants = {}
        if cfg["sensitivity"]:
            for name, mask in (("deduplicated", frame.duplicated()), ("without_iqr", flags)):
                if mask.any():
                    variants[name] = mask
        _check(set(result.get("sensitivity", {})) == set(variants), "sensitivity set")
        for name, mask in variants.items():
            item = result["sensitivity"][name]
            _same(item, {"n_removed": int(mask.sum())}, name)
            _audit_frame(frame.loc[~mask].reset_index(drop=True), item, cfg, name)


def _pointer_entries(obj, path=""):
    if isinstance(obj, dict):
        for k, item in obj.items():
            if not path and k in {"source", "table"}:
                continue
            key = k.replace("~", "~0").replace("/", "~1")
            yield from _pointer_entries(item, path+"/"+key)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            yield from _pointer_entries(item, path+"/"+str(i))
    elif type(obj) in (float, int):
        yield path, obj


NUMBER = r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"


LABELS = {
    "n": "n n_valid n_used n_total n_rows", "样本量": "n_total n_valid n_used n n_rows",
    "总样本量": "n_total", "有效样本": "n_valid n_used n", "缺失": "n_missing",
    "平均": "mean", "总计": "n_total", "缺失值": "n_missing", "有效样本量": "n_valid n_used n",
    "均值": "mean", "平均值": "mean", "平均数": "mean", "m": "mean",
    "标准差": "sd", "中位数": "median", "均值差": "mean_difference",
    "p": "p_value", "p值": "p_value", "p-value": "p_value", "p_adj": "p_adjusted",
    "adj. p": "p_adjusted", "p-adjusted": "p_adjusted", "p adj": "p_adjusted", "p_adj.": "p_adjusted",
    "adjusted p": "p_adjusted", "校正后p": "p_adjusted", "校正后 p": "p_adjusted",
    "调整后p": "p_adjusted", "校正p": "p_adjusted", "校正 p": "p_adjusted",
    "t": "statistic t", "f": "statistic", "h": "statistic", "u": "statistic",
    "adjusted r²": "adj_r_squared", "adj r²": "adj_r_squared", "调整后r²": "adj_r_squared",
    "χ²": "statistic", "r²": "r_squared", "r2": "r_squared", "β": "beta",
    "ρ": "rho", "η²": "eta_squared", "ω²": "omega_squared", "ε²": "epsilon_squared",
    "hedges' g": "hedges_g", "hedges g": "hedges_g", "g": "hedges_g",
    "ci": "ci shift_ci bootstrap_ci mean_difference_ci mean_bootstrap_ci",
    "置信区间": "ci shift_ci bootstrap_ci mean_difference_ci mean_bootstrap_ci"
}
for _name in ("n_total n_valid n_missing n_used n_excluded n_duplicates n_iqr_outliers n_rows "
              "mean sd median q25 q75 min max iqr skew kurtosis df statistic p_value p_adjusted "
              "cliffs_delta cohen_dz hedges_g rank_biserial mean_difference median_difference "
              "hodges_lehmann eta_squared omega_squared epsilon_squared cramers_v r rho beta "
              "se vif r_squared adj_r_squared alpha confidence_level").split():
    LABELS[_name] = _name
LABEL = "(?<![a-zA-Z_])("+"|".join(re.escape(k) for k in sorted(LABELS, key=len, reverse=True))+")(?![a-zA-Z_])"
CLAIM = re.compile(LABEL+r"\s*(?:\(\s*("+NUMBER+r")\s*\))?\s*(<=|>=|[=<>≤≥≈:：]|为|是|约为)?\s*("+NUMBER+r")", re.I)
INTERVAL = re.compile(r"(?:\bCI|置信区间)\s*(?:[=：:]|为)?\s*[\[(（]\s*("+NUMBER+r")\s*[,，、]\s*("+NUMBER+r")\s*[\])）]", re.I)


def _language(report):
    misleading = (r"(?:证明|证实|确认)(?:了)?(?:该|此)?(?:治疗|干预|药物|疗法|方法|其|存在|具有|有|两者之间|作用|显著){0,3}(?:有效|因果|疗效|显著疗效)"
                  r"|(?:proves?|establishes?|confirms?)\s+(?:that\s+)?(?:\w+\s+){0,3}(?:effective\w*|caus\w+|efficacy)"
                  r"|95\s*[%％]\s*的?(?:个体|受试者|样本|观测值|患者|individuals|observations).{0,24}"
                  r"(?:区间|范围|落在|within|interval|range)"
                  r"|(?:均值|平均值|mean).{0,18}(?:CI|区间|interval).{0,10}(?:覆盖|包含|涵盖|covers?|contains?)"
                  r"\s*95\s*[%％]\s*的?(?:个体|观测值|样本|individuals|observations)")
    for match in re.finditer(misleading, report, re.I):
        prefix = report[max(0, match.start()-24):match.start()]
        if not re.search(r"(?:不|不能|无法|并非|不能据此|不足以|不代表|不意味着|≠|never|not|cannot)\s*[“\"']?$", prefix, re.I):
            raise ValueError("misleading inference: "+match.group())


def _matches(value, raw, op=None):
    observed, true = Decimal(raw), Decimal(str(value))
    if op in ("<", ">", "≤", "≥", "<=", ">="):
        return {"<": true < observed, ">": true > observed, "≤": true <= observed, "≥": true >= observed,
                "<=": true <= observed, ">=": true >= observed}[op]
    if observed == true:
        return True
    if isinstance(value, int) or "." not in raw and "e" not in raw.lower():
        return False
    return abs(observed-true) <= Decimal(5).scaleb(observed.as_tuple().exponent-1)


def check_report(report, result):
    _check(report.strip(), "empty report")
    _language(report)
    claims = dict(_pointer_entries(result))
    seen, notes = set(), []
    rows = result.get("analyses", [result])
    scopes = {f"/analyses/{i}" if "analyses" in result else "": r for i, r in enumerate(rows)}
    headers, section = [], ""

    def consume(key, raw):
        key = html.unescape(key)
        _check(key in claims, f"unknown statistic {key}")
        _check(Decimal(raw) == Decimal(str(claims[key])), f"report drift {key}")
        seen.add(key)

    def inline(m):
        consume(m[2], m[1])
        return "BOUND"

    def labelled(label, raw, context, op=None, index=None):
        keys = LABELS[label.lower()].split()
        pool = []
        for root, item in scopes.items():
            score = 0
            identifier = str(item.get("id", ""))
            if identifier and identifier in context:
                score += 10
            for col in item.get("config", {}).get("columns", []):
                if re.search(r"(?<!\w)"+re.escape(col)+r"(?!\w)", context):
                    score += 1
            for path, number in claims.items():
                if not path.startswith(root+"/") or "/quality/" in path or "/config/" in path and "alpha" not in keys:
                    continue
                parts = path.split("/")
                if index is None:
                    if parts[-1] not in keys and not ("df" in keys and parts[-2] == "df"):
                        continue
                elif parts[-1] != str(index) or not set(keys).intersection(parts):
                    continue
                weight = score
                if "/sensitivity/" in path:
                    variant = path.split("/sensitivity/")[1].split("/")[0]
                    weight += 10 if variant in context else -20
                if "/assumptions/" in path or "/residual_shapiro/" in path or "/breusch_pagan/" in path:
                    weight += 5 if any(k in context.lower() and k in path for k in
                                       ("shapiro", "levene", "breusch_pagan", "residual_shapiro")) else -15
                if "/groups/" in path and "groups" in item:
                    pos = path.split("/groups/")[1].split("/")[0]
                    if pos.isdigit():
                        group = str(item["groups"][int(pos)]["label"])
                        weight += 6 if re.search(r"(?<![A-Za-z0-9])"+re.escape(group)+r"(?![A-Za-z0-9])", context) else -4
                if "/descriptive/" in path:
                    col = path.split("/descriptive/")[1].split("/")[0].replace("~1", "/").replace("~0", "~")
                    if re.search(r"(?<![A-Za-z0-9_])"+re.escape(col)+r"(?![A-Za-z0-9_])", context):
                        weight += 3
                if "/pairs/" in path and "pairs" in item:
                    pos = int(path.split("/pairs/")[1].split("/")[0])
                    for c in item["pairs"][pos]["columns"]:
                        if re.search(r"(?<![A-Za-z0-9_])"+re.escape(c)+r"(?![A-Za-z0-9_])", context):
                            weight += 3
                if "/posthoc/" in path or "/coefficients/" in path:
                    collection = "posthoc" if "/posthoc/" in path else "coefficients"
                    pos = int(path.split("/"+collection+"/")[1].split("/")[0])
                    obj = item[collection][pos]
                    labels = obj.get("groups", [obj.get("term")])
                    weight += 5 if all(str(v) in context for v in labels) else -3
                pool.append((weight, path, number))
        best = max((x[0] for x in pool), default=0)
        candidates = [(path, value) for w, path, value in pool if w == best]
        matches = [path for path, value in candidates if _matches(value, raw, op)]
        _check(matches, f"report drift {label} {raw}")
        if len(candidates) > 1:
            notes.append("Some values have several possible sources. Add analysis IDs or inline anchors.")
        seen.add(matches[0])

    for line in report.splitlines():
        row = re.fullmatch(r"\s*\|\s*(/[^|]*?)\s*\|\s*("+NUMBER+r")\s*\|\s*", line)
        if row:
            consume(row[1], row[2])
            continue
        rest = re.sub("("+NUMBER+r")<!--stat:(/.*?)-->", inline, line)
        _check("<!--stat:" not in rest, "broken numeric anchor")
        if rest.lstrip().startswith("#"):
            section = rest
            headers = []
        rest = re.sub(r"[*\x60]", "", rest).replace("−", "-")
        context = section+" "+rest
        if "|" in rest:
            cells = [cell.strip() for cell in rest.strip().strip("|").split("|")]
            if all(re.fullmatch(r"[: -]+", c) for c in cells):
                continue
            if any(c.lower() in LABELS or c.lower() in ("95% ci", "95%置信区间") for c in cells) and not any(
                    re.fullmatch(NUMBER, c) for c in cells):
                headers = cells
                continue
            for j, cell in enumerate(cells):
                head = headers[j].lower() if j < len(headers) else ""
                if head in ("95% ci", "95%置信区间"):
                    head = "ci"
                if j and cells[0].lower() in LABELS and head not in LABELS:
                    head = cells[0].lower()
                if head in LABELS:
                    m = re.fullmatch(r"([<≤>≥]?)\s*("+NUMBER+r")", cell)
                    if m:
                        labelled(head, m[2], context, m[1])
                    if head in ("ci", "置信区间") and (m := INTERVAL.search("CI "+cell)):
                        labelled(head, m[1], context, index=0)
                        labelled(head, m[2], context, index=1)
        for m in re.finditer(r"(?<![A-Za-z_])F\s*\(\s*("+NUMBER+r")\s*[,，]\s*("+NUMBER+
                             r")\s*\)\s*[=≈：:]\s*("+NUMBER+r")", rest, re.I):
            labelled("df", m[1], context, index=0)
            labelled("df", m[2], context, index=1)
            labelled("f", m[3], context)
        for m in re.finditer(r"(?:共计?|共有|纳入|合计|总计)\s*(\d+)\s*(?:例|人|个样本|条记录|行)", rest):
            labelled("n", m[1], context)
        for match in INTERVAL.finditer(rest):
            for j in range(2):
                labelled("ci", match[j+1], context, index=j)
        for m in CLAIM.finditer(rest):
            if not m[2] and not m[3] and m.start(4) == m.end(1) and m[1].isascii():
                continue  # Names such as t1 and R2 are labels, not measurements.
            if m[2]:
                labelled("df", m[2], context)
            labelled(m[1], m[4], context, m[3])
    _check(seen or result.get("status") == "not_applicable" and not claims, "no verifiable report statistics")
    if len(seen) < len(claims):
        notes.append("Selected statistics reported. Keep the full machine-readable results for review.")
    if not re.search(r"(?:抽样|独立性|sampling|independence)", report, re.I):
        notes.append("Consider documenting sampling units and independence.")
    return list(dict.fromkeys(notes))


def _lookup(obj, key):
    if key in obj:
        return obj[key]
    for part in key.strip("/").split("/" if key.startswith("/") else "."):
        if isinstance(obj, list):
            obj = obj[int(part)]
        else:
            _check(isinstance(obj, dict) and part in obj, f"missing field {key}")
            obj = obj[part]
    return obj


def _contract(spec, obj, root, label="result", pending=None):
    """Recognize JSON Schema, field declarations, nested templates and artifact lists."""
    types = {"number": (int, float), "float": (int, float), "integer": (int,), "int": (int,),
             "str": (str,), "string": (str,), "array": (list,), "list": (list,),
             "object": (dict,), "dict": (dict,), "boolean": (bool,), "bool": (bool,)}
    if isinstance(spec, list):
        for field in spec:
            if isinstance(field, str):
                _check(_lookup(obj, field) is not None, f"{label}/{field} null")
            else:
                _check(isinstance(field, dict), f"{label} invalid field declaration")
                key = field.get("name", field.get("field", field.get("key")))
                _check(isinstance(key, str), f"{label} missing field name")
                if field.get("required", True) or key in obj:
                    descriptor = {k: v for k, v in field.items() if k not in ("name", "field", "key", "required")}
                    _contract(descriptor, _lookup(obj, key), root, label+"/"+key, pending)
    elif isinstance(spec, dict):
        if isinstance(spec.get("type"), str) and spec["type"] in ("float", "int", "dict", "str", "bool", "list"):
            aliases = dict(float="number", int="integer", dict="object", str="string", bool="boolean", list="array")
            spec = dict(spec, type=aliases[spec["type"]])
        if (any(k in spec for k in ("properties", "$schema", "allOf", "oneOf", "anyOf", "enum", "const"))
                or isinstance(spec.get("type"), (str, list)) and
                (not isinstance(spec["type"], str) or spec["type"] in
                 ("object", "array", "string", "boolean", "null", "number", "integer"))):
            # Validate supplied local schemas without fetching remote resources.
            def local(s):
                if isinstance(s, dict):
                    for key, value in s.items():
                        if key in ("$ref", "$dynamicRef", "$recursiveRef"):
                            _check(value.startswith("#"), "external schema reference")
                        local(value)
                elif isinstance(s, list):
                    for value in s:
                        local(value)
            local(spec)
            try:
                import jsonschema
            except ImportError:
                _basic_schema(spec, obj, types, label)
            else:
                jsonschema.validate(instance=obj, schema=spec)
            for key in ("fields", "required_fields", "required_keys", "required_files"):
                if key in spec:
                    _contract({key: spec[key]}, obj, root, label, pending)
            return
        _check(obj is not None, label+" null")
        for key, desc in spec.items():
            if key in ("required", "required_fields", "required_keys", "fields", "result_fields",
                       "result_json", "result.json", "result_schema", "result_json_schema", "schema",
                       "required_result_fields", "required_result_keys", "result_json_required_keys",
                       "result_json_required_fields", "required_json_keys"):
                _check(isinstance(desc, (dict, list)), "unsupported "+key)
                _contract(desc, obj, root, label, pending)
            elif key in ("required_files", "files", "artifacts"):
                _check(isinstance(desc, (list, dict)), "invalid file contract")
                for entry in desc:
                    name = entry if isinstance(entry, str) else entry.get("path", entry.get("name"))
                    _check(isinstance(name, str), "missing artifact name")
                    file = (root/name).resolve()
                    planned = pending is not None and file == pending[0]
                    _check(file.is_relative_to(root) and (planned or file.is_file() and file.stat().st_size),
                           "missing or unsafe artifact "+name)
                    rules = desc[entry] if isinstance(desc, dict) else entry
                    if isinstance(rules, dict) and file.suffix == ".json":
                        _contract({k: v for k, v in rules.items() if k not in ("name", "path")},
                                  pending[1] if planned else _load(file), root, name, pending)
            else:
                value = _lookup(obj, key)
                _contract(desc, value, root, label+"/"+key, pending)
    elif isinstance(spec, str) and spec.lower() in types:
        _check(type(obj) in types[spec.lower()], label+" type")
    else:
        _check(obj is not None, label+" null")


def check_contract(case, result, root, pending=None):
    _check(isinstance(case, dict) and isinstance(result, dict), "invalid case or result")
    _check(case.get("case_id") is not None and type(case["case_id"]) is type(result.get("case_id"))
           and case["case_id"] == result["case_id"], "case_id mismatch")
    contract = case["output_contract"]
    _check(isinstance(contract, (dict, list)), "invalid output_contract")
    _contract(contract, result, Path(root).resolve(),
              pending=(Path(pending).resolve(), result) if pending else None)


def _basic_schema(spec, obj, types, label):
    allowed = {"type", "required", "properties", "additionalProperties", "enum", "const",
               "items", "description", "title", "$schema", "required_files", "required_fields"}
    _check(set(spec) <= allowed, "Install jsonschema for advanced local constraints")
    if "type" in spec:
        kinds = spec["type"] if isinstance(spec["type"], list) else [spec["type"]]
        _check(any(type(obj) in types.get(t, ()) or t == "null" and obj is None for t in kinds), label+" type")
    if "enum" in spec:
        _check(obj in spec["enum"], label+" enum")
    if "const" in spec:
        _check(obj == spec["const"], label+" const")
    if isinstance(obj, dict):
        props = spec.get("properties", {})
        _check(set(spec.get("required", [])) <= obj.keys(), label+" required")
        if spec.get("additionalProperties") is False:
            _check(obj.keys() <= props.keys(), label+" unexpected property")
        for key in obj:
            rule = props.get(key, spec.get("additionalProperties", {}))
            if isinstance(rule, dict):
                _basic_schema(rule, obj[key], types, label+"/"+key)
    if isinstance(obj, list) and "items" in spec:
        for index, value in enumerate(obj):
            _basic_schema(spec["items"], value, types, f"{label}/{index}")


def _summary(record):
    rows = record.get("analyses", [record])
    keys = ("id table status method n_total n_valid n_missing n_used n_duplicates n_iqr_outliers "
            "statistic df p_value p_adjusted mean_difference mean_difference_ci hedges_g cohen_dz "
            "cliffs_delta rank_biserial hodges_lehmann shift_ci median_difference epsilon_squared "
            "eta_squared omega_squared cramers_v r_squared adj_r_squared vif coefficients bootstrap_target "
            "bootstrap_ci descriptive mean_bootstrap_ci posthoc").split()
    summary, assumptions, sensitivity = [], {}, {}
    for i, row in enumerate(rows):
        name = str(row.get("id", i))
        core = {k: row[k] for k in keys if k in row}
        core["config"] = row.get("config", {})
        if "pairs" in row:
            core["pairs"] = row["pairs"]
        summary.append(core)
        assumptions[name] = row.get("assumptions", [p.get("assumptions") for p in row.get("pairs", [])])
        alternatives = {}
        for variant, alt in row.get("sensitivity", {}).items():
            item = {k: alt[k] for k in [*keys, "n_removed", "pairs"] if k in alt}
            if "p_value" in alt and "p_value" in row:
                alpha = row["config"]["alpha"]
                item["same_nominal_decision"] = (row["p_value"] <= alpha) == (alt["p_value"] <= alpha)
            alternatives[variant] = item
        sensitivity[name] = dict(enabled=row.get("config", {}).get("sensitivity", False),
                                 comparisons=alternatives)
    return dict(analyses=summary, assumptions=assumptions, sensitivity=sensitivity)


def _fields(spec):
    if isinstance(spec, list):
        for v in spec:
            if isinstance(v, str):
                yield v, {}
            elif isinstance(v, dict) and v.get("required", True):
                yield v.get("name", v.get("field", v.get("key"))), v
    elif isinstance(spec, dict):
        props = spec.get("properties", {})
        for key, desc in spec.items():
            if key in ("required", "required_fields", "required_keys", "fields", "result_fields",
                       "result_json", "result.json", "result_schema", "result_json_schema", "schema",
                       "required_result_fields", "required_result_keys", "result_json_required_keys",
                       "result_json_required_fields", "required_json_keys"):
                for k, rule in _fields(desc):
                    yield k, props.get(k, rule)
            elif key in ("required_files", "files", "artifacts"):
                for path in desc:
                    name = path if isinstance(path, str) else path.get("path", path.get("name"))
                    if Path(name).name == "result.json":
                        rule = desc[path] if isinstance(desc, dict) else path
                        if isinstance(rule, dict):
                            yield from _fields(rule)
            elif key not in {"properties", "type", "additionalProperties", "name", "path", "description",
                             "title", "$schema", "items", "enum", "const"}:
                yield key, desc


def assemble(case, record, paths):
    _check(case.get("case_id") is not None, "missing original case_id")
    _check(record.get("status") in ("ok", "not_applicable"), "missing stats status")
    summary = _summary(record)
    messages = list(record.get("warnings", []))
    for row in record.get("analyses", []):
        messages.extend(f"{row['id']}: {w}" for w in row["warnings"])
    output = dict(case_id=case["case_id"], status=record["status"], warnings=list(dict.fromkeys(messages)),
                  stats_path=paths[0], report_path=paths[1], artifacts=paths,
                  summary=summary, assumptions=summary["assumptions"], sensitivity=summary["sensitivity"])
    values = {**record, **output, "stats": record, "statistics": record, "analysis": record,
              "results": summary["analyses"], "analyses": record.get("analyses", [record]),
              "analysis_summary": summary, "key_results": summary["analyses"], "key_statistics": summary,
              "statistics_summary": summary, "statistical_summary": summary, "core_statistics": summary,
              "answer": summary, "report": paths[1], "stats_file": paths[0], "report_file": paths[1],
              "artifact_paths": paths, "files": paths, "assumption_checks": summary["assumptions"],
              "sensitivity_analysis": summary["sensitivity"], "data_quality": record.get("quality", summary["analyses"])}
    def resolve(key, rule):
        kind = rule.get("type") if isinstance(rule, dict) else rule
        if key in values:
            value = values[key]
            if kind in ("string", "str") and not isinstance(value, str):
                return json.dumps(value, ensure_ascii=False, allow_nan=False)
            if kind in ("object", "dict") and key in ("artifacts", "artifact_paths"):
                return dict(stats=paths[0], report=paths[1], extra=paths[2:])
            if kind in ("array", "list") and key in ("summary", "statistics", "results"):
                return summary["analyses"]
            return value
        nested = dict(_fields(rule))
        if nested:
            return {k: resolve(k, r) for k, r in nested.items()}
        raise ValueError(f"No evidence for required field {key}. Supply the case-specific value separately.")
    contract = case["output_contract"]
    for field, rule in _fields(contract):
        parts = field.strip("/").split("/" if field.startswith("/") else ".")
        parent = output
        for part in parts[:-1]:
            parent = parent.setdefault(part, {})
        key = parts[-1]
        if key != "case_id" and (key not in parent or rule):
            parent[key] = resolve(key, rule)
    schema = contract
    while isinstance(schema, dict):
        if schema.get("additionalProperties") is False:
            output = {key: value for key, value in output.items() if key in schema.get("properties", {}) or key == "case_id"}
        schema = next((schema[k] for k in ("result_schema", "result_json_schema", "schema", "result_json", "result.json")
                       if k in schema), None)
    return output


def _audit_quality(frame, item):
    _same(item, dict(rows=len(frame), row_index_base=0, duplicates=int(frame.duplicated().sum()),
                     duplicate_rows=frame.index[frame.duplicated()].tolist()), "quality")
    _check(set(item["columns"]) == set(frame.columns), "quality columns")
    duplicates, outliers = [], {}
    for i, col in enumerate(frame):
        x = frame[col]
        expected = dict(n_missing=int(x.isna().sum()), missing_rows=x.index[x.isna()].tolist(),
                        n_unique=x.nunique(), zero_variance=x.nunique() == 1, iqr_outliers=None)
        if pd.api.types.is_numeric_dtype(x) and not pd.api.types.is_bool_dtype(x):
            finite = x[np.isfinite(x)]
            q1, q3 = finite.quantile([.25, .75])
            margin = 1.5*(q3-q1)
            flagged = finite[(finite < q1-margin) | (finite > q3+margin)]
            outliers[col] = flagged.index.tolist()
            expected.update(iqr_outliers=len(flagged), n_nonfinite=int(x.count()-len(finite)),
                            zero_variance=finite.nunique() == 1)
        _same(item["columns"][col], expected, "quality/"+col)
        for previous in frame.columns[:i]:
            if frame[previous].equals(x):
                duplicates.append([previous, col])
                break
    _same(item, dict(duplicate_columns=duplicates, iqr_rows=outliers), "quality")
    _check(outliers.keys() == item["iqr_rows"].keys(), "unexpected IQR column")


def _audit_record(source, table, record):
    cache = {}
    suite = record.get("kind") == "suite"
    def reopen(item):
        selected = item.get("table", table)
        if table is not None:
            _check(selected == table, "table mismatch")
        src = Path(source)
        if src.is_dir():
            src = (src/Path(item["source"]).name).resolve()
            _check(src.is_relative_to(Path(source).resolve()), "source outside inventory")
        key = str(src), selected
        if key not in cache:
            cache[key] = _read(src, selected)
        return cache[key]

    rows = record["analyses"] if suite else [record]
    if suite:
        _check(len(set(r["id"] for r in rows)) == len(rows), "duplicate analysis id")
        _check(record["quality"], "missing quality inventory")
        for item in record["quality"]:
            _audit_quality(reopen(item), item)
        _check({(r["source"], r["table"]) for r in rows} <=
               {(q["source"], q["table"]) for q in record["quality"]}, "missing source quality")
        _same(record, {"status": "ok" if any(r["status"] == "ok" for r in rows) else "not_applicable"}, "suite")
    for row in rows:
        frame = reopen(row)
        cfg = row["config"]
        _check(cfg["adjust"] in {"holm", "bh"} and 0 < cfg["alpha"] < 1 and
               type(cfg["sensitivity"]) is bool and cfg["bootstrap"] > 0 and cfg["seed"] >= 0, "invalid config")
        _audit_frame(frame, row, cfg, "primary")
    if suite:
        for adjustment in ("bh", "holm"):
            family = [r for r in rows if "p_value" in r and r["config"]["adjust"] == adjustment]
            expected = [dict(p_value=r["p_value"]) for r in family]
            _adjust(expected, dict(adjust=adjustment, alpha=.05))
            for r, e in zip(family, expected):
                e["reject_adjusted"] = e["p_adjusted"] <= r["config"]["alpha"]
                _same(r, e, r["id"])
    return dict(tables=len(cache), analyses=len(rows), rows_by_table=[len(f) for f in cache.values()])


def _audit_result(record, result, stats_path, report_path, case):
    if "case_id" in record:
        _check(type(record["case_id"]) is type(case["case_id"]) and record["case_id"] == case["case_id"],
               "case_id mismatch in statistics")
    if result.get("status") in ("ok", "not_applicable"):
        _same(result["status"], record["status"], "result/status")
    # Rebuild the contract projections from audited values, including nested and aliased fields.
    paths = result.get("artifacts", result.get("artifact_paths", []))
    if isinstance(paths, dict) and {"stats", "report"} <= paths.keys():
        paths = [paths["stats"], paths["report"], *paths.get("extra", [])]
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        paths = []
    if "artifacts" in result or "artifact_paths" in result:
        _check(len(paths) >= 2 and Path(paths[0]).resolve() == Path(stats_path).resolve()
               and Path(paths[1]).resolve() == Path(report_path).resolve(), "artifact path mismatch")
        for path in paths:
            _check(Path(path).is_file() and Path(path).stat().st_size, "missing artifact "+path)
    else:
        paths = [str(stats_path), str(report_path)]
    projected = {}
    if "stats_path" in result or "summary" in result or "statistics" in result:
        try:
            projected = assemble(case, record, paths)
        except ValueError:
            projected = {}  # A manually supplied case-specific field may lack a generic projection.
        for key in projected.keys() & result.keys():
            if key not in {"warnings", "status", "stats_path", "report_path", "artifacts"}:
                _same(result[key], projected[key], "result/"+key)
                _same(projected[key], result[key], "result/"+key)
    for key in ("statistics", "stats", "analysis"):
        if isinstance(result.get(key), dict):
            _same(record, result[key], key)
    for key in record.keys() & result.keys():
        if key not in {"source", "table", "interpretation", "warnings", "status", "assumptions", "sensitivity"}:
            _same(result[key], record[key], "result/"+key)
    summary = _summary(record)
    for key in ("summary", "analysis_summary", "key_statistics", "statistics_summary", "statistical_summary", "core_statistics", "answer",
                "assumptions", "sensitivity", "assumption_checks", "sensitivity_analysis", "results"):
        if key in projected or key not in result or key == "answer" and isinstance(result[key], str):
            continue
        expected = {"assumptions": summary["assumptions"], "sensitivity": summary["sensitivity"],
                    "assumption_checks": summary["assumptions"], "sensitivity_analysis": summary["sensitivity"],
                    "results": summary["analyses"]}.get(key, summary)
        actual = result[key]
        if isinstance(actual, str):
            actual = json.loads(actual)
        if isinstance(actual, list) and expected is summary:
            expected = summary["analyses"]
        _same(actual, expected, "result/"+key)
    for key, path in (("stats_path", stats_path), ("report_path", report_path)):
        if key in result:
            _check(Path(result[key]).resolve() == Path(path).resolve(), "wrong "+key)


def verify(source, stats_path, report_path, result_path, case_path="/input/case.json", table=None):
    errors, warnings = [], []
    checks = {}
    outcome = dict(errors=errors, warnings=warnings, checks_summary=checks)
    try:
        record = _load(stats_path)
        case, result = _load(case_path), _load(result_path)
        report = Path(report_path).read_text(encoding="utf-8-sig")
        check_contract(case, result, Path(result_path).parent)
        checks["contract"] = True
        outcome["case_id"] = case["case_id"]
        checks.update(_audit_record(source, table, record))
        if checks["tables"] == 1:
            outcome["n_total"] = checks["rows_by_table"][0]
        checks["recomputed"] = True
        warnings.extend(check_report(report, record))
        checks["report"] = True
        _audit_result(record, result, stats_path, report_path, case)
        checks["result"] = True
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {str(exc)[:600]}")
    outcome.update(ok=not errors, verified=not errors, status="failed" if errors else "ok")
    return outcome


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("verify")
    for arg in ("source", "stats_path", "report_path", "result_path"):
        p.add_argument(arg)
    p.add_argument("--case", dest="case_path", default="/input/case.json")
    p.add_argument("--table")
    params = vars(parser.parse_args(argv))
    params.pop("command")
    outcome = verify(**params)
    print(json.dumps(outcome, allow_nan=False, separators=(",", ":")))
    return 0 if outcome["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

