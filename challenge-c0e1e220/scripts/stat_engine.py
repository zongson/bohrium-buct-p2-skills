"""Import analyze(frame, kind, columns, ...) or run KIND SOURCE --columns ... .
For grouped designs give one outcome and --group. Paired columns are row-aligned.
For OLS put the response first. All signed contrasts use first minus second.
"""
import argparse
import itertools
import json
import html
import math
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

if __package__:
    from .inspect_data_sources import load_data, iqr_mask, profile, _tables, distinct_paths
else:
    from inspect_data_sources import load_data, iqr_mask, profile, _tables, distinct_paths


OPTIONS = {
    "describe": (),
    "independent": ("welch_t", "mann_whitney"),
    "paired": ("paired_t", "wilcoxon"),
    "multigroup": ("anova", "welch_anova", "kruskal"),
    "correlation": ("pearson", "spearman"),
    "categorical": ("chi_square", "fisher"),
    "ols": ("ols",),
}


def _native(v):
    if isinstance(v, dict):
        return {k: _native(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, np.ndarray)):
        return [_native(x) for x in v]
    if isinstance(v, np.generic):
        return _native(v.item())
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, (pd.Timestamp, pd.Timedelta)):
        return str(v)
    return v


def _na(reason):
    return {"status": "not_applicable", "warnings": [str(reason)]}


def describe(values):
    """Finite observations only. n_missing counts all unusable entries."""
    raw = pd.Series(values, dtype="object")
    x = pd.to_numeric(raw, errors="coerce").astype(float).replace([np.inf, -np.inf], np.nan)
    n = int(x.count())
    q1, median, q3 = x.quantile([.25, .5, .75])
    varying = x.nunique() > 1
    return _native(dict(n=n, n_total=len(x), n_valid=n, n_missing=len(x)-n, mean=x.mean(), sd=x.std(ddof=1),
                        median=median, iqr=q3-q1, q25=q1, q75=q3, min=x.min(), max=x.max(),
                        skew=x.skew() if varying and n >= 3 else None,
                        kurtosis=x.kurt() if varying and n >= 4 else None))


def _test(result):
    return {"statistic": result.statistic, "p_value": result.pvalue}


def _shapiro(x):
    if len(x) < 3 or np.ptp(x) == 0:
        return _na("Shapiro requires at least three varying observations")
    result = _test(stats.shapiro(x))
    if len(x) > 5000:
        result["warnings"] = ["Shapiro p-value may be inaccurate above 5000, excluded from routing"]
    return result


def _screen(arrays, alpha, independent=False):
    tests = [_shapiro(x) for x in arrays]
    diag = {"shapiro": tests}
    rank = any(t.get("p_value", 1) < alpha and len(x) <= 5000 for t, x in zip(tests, arrays))
    if independent:
        levene = _test(stats.levene(*arrays, center="median"))
        if not np.isfinite(levene["p_value"]):
            levene = _na("Undefined Levene statistic, prefer Welch")
        diag["levene_median"] = levene
    return diag, rank


def _adjust(rows, adjust, alpha):
    valid = [r for r in rows if r.get("p_value") is not None]
    if valid:
        valid.sort(key=lambda r: r["p_value"], reverse=adjust == "bh")
        bound = 1. if adjust == "bh" else 0.
        for remaining, row in zip(range(len(valid), 0, -1), valid):
            p = row["p_value"]
            bound = (min(bound, p*len(valid)/remaining) if adjust == "bh"
                     else max(bound, min(1., remaining*p)))
            row.update(p_adjusted=bound, reject_adjusted=bound <= alpha)


def _hl(x, y, alpha):
    """Invert the continuous-null U distribution for a common-shape location shift."""
    m, n = sorted((len(x), len(y)))
    size = m*n
    ties = np.unique(np.r_[x, y]).size < m+n
    if m+n <= 64:
        # Coefficients of the Gaussian binomial polynomial count rank allocations.
        counts = [1] + [0]*size
        for i in range(1, m+1):
            for j in range(size, n+i-1, -1):
                counts[j] -= counts[j-n-i]
            for j in range(i, size+1):
                counts[j] += counts[j-i]
        tail = alpha/2 * math.comb(m+n, m)
        k = sum(c <= tail for c in itertools.accumulate(counts))
        rule = "U inversion"
    else:
        k = max(0, round(size/2 + stats.norm.ppf(alpha/2)*math.sqrt(size*(m+n+1)/12)))
        rule = "normal approximation to U"
    if ties:
        rule += " (approximate with ties)"
    if size <= 2_000_000:
        diffs = np.subtract.outer(x, y).ravel()
        diffs.partition([(size-1)//2, size//2, max(0, k-1), size-k if k else size-1])
        select = diffs.__getitem__
    else:
        # Selection in the sorted pairwise difference matrix, O(m+n) storage.
        a, b = np.sort(x), np.sort(-y)
        def select(index):
            lo, hi = a[0]+b[0], a[-1]+b[-1]
            for _ in range(100):
                mid = lo/2 + hi/2
                if mid == lo or mid == hi:
                    break
                if np.searchsorted(b, mid-a, side="right").sum() > index:
                    hi = mid
                else:
                    lo = mid
            return hi
    shift = (select((size-1)//2) + select(size//2))/2
    return dict(hodges_lehmann=shift, shift_ci=[select(k-1), select(size-k)] if k else None,
                ci_method=rule, ci_unbounded=not k)


def _two(x, y, method, alpha, interval=True):
    if method == "mann_whitney":
        u = stats.mannwhitneyu(x, y, alternative="two-sided", method="auto")
        delta = 2*u.statistic/(len(x)*len(y))-1
        return dict(**_test(u), cliffs_delta=delta, rank_biserial=delta,
                    **(_hl(x, y, alpha) if interval else {}))
    if method == "wilcoxon":
        d = x-y
        nz = d[d != 0]
        if len(nz) < 3:
            return _na("Fewer than three nonzero differences")
        ranks = stats.rankdata(abs(nz))
        return dict(**_test(stats.wilcoxon(nz, alternative="two-sided", method="auto")),
                    n_zero=len(d)-len(nz), rank_biserial=np.sign(nz) @ ranks / ranks.sum())
    if method == "paired_t":
        t = stats.ttest_rel(x, y)
        effect = {"cohen_dz": (x-y).mean()/(x-y).std(ddof=1)}
    else:
        t = stats.ttest_ind(x, y, equal_var=False)
        df = len(x)+len(y)-2
        pooled = math.sqrt(((len(x)-1)*x.var(ddof=1)+(len(y)-1)*y.var(ddof=1))/df)
        effect = {"hedges_g": (1-3/(4*df-1))*(x.mean()-y.mean())/pooled,
                  "effect_basis": "Pooled SD, approximate Hedges correction J(df) = 1 - 3/(4df - 1)"}
    return dict(**_test(t), df=t.df, mean_difference=(x-y).mean() if method == "paired_t"
                else x.mean()-y.mean(), mean_difference_ci=list(t.confidence_interval(1-alpha)),
                **effect)


def _multi(arrays, labels, method, cfg):
    n, k = sum(map(len, arrays)), len(arrays)
    if method == "kruskal":
        h = stats.kruskal(*arrays)
        out = dict(**_test(h), df=k-1, epsilon_squared=h.statistic/(n-1),
                   effect_basis="Rank epsilon squared H/(N-1)")
        pair_method = "mann_whitney"
    else:
        if method == "anova":
            test, df = stats.f_oneway(*arrays), [k-1, n-k]
            f, p = test.statistic, test.pvalue
        else:
            sizes = np.array(list(map(len, arrays)))
            weights = sizes / [x.var(ddof=1) for x in arrays]
            means = np.array(list(map(np.mean, arrays)))
            mu = np.average(means, weights=weights)
            correction = np.sum((1-weights/weights.sum())**2/(sizes-1))/(k*k-1)
            f = np.sum(weights*(means-mu)**2)/((k-1)*(1+2*(k-2)*correction))
            df = [k-1, 1/(3*correction)]
            p = stats.f.sf(f, *df)
        total = np.var(np.concatenate(arrays))*n
        within = sum(len(x)*x.var() for x in arrays)
        mse = within/(n-k)
        out = dict(statistic=f, p_value=p, df=df, eta_squared=1-within/total,
                   omega_squared=(total-within-(k-1)*mse)/(total+mse),
                   effect_basis="Classical descriptive sums of squares, including for Welch F")
        pair_method = "welch_t"
    rows = []
    for i, j in itertools.combinations(range(k), 2):
        test = _two(arrays[i], arrays[j], pair_method, cfg["alpha"], interval=True)
        rows.append(dict(groups=[labels[i], labels[j]], method=pair_method, **test))
    _adjust(rows, cfg["adjust"], cfg["alpha"])
    out["posthoc"] = rows
    return out


def _bootstrap(x, y, cfg):
    rng = np.random.default_rng(cfg["seed"])
    samples = []
    batch = max(1, min(256, 500000//len(x)))
    for i in range(0, cfg["bootstrap"], batch):
        idx = rng.integers(len(x), size=(min(batch, cfg["bootstrap"]-i), len(x)))
        a, b = [stats.rankdata(v[idx], axis=1) - (len(x)+1)/2 for v in (x, y)]
        den = np.sqrt((a*a).sum(1)*(b*b).sum(1))
        ok = den > 0
        samples.extend((a*b).sum(1)[ok]/den[ok])
    q = cfg["alpha"]/2
    return dict(bootstrap_valid=len(samples), bootstrap_degenerate=cfg["bootstrap"]-len(samples),
                ci=np.quantile(samples, [q, 1-q]) if samples else None,
                ci_method="paired percentile bootstrap")


def _correlation(pair, cfg):
    x, y = pair.dropna().to_numpy(float).T
    out = dict(columns=list(pair.columns), n_used=len(x), n_excluded=len(pair)-len(x))
    if len(x) < 3 or any(np.ptp(v) == 0 for v in (x, y)):
        return dict(**out, **_na("Insufficient complete pairs or constant column"))
    diag, rank = _screen([x, y], cfg["alpha"])
    rec = "spearman" if rank else "pearson"
    method = rec if cfg["method"] == "auto" else cfg["method"]
    if method == "pearson":
        r = stats.pearsonr(x, y)
        out.update(**_test(r), r=r.statistic, ci=list(r.confidence_interval(1-cfg["alpha"])),
                   ci_method="Fisher z" if len(x) > 3 else "uninformative at n=3")
    else:
        r = stats.spearmanr(x, y)
        out.update(**_test(r), rho=r.statistic, **_bootstrap(x, y, cfg))
        if out["ci"] is None:
            return dict(columns=list(pair.columns), n_used=len(x), n_excluded=len(pair)-len(x),
                        **_na("No nondegenerate bootstrap replicates"))
    return dict(**out, status="ok", method=method, recommended=rec, assumptions=diag)


def _categorical(df, cfg):
    table = pd.crosstab(df.iloc[:, 0], df.iloc[:, 1])
    if min(table.shape) < 2:
        return _na("Need at least two observed levels per variable")
    chi = stats.chi2_contingency(table, correction=False)
    sparse = chi.expected_freq.min() < 5
    rec = "fisher" if sparse and table.shape == (2, 2) else "chi_square"
    method = rec if cfg["method"] == "auto" else cfg["method"]
    out = dict(method=method, recommended=rec, counts=table.to_numpy(), rows=table.index.tolist(),
               levels=table.columns.tolist(), expected_min=chi.expected_freq.min(),
               cramers_v=math.sqrt(chi.statistic/(len(df)*(min(table.shape)-1))))
    if method == "fisher":
        if table.shape != (2, 2):
            return _na("Fisher exact requires a 2 by 2 table")
        fisher = stats.fisher_exact(table.to_numpy())
        out.update(**_test(fisher), odds_ratio_infinite=np.isinf(fisher.statistic))
    else:
        out.update(**_test(chi), df=chi.dof)
        if sparse:
            out["warnings"] = ["Sparse expected counts, chi-square approximation may be unreliable"]
    return out


def _ols(df, cfg):
    y = df.iloc[:, 0].to_numpy(float)
    design = np.column_stack((np.ones(len(df)), df.iloc[:, 1:]))
    if len(df) <= design.shape[1] or np.linalg.matrix_rank(design) < design.shape[1] or not np.ptp(y):
        return _na("Constant response, rank deficiency or no residual degrees of freedom")
    df_names, row_indices = df.columns[1:], df.index.to_numpy()
    n, k = design.shape
    df = n-k
    q, upper = np.linalg.qr(design, mode="reduced")
    beta = np.linalg.solve(upper, q.T @ y)
    resid = y-design @ beta
    if np.linalg.norm(resid) <= np.finfo(float).eps*n*np.linalg.norm(y):
        return _na("Exact fit, residual variance is effectively zero")
    rss = resid @ resid
    total = np.sum((y-y.mean())**2)
    mse = rss/df
    inv = np.linalg.inv(upper)
    se = np.linalg.norm(inv, axis=1)*np.sqrt(mse)
    width = stats.t.ppf(1-cfg["alpha"]/2, df)*se
    f = max(0., total-rss)/(k-1)/mse
    coefficients, vif, notes = [], {}, []
    for i, key in enumerate([None, *df_names]):
        t = beta[i]/se[i]
        row = dict(term=key, estimate=beta[i], beta=beta[i], se=se[i], t=t,
                   p_value=2*stats.t.sf(abs(t), df), ci=[beta[i]-width[i], beta[i]+width[i]])
        if i:
            v = np.sum((design[:, i]-design[:, i].mean())**2)*np.sum(inv[i]**2)
            limit = 10 if v > 10 else 5 if v > 5 else None
            vif[key] = v
            row.update(vif=v, vif_flag=f"VIF > {limit}" if limit else "ok")
            if limit:
                notes.append(f"{key}: VIF > {limit}, check multicollinearity")
        coefficients.append(row)
    # Studentized Breusch-Pagan (Koenker), with an intercept in the auxiliary model.
    squared = resid**2 - rss/n
    if np.linalg.norm(squared) <= np.finfo(float).eps*n*rss:
        bp = _na("Squared residuals have no variation")
        notes.extend(bp["warnings"])
    else:
        lm = n*np.sum((q.T @ squared)**2)/(squared @ squared)
        bp = dict(statistic=lm, df=k-1, p_value=stats.chi2.sf(lm, k-1), method="Koenker BP")
        if bp["p_value"] < cfg["alpha"]:
            notes.append("Heteroscedasticity signal, conventional OLS SE and CI may be unreliable")
    h = np.sum(q*q, axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        cook = np.where(1-h > 1e-12, resid**2*h/(k*mse*(1-h)**2), np.nan)
    flagged = (h > 2*k/n) | (cook > 4/n) | ~np.isfinite(cook)
    influence = dict(row_indices=row_indices, leverage=h, cooks_d=cook,
                     leverage_threshold=2*k/n, cooks_d_threshold=4/n,
                     influential_rows=row_indices[flagged])
    if not np.isfinite(cook).all():
        notes.append("Cook's D undefined at unit leverage")
    normal = _shapiro(resid)
    return dict(method="ols", coefficients=coefficients, vif=vif, warnings=notes,
                r_squared=1-rss/total, adj_r_squared=1-mse*(n-1)/total, statistic=f,
                p_value=stats.f.sf(f, k-1, df), df=[k-1, df], residual_shapiro=normal,
                breusch_pagan=bp, assumptions=dict(residual_shapiro=normal, breusch_pagan=bp),
                influence=influence)


def _percentiles(samples, cfg):
    tail = cfg["alpha"]/2
    finite = np.asarray(samples)[np.isfinite(samples)]
    return np.quantile(finite, [tail, 1-tail]) if len(finite) else None


def _resample(arrays, cfg, target):
    """Resample within groups. For paired designs the input is a vector of differences."""
    rng = np.random.default_rng(cfg["seed"])
    values = []
    n = sum(map(len, arrays))
    batch = max(1, min(256, 250000//n))
    for start in range(0, cfg["bootstrap"], batch):
        size = min(batch, cfg["bootstrap"]-start)
        blocks = [rng.choice(a, size=(size, len(a))) for a in arrays]
        if target == "mean":
            estimates = blocks[0].mean(1)
        elif target == "mean_difference":
            estimates = blocks[0].mean(1)-blocks[1].mean(1)
        elif target == "median_difference":
            estimates = np.median(blocks[0], axis=1)
        else:
            pooled = np.concatenate(blocks, axis=1)
            if target == "epsilon_squared":
                pooled = stats.rankdata(pooled, axis=1)
                blocks = np.split(pooled, np.cumsum(list(map(len, arrays)))[:-1], axis=1)
            total = pooled.var(1)*n
            within = sum(a.var(1)*a.shape[1] for a in blocks)
            estimates = 1-np.divide(within, total, out=np.full(size, np.nan), where=total > 0)
        values.extend(estimates)
    return _percentiles(values, cfg)


def _cramer_interval(counts, cfg):
    # Resample observed cell membership, keeping the original dimensions.
    n = counts.sum()
    rng = np.random.default_rng(cfg["seed"])
    values = []
    for _ in range(cfg["bootstrap"]):
        sample = rng.multinomial(n, counts.ravel()/n).reshape(counts.shape)
        expected = np.outer(sample.sum(1), sample.sum(0))/n
        if expected.min() > 0:
            values.append(np.sqrt(np.sum((sample-expected)**2/expected)/n/(min(counts.shape)-1)))
    return _percentiles(values, cfg)


def _run(frame, cfg):
    kind, cols, group = cfg["kind"], cfg["columns"], cfg["group"]
    alpha, method = cfg["alpha"], cfg["method"]
    raw = frame[cols]
    data = raw.copy()
    flags = pd.Series(False, index=frame.index)
    out = dict(status="ok", warnings=[], n_total=len(frame), n_duplicates=int(frame.duplicated().sum()),
               missing_by_column={c: int(frame[c].isna().sum()) for c in cols+([group] if group else [])})
    if kind != "categorical":
        data = raw.apply(pd.to_numeric, errors="coerce").astype(float).replace([np.inf, -np.inf], np.nan)
        out["invalid_by_column"] = (data.isna() & raw.notna()).sum().to_dict()
        out["descriptive"] = {c: describe(data[c]) for c in cols}
        for c in cols:
            if group:
                flags |= data[c].groupby(frame[group], observed=True, dropna=False).transform(iqr_mask)
            else:
                flags |= iqr_mask(data[c])
        if any(out["invalid_by_column"].values()):
            out["warnings"].append("Invalid numeric or nonfinite entries counted as unusable")
    valid = data.notna().any(axis=1) if kind == "describe" else data.notna().all(axis=1)
    if kind == "correlation":
        valid = data.notna().sum(axis=1) >= 2
    if group:
        valid &= frame[group].notna()
        groups = frame.groupby(group, sort=False, observed=True).indices
        out["groups"] = [{"label": label, "n_rows": len(pos),
                          "descriptive": {c: describe(data[c].iloc[pos]) for c in cols}}
                         for label, pos in groups.items()]
    out.update(n_used=int(valid.sum()), n_excluded=int((~valid).sum()), n_iqr_outliers=int(flags.sum()))
    out.update(n_valid=out["n_used"], n_missing=out["n_excluded"],
               excluded_rows=np.flatnonzero(~valid), iqr_rows=np.flatnonzero(flags),
               duplicate_rows=np.flatnonzero(frame.duplicated()), imputed_rows=[])
    if not valid.all():
        out["warnings"].append("Unusable rows counted in n_excluded, no imputation")
    if out["n_duplicates"] or flags.any():
        out["warnings"].append("Duplicate and IQR flags retained in this analysis")
    clean = data[valid]
    if clean.empty or (kind != "describe" and len(clean) < 3):
        result = _na("Empty or insufficient usable observations")
    elif kind == "describe":
        result = dict(method="describe", mean_bootstrap_ci={
            c: _resample([data[c].dropna().to_numpy()], cfg, "mean")
            for c in cols if data[c].count() >= 3 and data[c].nunique() > 1})
        if any(d["n"] < 3 or not d["sd"] for d in out["descriptive"].values()):
            out["warnings"].append("Limited or constant observations, some moments undefined")
    elif kind == "categorical":
        result = _categorical(clean, cfg)
        if "counts" in result:
            result.update(assumptions=dict(expected_min=result["expected_min"]),
                          bootstrap_target="cramers_v", bootstrap_ci=_cramer_interval(result["counts"], cfg))
    elif kind == "ols":
        result = _ols(clean, cfg)
    elif kind == "correlation":
        rows = [_correlation(data[[i, j]], cfg) for i, j in itertools.combinations(cols, 2)]
        _adjust(rows, cfg["adjust"], alpha)
        result = {"pairs": rows}
        if not any(r["status"] == "ok" for r in rows):
            result.update(_na("No estimable correlation pairs"))
        elif any(r["status"] != "ok" for r in rows):
            out["warnings"].append("Some pairs ineligible, correction covers estimable pairs")
    else:
        paired = kind == "paired"
        if paired:
            x, y = clean.to_numpy(float).T
            if not np.ptp(x) or not np.ptp(y):
                out["warnings"].append("Constant paired column, inference concerns within-row differences only")
            arrays = [x-y]
        else:
            arrays = [data.iloc[pos, 0].dropna().to_numpy(float) for pos in groups.values()]
        if not paired and ((kind == "independent" and len(arrays) != 2) or
                           (kind == "multigroup" and len(arrays) < 3)):
            result = _na("Unexpected number of observed groups")
        elif any(len(x) < 3 or np.ptp(x) == 0 for x in arrays):
            result = _na("Fewer than three observations or zero variance in a group or differences")
        else:
            diag, rank = _screen(arrays, alpha, not paired)
            if paired:
                rec = "wilcoxon" if rank else "paired_t"
            elif kind == "independent":
                rec = "mann_whitney" if rank else "welch_t"
            else:
                equal = diag["levene_median"].get("p_value", 0) >= alpha
                rec = "kruskal" if rank else ("anova" if equal else "welch_anova")
            if method == "auto":
                method = rec
            out.update(assumptions=diag, recommended=rec, method=method)
            if paired:
                result = _two(x, y, method, alpha)
            elif kind == "independent":
                result = _two(*arrays, method, alpha)
            else:
                result = _multi(arrays, list(groups), method, cfg)
            if "p_value" in result:
                if paired:
                    target = "median_difference" if method == "wilcoxon" else "mean_difference"
                    ci = _resample(arrays, cfg, "median_difference" if method == "wilcoxon" else "mean")
                    if method == "wilcoxon":
                        result["median_difference"] = np.median(arrays[0])
                else:
                    target = {"kruskal": "epsilon_squared", "anova": "eta_squared",
                              "welch_anova": "eta_squared"}.get(method, "mean_difference")
                    ci = _resample(arrays, cfg, target)
                    if method == "mann_whitney":
                        result["mean_difference"] = arrays[0].mean()-arrays[1].mean()
                result.update(bootstrap_target=target, bootstrap_ci=ci)
    if "bootstrap_ci" in result and result["bootstrap_ci"] is None:
        result = _na("No nondegenerate bootstrap replicates")
    out["warnings"].extend(result.pop("warnings", []))
    out.update(result)
    return out, flags


ALIASES = {"two_independent": "independent", "two_paired": "paired", "multi_group": "multigroup",
           "correlate": "correlation", "contingency": "categorical", "multiple_regression": "ols",
           "regression": "ols", "descriptives": "describe", "descriptive": "describe",
           "comparisons": "compare", "group_comparisons": "compare", "group_comparison": "compare",
           "paired_comparisons": "paired", "paired_comparison": "paired", "correlations": "correlation",
           "contingencies": "categorical"}


def _list(value):
    return [value] if isinstance(value, str) else list(value or [])


def _options(raw):
    opts = dict(raw)
    for old, new in (("analysis_id", "id"), ("type", "kind"), ("analysis", "kind"),
                     ("group_col", "group"), ("sig_level", "alpha"), ("value_col", "value"),
                     ("target", "value"), ("outcome", "value"), ("response", "value"),
                     ("features", "predictors"), ("variables", "columns"), ("cols", "columns")):
        if old in opts:
            opts.setdefault(new, opts.pop(old))
    kind = str(opts.get("kind", "describe")).lower().replace("-", "_").replace(" ", "_")
    opts["kind"] = ALIASES.get(kind, kind)
    if opts["kind"] == "sensitivity":
        opts["kind"] = opts.pop("base_kind", "compare" if opts.get("group") and opts.get("value") else "describe")
        opts["sensitivity"] = True
    if not opts.get("columns"):
        if "value" in opts:
            opts["columns"] = _list(opts.pop("value")) + _list(opts.pop("predictors", []))
        for keys in (("x", "y"), ("before", "after"), ("row", "column")):
            if all(key in opts for key in keys):
                opts["columns"] = [opts.pop(key) for key in keys]
                break
    return opts


def analyze(frame, kind="describe", columns=None, **options):
    try:
        opts = _options(dict(kind=kind, columns=columns, **options))
        identifier = opts.pop("id", None)
        notes = []
        if isinstance(opts.get("sensitivity"), str):
            value = opts["sensitivity"].strip().lower()
            opts["sensitivity"] = value not in ("0", "false", "no", "off")
            notes.append(f"Parsed sensitivity as {opts['sensitivity']}")
        if isinstance(opts.get("method"), str):
            opts["method"] = opts["method"].lower().replace("-", "_").replace(" ", "_")
        if opts["kind"] == "compare":
            group = opts.get("group")
            opts["kind"] = "multigroup" if group in frame and frame[group].nunique() > 2 else "independent"
        if isinstance(opts.get("columns"), str) and opts["columns"] not in frame and "," in opts["columns"]:
            opts["columns"] = [c.strip() for c in opts["columns"].split(",")]
            notes.append("Split comma-separated columns")
        for key, default, cast in (("alpha", .05, float), ("seed", 42, int), ("bootstrap", 1000, int)):
            if key in opts:
                try:
                    opts[key] = cast(opts[key])
                except (ValueError, TypeError):
                    opts[key] = default
                    notes.append(f"Invalid {key}, using {default}")
        adjust = str(opts.get("adjust", "holm")).lower().replace("-", "_")
        opts["adjust"] = {"fdr_bh": "bh", "bh_fdr": "bh", "fdr": "bh", "holm_bonferroni": "holm"}.get(adjust, adjust)
        if opts["adjust"] not in ("holm", "bh"):
            opts["adjust"] = "holm"
            notes.append("Unknown adjustment, using Holm")
        for key in list(opts):
            if key not in {"kind", "columns", "group", "method", "alpha", "adjust", "seed", "bootstrap", "sensitivity"}:
                notes.append(f"Unused option {key}")
                del opts[key]
        out = _analyze(frame, **opts)
        out["warnings"].extend(notes)
        if identifier is not None:
            out["id"] = identifier
        return out
    except Exception as exc:
        return _na(exc)


def _analyze(frame, kind="describe", columns=None, *, group=None, method="auto",
            alpha=.05, adjust="holm", seed=42, bootstrap=1000, sensitivity=True):
    """Primary analysis retains all rows except disclosed unusable values, by variable/pair/model."""
    try:
        if not isinstance(frame, pd.DataFrame) or frame.empty or not frame.columns.is_unique:
            return dict(**_na("Empty table or ambiguous columns"), n_total=len(frame) if frame is not None else 0)
        if columns is None and kind == "describe":
            columns = [c for c in frame.select_dtypes("number") if c != group]
        cols = [columns] if isinstance(columns, str) else list(columns or [])
        if kind not in OPTIONS or method not in ("auto", *OPTIONS[kind]):
            return _na("Unknown analysis or incompatible method")
        if seed < 0 or not 0 < alpha < 1 or adjust not in ("holm", "bh") or not isinstance(bootstrap, int) or bootstrap < 1:
            return _na("Invalid alpha, adjustment or bootstrap count")
        if not cols or len(set(cols)) != len(cols) or any(c not in frame for c in cols):
            return _na("Missing, repeated or unknown columns")
        if group is not None and (not group or group not in frame or group in cols):
            return _na("Invalid grouping column")
        if kind in ("independent", "multigroup"):
            if not group or len(cols) != 1:
                return _na("Specify one outcome and a group column")
        elif kind != "describe" and (group or len(cols) < 2 or
                                    (kind in ("paired", "categorical") and len(cols) != 2)):
            return _na("Invalid column count or grouping for this design")
        cfg = dict(kind=kind, columns=cols, group=group, method=method, alpha=alpha,
                   adjust=adjust, seed=seed, bootstrap=bootstrap, sensitivity=sensitivity)
        frame = frame.reset_index(drop=True)
        with warnings.catch_warnings(record=True) as events:
            warnings.simplefilter("always")
            out, flags = _run(frame, cfg)
            out.update(version=2, config=cfg, confidence_level=1-alpha, interpretation=[
                "Automatic screening is exploratory. Check sampling independence and design separately.",
                "Signed differences follow input column or first-observed group order.",
                "Mean difference intervals quantify uncertainty in population contrasts, not individual ranges.",
                "Rank tests concern distributions. Shift interpretation assumes similar shapes, signed ranks require symmetry.",
                "Association and significance alone do not establish causality or practical importance.",
                "No imputation. Descriptives use available values, correlations use pairwise complete observations.",
            ])
            if sensitivity:
                out["sensitivity"] = {}
                for name, mask in (("deduplicated", frame.duplicated()), ("without_iqr", flags)):
                    if mask.any():
                        variant, _ = _run(frame.loc[~mask].reset_index(drop=True), cfg)
                        variant["n_removed"] = int(mask.sum())
                        out["sensitivity"][name] = variant
            out["warnings"].extend(dict.fromkeys(str(w.message) for w in events))
            return _native(out)
    except (ValueError, KeyError, TypeError, ArithmeticError, np.linalg.LinAlgError) as exc:
        return _na(exc)


def run_file(source, table=None, **options):
    try:
        out = analyze(load_data(source, table), **options)
        out.update(source=str(source), table=table)
        return out
    except Exception as exc:
        return _na(exc)


def report_numbers(obj, path=""):
    """Yield JSON-pointer keyed numeric claims, excluding setup and identifiers."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if path or key not in {"config", "source", "table"}:
                yield from report_numbers(value, path+"/"+str(key).replace("~", "~0").replace("/", "~1"))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            yield from report_numbers(value, f"{path}/{i}")
    elif type(obj) in (float, int):
        yield path, obj


def render_report(result):
    """Return a lossless Markdown numeric appendix. Callers may add qualitative prose."""
    lines = ["| JSON pointer | Value |", "| --- | ---: |"]
    for path, number in report_numbers(result):
        key = path.replace("&", "&amp;").replace("|", "&#124;").replace("\n", "&#10;")
        lines.append(f"| {key} | {number} |")
    return "\n".join(lines)+"\n"


def _jobs(spec):
    jobs = spec.get("analyses", spec.get("items", spec.get("tests", [])))
    if isinstance(jobs, dict):
        if any(k in jobs for k in ("kind", "type", "analysis")):
            jobs = [jobs]
        else:
            jobs = [dict(job, id=key) for key, job in jobs.items()]
    for job in jobs:
        if isinstance(job, dict) and not any(k in job for k in ("kind", "type", "analysis")):
            job = dict(job, kind="compare" if ("group" in job or "group_col" in job)
                       and any(k in job for k in ("value", "value_col", "target")) else "describe")
        yield job if isinstance(job, dict) else {"kind": str(job)}
    for key in (*OPTIONS, *ALIASES, "compare", "sensitivity"):
        items = spec.get(key)
        if not items or isinstance(items, bool):
            continue
        if not isinstance(items, list):
            items = [items]
        if all(isinstance(item, str) for item in items):
            items = [items]
        for item in items:
            yield dict({"kind": key}, **(item if isinstance(item, dict) else {"columns": item}))


def run_suite(source=None, spec=None, **options):
    try:
        if isinstance(spec, (str, Path)):
            spec = _audit_module()._load(spec)
        return _run_suite(source, spec, **options)
    except Exception as exc:
        return dict(kind="suite", analyses=[], quality=[], **_na(exc))


def _run_suite(source=None, spec=None, *, auto_profile=False, table=None, group=None, **defaults):
    """Run analyses=[{id, kind, columns, group, table, ...}] or named sections."""
    spec = {"analyses": spec} if isinstance(spec, list) else dict(spec or {})
    explicit_source = source
    source = source or spec.get("source") or spec.get("input") or spec.get("data")
    table = table if table is not None else spec.get("table")
    group = group or spec.get("group") or spec.get("group_col")
    settings = dict(spec.get("defaults", {}))
    for k in ("seed", "bootstrap", "adjust", "alpha", "sig_level", "sensitivity"):
        if k in spec and not isinstance(spec[k], (list, dict)):
            settings[k] = spec[k]
    settings.update(defaults)
    settings = _options(settings)
    settings.pop("kind", None)
    jobs = list(_jobs(spec))
    notes = _list(spec.get("warnings"))
    frames, quality, analyses = {}, [], []
    if auto_profile or spec.get("auto_profile") or not jobs:
        if not source:
            return _na("Specify a source for auto-profile")
        for name, df, _ in _tables(Path(source), table):
            df.columns = df.columns.map(str)
            frames[str(source), name] = df
            nums = [c for c in df.select_dtypes("number") if c != group]
            g = group if group in df else None
            if group and not g:
                notes.append(f"{name}: no {group} column, skipped group comparisons")
            if nums:
                jobs.append(dict(kind="describe", table=name, columns=nums, group=g))
                if g:
                    jobs.extend(dict(kind="compare", table=name, group=g, value=c) for c in nums)
            else:
                notes.append(f"{name}: no numeric outcomes")
    for i, job in enumerate(jobs):
        opts = _options(job)
        src = str(explicit_source or opts.get("source") or source or "")
        opts.pop("source", None)
        name = opts.pop("table", table)
        key = src, name
        identifier = str(opts.pop("id", "") or f"analysis_{i+1}")
        if any(a["id"] == identifier for a in analyses):
            notes.append(f"Repeated analysis id {identifier}, added suffix")
            while any(a["id"] == identifier for a in analyses):
                identifier += "_copy"
        try:
            if key not in frames:
                frames[key] = load_data(src, name)
            if opts["kind"] in ("describe", "independent", "multigroup", "compare"):
                opts.setdefault("group", group)
            result = analyze(frames[key], **{**settings, **opts})
        except Exception as exc:
            result = _na(exc)
        result.update(id=identifier, source=src, table=name)
        analyses.append(result)
        if result["status"] != "ok":
            notes.append(f"{identifier}: " + " ".join(result["warnings"]))
    for (src, name), df in frames.items():
        quality.append(dict(source=src, table=name, **profile(df)))
        if df.attrs.get("encoding") not in (None, "utf-8-sig"):
            notes.append(f"{name}: confirm {df.attrs['encoding']} fallback decoding")
    if not analyses:
        notes.append("No analyses available, check source and table selection")
    # Adjust the family of primary tests as well as each within-analysis family.
    for adjust in ("bh", "holm"):
        rows = [r for r in analyses if r.get("config", {}).get("adjust") == adjust]
        _adjust(rows, adjust, .05)
        for row in rows:
            if "p_adjusted" in row:
                row["reject_adjusted"] = row["p_adjusted"] <= row["config"]["alpha"]
    status = "ok" if any(r["status"] == "ok" for r in analyses) else "not_applicable"
    return _native(dict(version=2, kind="suite", status=status, quality=quality, analyses=analyses,
                        warnings=notes, source=str(source) if source else None))


def _pointer(key):
    return str(key).replace("~", "~0").replace("/", "~1")


def _text(value):
    return html.escape(str(value).replace("\n", " ")).replace("`", "&#96;").replace("|", "&#124;")


def _number(row, path, key):
    value = row.get(key)
    anchor = html.escape(path+"/"+_pointer(key)).replace("--", "&#45;&#45;").replace("\n", "&#10;")
    if isinstance(value, list):
        return "[" + ", ".join(_number(dict(enumerate(value)), path+"/"+_pointer(key), i)
                               for i in range(len(value))) + "]"
    if value is None:
        return "NA"
    return f"{value}<!--stat:{anchor}-->"


def _metrics(row, path, fields):
    return "，".join(f"{key} = {_number(row, path, key)}" for key in fields.split()
                     if key in row and row[key] is not None)


EFFECTS = ("mean_difference mean_difference_ci hedges_g cohen_dz median_difference rank_biserial "
           "cliffs_delta hodges_lehmann shift_ci eta_squared omega_squared epsilon_squared "
           "cramers_v r rho ci r_squared adj_r_squared")


def _findings(row, path):
    fields = "statistic df p_value p_adjusted " + EFFECTS
    summary = _metrics(row, path, fields)
    if "bootstrap_ci" in row:
        summary += f"，{row['bootstrap_target']} 的 Bootstrap CI = {_number(row, path, 'bootstrap_ci')}"
    return summary


def _diagnostics(row, path):
    tests = row.get("assumptions", {})
    details = []
    for name, value in tests.items():
        base = path+"/assumptions/"+name
        if name == "shapiro":
            for j, item in enumerate(value):
                details.append("Shapiro–Wilk " + _metrics(item, f"{base}/{j}", "statistic p_value"))
        elif isinstance(value, dict):
            details.append(name+" "+(_metrics(value, base, "statistic p_value") or "不可估计"))
        else:
            details.append(_metrics(tests, path+"/assumptions", name))
    return "；".join(details)


def report_draft(record):
    sections = {name: [] for name in ("数据质量与抽样单位 / Data quality and sampling",
                                       "描述统计 / Descriptives", "假设前提与方法选择 / Assumptions",
                                       "推断结果、效应量与 CI / Estimates and intervals",
                                       "敏感性对照 / Sensitivity", "局限与边界 / Limitations")}
    quality, desc, methods, inference, sensitivity, limits = sections.values()
    quality.append("以原表行作为观测记录，配对按行对齐。请按研究设计确认抽样单位与独立性。"
                   "无静默删补，未插补缺失值。描述统计逐列取有效值，相关分析按对取值，模型使用完整记录。"
                   "主分析保留重复和 IQR 标记行，明细按零起始行号记录在统计文件中。")
    methods.append("自动选择属于探索性分析。按组或配对差值检查正态性，独立组用中位数 Levene 检查方差齐性。"
                   "未拒绝原假设不能保证前提成立。秩检验比较分布，移位解释需相似分布形状。")
    for index, inventory in enumerate(record.get("quality", [])):
        name = _text(inventory["table"] or inventory["source"])
        quality.append(f"数据表 `{name}` 的 " + _metrics(inventory, f"/quality/{index}", "rows duplicates")+"。")
    if record.get("kind") == "suite" and record.get("warnings"):
        limits.append(" ".join(_text(w) for w in record["warnings"]))
    for i, row in enumerate(record.get("analyses", [record])):
        path = f"/analyses/{i}" if "analyses" in record else ""
        cfg = row.get("config", {})
        label = _text(row.get("id", cfg.get("kind", "analysis")))
        cols = _text(", ".join(cfg.get("columns", [])))
        tag = f"**`{label}`**（`{cols}`）"
        origin = _text(str(row.get("source", ""))+" / "+str(row.get("table") or ""))
        quality.append(f"{tag} 来源 `{origin}`。" + _metrics(row, path,
                       "n_total n_valid n_missing n_duplicates n_iqr_outliers")+"。")
        blocks = [(row, path, "总体")] + [(g, f"{path}/groups/{j}", _text(g["label"]))
                                         for j, g in enumerate(row.get("groups", []))]
        for block, root, group in blocks:
            for c, d in block.get("descriptive", {}).items():
                stats_text = _metrics(d, root+"/descriptive/"+_pointer(c), "n n_missing mean sd median iqr")
                if c in block.get("mean_bootstrap_ci", {}):
                    stats_text += "，均值 Bootstrap CI = "+_number(block["mean_bootstrap_ci"], root+"/mean_bootstrap_ci", c)
                desc.append(f"{tag} `{group}` 中 `{_text(c)}` 的 {stats_text}。")
        if row.get("status") != "ok":
            inference.append(f"{tag} 无法估计。"+_text(" ".join(row.get("warnings", []))))
            continue
        if cfg.get("kind") != "describe":
            methods.append(f"{tag} "+_metrics(cfg, path+"/config", "alpha seed bootstrap")+
                           "，"+_metrics(row, path, "confidence_level")+f"，多重校正采用 {cfg['adjust']}。")
        for item, base, name in [(row, path, tag)] + [
                (p, f"{path}/pairs/{j}", tag+" `"+_text(p["columns"])+"`") for j, p in enumerate(row.get("pairs", []))]:
            if "p_value" not in item:
                continue
            method = item["method"]
            recommended = item.get("recommended", method)
            route = (f"按前提筛查采用 {method}" if method == recommended
                     else f"筛查建议 {recommended}，本次指定 {method}，需说明依据")
            if method == "ols":
                route = "使用 OLS，残差正态性与 Breusch–Pagan 检验均为拟合后诊断"
            methods.append(f"{name} {_diagnostics(item, base)}。{route}。")
            if item.get("groups"):
                name += " 分组顺序为 `"+_text([g["label"] for g in item["groups"]])+"`"
            decision = "达到" if item.get("p_adjusted", item["p_value"]) <= cfg["alpha"] else "未达到"
            inference.append(f"{name} 的 {method} 结果{decision}设定的显著性阈值。"+_findings(item, base)+"。")
        for j, pair in enumerate(row.get("posthoc", [])):
            inference.append(f"{tag} 事后比较 `{_text(pair['groups'])}`（{pair['method']}）"+
                             _findings(pair, f"{path}/posthoc/{j}")+"。")
        for j, coef in enumerate(row.get("coefficients", [])):
            inference.append(f"{tag} `{_text(coef['term'] or '截距')}` 的 "+
                             _metrics(coef, f"{path}/coefficients/{j}", "beta se t p_value ci vif")+"。")
        if "influence" in row:
            points = row["influence"]["influential_rows"]
            limits.append(tag+" 杠杆值或 Cook’s D 提示需复核的行号为 "+
                          (_number(row["influence"], path+"/influence", "influential_rows") if points else "无")+"。")
        if row["warnings"]:
            limits.append(tag+" "+" ".join(_text(w) for w in row["warnings"]))
        if not row.get("sensitivity"):
            sensitivity.append(tag+(" 无需去重或排除异常行。" if cfg.get("sensitivity") else " 未启用敏感性分析。"))
        for key, alt in row.get("sensitivity", {}).items():
            base = path+"/sensitivity/"+key
            line = f"{tag} {key} 对照，"+_metrics(alt, base, "n_removed n_used p_value "+EFFECTS)
            if alt["status"] != "ok":
                line += "，剩余样本无法估计"
            elif "p_value" in alt and "p_value" in row:
                same = (alt["p_value"] <= cfg["alpha"]) == (row["p_value"] <= cfg["alpha"])
                line += "，原始 p 值相对阈值的判断"+("一致" if same else "改变")
            elif "pairs" in alt:
                for j, p in enumerate(alt["pairs"]):
                    line += "，"+_metrics(p, f"{base}/pairs/{j}", "r rho p_adjusted")
            else:
                for c, d in alt.get("descriptive", {}).items():
                    line += f"，`{_text(c)}` "+_metrics(d, base+"/descriptive/"+_pointer(c), "mean median")
            sensitivity.append(line+"。")
    limits.append("统计显著 ≠ 实际意义，均值 CI ≠ 个体预测区间。差值方向按列顺序或组别首次出现顺序，前者减后者。"
                  "相关性不能确立因果关系。请结合单位、实际意义阈值、缺失机制及抽样设计解读。")
    return "# 统计分析与结果解读 / Statistical analysis\n\n" + "\n\n".join(
        "## "+heading+"\n\n"+("\n\n".join(lines) or "本次无适用项目。") for heading, lines in sections.items())+"\n"


def _audit_module():
    if __package__:
        from . import verify_stats
    else:
        import verify_stats
    return verify_stats


def build_result(case, stats, report, out, extra_artifact=()):
    audit = _audit_module()
    dest = Path(out)
    paths = [stats, report, *extra_artifact]
    for path in [case, *paths]:
        distinct_paths(dest, path)
    contract = audit._load(case)
    record = audit._load(stats)
    if not all(Path(p).is_file() and Path(p).stat().st_size for p in paths):
        raise ValueError("Missing or empty artifact")
    for source in [record.get("source"), *(r.get("source") for r in record.get("analyses", []))]:
        distinct_paths(dest, source)
    supplied_id = record.get("case_id", contract["case_id"])
    if type(supplied_id) is not type(contract["case_id"]) or supplied_id != contract["case_id"]:
        raise ValueError("case_id mismatch in stats")
    audit.check_report(Path(report).read_text(encoding="utf-8-sig"), record)
    result = audit.assemble(contract, record, [str(p) for p in paths])
    content = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
    audit.check_contract(contract, result, dest.parent, pending=dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content+"\n", encoding="utf-8")
    return dict(ok=True, case_id=result["case_id"], status=record["status"], out=str(dest),
                artifacts=len(paths), warnings=len(record.get("warnings", [])))


def _execute(opts):
    kind = opts.pop("kind")
    if kind == "result":
        return build_result(**opts)
    output, draft = opts.pop("output", None), opts.pop("draft_out", None)
    source = opts.pop("source", None) or opts.pop("input", None)
    spec = opts.pop("spec", None)
    if kind in ("suite", "batch"):
        plan = _audit_module()._load(spec) if spec else {}
        result = run_suite(source, plan, **opts)
    else:
        if not source:
            raise ValueError("Missing source")
        result = run_file(source, kind=kind, **opts)
    distinct_paths(output, draft)
    for path in [spec, source, result.get("source"), *(a.get("source") for a in result.get("analyses", []))]:
        distinct_paths(output, draft, path)
    content = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
    if draft:
        Path(draft).parent.mkdir(parents=True, exist_ok=True)
        Path(draft).write_text(report_draft(result), encoding="utf-8")
    if output:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(content+"\n", encoding="utf-8")
        return dict(ok=result["status"] == "ok", status=result["status"], out=output, draft=draft,
                    analyses=len(result.get("analyses", [result])), warnings=result["warnings"][:10])
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="kind", required=True)
    p = sub.add_parser("result")
    p.add_argument("--case", default="/input/case.json")
    p.add_argument("--stats", required=True)
    p.add_argument("--report", required=True)
    p.add_argument("--extra-artifact", action="append", default=[])
    p.add_argument("--out", "--output", "-o", default="/app/output/result.json")
    for name in (*OPTIONS, *ALIASES, "compare", "suite", "batch"):
        p = sub.add_parser(name, argument_default=argparse.SUPPRESS)
        p.add_argument("source", nargs="?")
        p.add_argument("--source", "--input", dest="input")
        p.add_argument("--table")
        p.add_argument("--group", "--group-col", "--group_col")
        if name in ("suite", "batch"):
            p.add_argument("--spec")
            p.add_argument("--auto-profile", action="store_true")
        else:
            p.add_argument("--columns", nargs="+")
            p.add_argument("--value", "--value-col", "--value_col", "--target")
            p.add_argument("--predictors", nargs="+")
            p.add_argument("--id", "--analysis-id", "--analysis_id")
            p.add_argument("--method")
        p.add_argument("--adjust")
        p.add_argument("--alpha", "--sig-level", "--sig_level")
        p.add_argument("--seed")
        p.add_argument("--bootstrap")
        p.add_argument("--no-sensitivity", action="store_false", dest="sensitivity")
        p.add_argument("--output", "--out", "-o")
        p.add_argument("--draft-out")
    try:
        result = _execute(vars(cli.parse_args(argv)))
        print(json.dumps(result, allow_nan=False, separators=(",", ":")))
        return 0
    except Exception as exc:
        print(json.dumps(dict(ok=False, errors=[str(exc)], **_na(exc)), separators=(",", ":")))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
