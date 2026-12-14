"""Publication styling and provenance for arbitrary Matplotlib figures.

Call apply_publication_style('single' or 'double') before creating a figure.
Pass metadata=... to save_publication_figure or set fig.publication_metadata.
Example (the same units must appear in the visible axis labels)::

    dict(source="run.csv", n=4, units={"x":"s", "y":"mV"}, error_bars="SD",
         caption="Voltage (mV) versus time (s), n=4, bars show SD.",
         series=[dict(column="voltage", where={"group":"A"})])

Sources may also be dict(path=..., table=...) or a list of source specs.
Series use zero-based source_index and optional equality filters. Default n
counts all rows of source 0. Set sample={column, where, source_index, stat}
for a nonmissing count or a distinct count (stat='nunique'). Pass summary
per series to record independently computed statistics instead of defaults.
Optionally bind a series to plotted data with artist={"line":0} (all raw y
values in table order) or artist={"bar":0, "point":1, "stat":"mean"}.
Other choices are "scatter", panel=0, axis="x". Indices are zero-based.
"""
import argparse
import hashlib
import json
import math
import re
import warnings
from functools import lru_cache
from pathlib import Path

import matplotlib as mpl
import numpy as np
import pandas as pd
from matplotlib import font_manager
from matplotlib.collections import PathCollection, PolyCollection
from matplotlib.container import BarContainer, ErrorbarContainer
from matplotlib.ft2font import FT2Font

if __package__:
    from .data_profiler import read_table, select_rows
else:
    from data_profiler import read_table, select_rows

OKABE_ITO = ("#0072B2", "#D55E00", "#009E73", "#CC79A7",
             "#000000", "#E69F00", "#56B4E9", "#F0E442")
MARKERS = ("o", "s", "^", "D", "v", "P", "X", "*")
LINESTYLES = ("-", "--", "-.", ":", "--", "-", ":", "-.")
WIDTH_MM = {"single": 85, "double": 175}


def _fonts():
    installed = {f.name: f.fname for f in font_manager.fontManager.ttflist}
    families = []
    for candidates, glyphs in [
        (["Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei",
          "PingFang SC", "SimHei", "WenQuanYi Zen Hei", "SimSun"], "数据"),
        (["DejaVu Sans", "STIXGeneral", "Cambria Math"], "±μΩ∑")]:
        for name in candidates:
            if name in installed:
                font = FT2Font(installed[name])
                if all(font.get_char_index(ord(c)) for c in glyphs):
                    families.append(name)
                    break
    return list(dict.fromkeys(["DejaVu Sans", *families]))


def apply_publication_style(columns="single", height_mm=None):
    """Set rc defaults, returning the selected font family list."""
    columns = {1: "single", 2: "double"}.get(columns, columns)
    if columns not in WIDTH_MM:
        warnings.warn("Unknown column layout, using single column")
        columns = "single"
    width = WIDTH_MM[columns]
    height = height_mm if height_mm is not None else width * 0.72
    if not math.isfinite(height) or height <= 0:
        raise ValueError("Invalid figure height")
    fonts = _fonts()
    mpl.rcParams.update({
        "font.family": fonts, "mathtext.fontset": "dejavusans",
        "pdf.fonttype": 42, "ps.fonttype": 42, "svg.fonttype": "none",
        "axes.unicode_minus": False, "axes.spines.top": False, "axes.spines.right": False,
        "axes.prop_cycle": mpl.cycler(color=OKABE_ITO, marker=MARKERS, linestyle=LINESTYLES),
        "font.size": 8, "axes.titlesize": 9, "axes.labelsize": 8, "legend.fontsize": 7,
        "legend.frameon": False, "xtick.labelsize": 7, "ytick.labelsize": 7,
        "lines.linewidth": 1.25, "lines.markersize": 4, "axes.linewidth": 0.7,
        "figure.figsize": (width / 25.4, height / 25.4), "savefig.bbox": None,
        "savefig.dpi": 300, "savefig.transparent": False, "savefig.facecolor": "white",
    })
    return fonts



def _new_axis(ax, columns):
    if ax is not None:
        return ax.figure, ax
    import matplotlib.pyplot as plt
    apply_publication_style(columns)
    fig, ax = plt.subplots(layout="constrained")
    fig.get_layout_engine().set(w_pad=.08, h_pad=.08)
    return fig, ax


def _complete(data, fields, numeric):
    frame = data[list(dict.fromkeys(fields))].copy()
    for key in numeric:
        values = pd.to_numeric(frame[key], errors="coerce")
        frame[key] = values.where(np.isfinite(values))
    valid = frame.dropna()
    if len(frame) != len(valid):
        warnings.warn(f"Excluded {len(frame)-len(valid)} incomplete or nonfinite rows")
    if valid.empty:
        raise ValueError("No complete observations")
    return valid


def _groups(data, group, value, x, y, ax, columns, xlabel, ylabel):
    group, value = group or x, value or y
    df = _complete(data, [group, value], [value])
    groups = [(key, part[value].to_numpy(float))
              for key, part in df.groupby(group, sort=False, observed=True)]
    fig, ax = _new_axis(ax, columns)
    ax.set_xticks(range(len(groups)), [f"{k}\nn={len(v)}" for k, v in groups])
    ax.set(xlabel=xlabel or group, ylabel=ylabel or value, xlim=(-.55, len(groups)-.45))
    ax._plot_fields = dict(group=group, y=value)
    ax._group_artists = {}
    return fig, ax, groups


def _raw(ax, i, v, jitter, rng, offset=0):
    width = .12 if jitter is True else min(.42, abs(float(jitter)))
    return ax.scatter(i+offset+rng.uniform(-width, width, len(v)), v, s=12,
                      color=OKABE_ITO[i % 8], marker=MARKERS[i % 8],
                      linewidths=.35, edgecolors="#222222", zorder=3)


def plot_group_distribution(data, group=None, value=None, *, x=None, y=None, kind="box",
                            jitter=.12, seed=42, p_annotations=None, ax=None,
                            columns="single", xlabel=None, ylabel=None):
    """Plot all observations. p_annotations is [(group1, group2, supplied_p_or_label)]."""
    fig, ax, groups = _groups(data, group, value, x, y, ax, columns, xlabel, ylabel)
    ax._chart_type = "violin" if kind.startswith("violin") else "box"
    ax._jitter_seed = seed
    rng = np.random.default_rng(seed)
    for i, (key, v) in enumerate(groups):
        color = OKABE_ITO[i % 8]
        if ax._chart_type == "violin" and np.ptp(v):
            shape = ax.violinplot(v, [i], widths=.74, showextrema=False, showmedians=True)
            shape["bodies"][0].set_facecolor(color)
            shape["cmedians"].set_color("black")
        else:
            ax.boxplot(v, positions=[i], widths=.52, manage_ticks=False, showfliers=False,
                       patch_artist=True, boxprops={"facecolor": mpl.colors.to_rgba(color, .18)},
                       medianprops={"color": "black", "linewidth": 1.4})
        ax._group_artists[key] = _raw(ax, i, v, jitter, rng)
    if p_annotations:
        pos = {k: i for i, (k, _) in enumerate(groups)}
        lo, hi = ax.get_ylim()
        step = .13*(hi-lo)
        for a, b, label in p_annotations:
            left, right = pos[a], pos[b]
            ax.plot([left, left, right, right], [hi, hi+.2*step, hi+.2*step, hi],
                    color="black", marker="", linestyle="-", lw=.75, label="_nolegend_")
            ax.text((left+right)/2, hi+.24*step,
                    label if isinstance(label, str) else f"p={label:.3g}",
                    ha="center", va="bottom", fontsize=7)
            hi += step
        ax.set_ylim(lo, hi)
    return fig, ax


@lru_cache(maxsize=128)
def _student(df):
    """Return two-sided p(t) and the 95% critical value for Student's t."""
    try:
        from scipy.stats import t
        return lambda x: float(2*t.sf(abs(x), df)), float(t.ppf(.975, df))
    except ImportError:
        # Substitute t=sqrt(df)*tan(theta) in the t density. Integrate the
        # normalized cosine power on a bounded interval without SciPy.
        nodes, weights = np.polynomial.legendre.leggauss(80)
        limit = min(math.pi/2, 14/math.sqrt(df))

        def tail(a):
            if a >= limit:
                return 0.
            h = (limit-a)/2
            return h*float(weights @ (np.cos(a+h*(nodes+1))**(df-1)))

        total = tail(0)

        def prob(x):
            return tail(math.atan(abs(x)/math.sqrt(df)))/total
        low, high = 0., 13.
        for _ in range(48):
            mid = (low+high)/2
            if prob(mid) > .05:
                low = mid
            else:
                high = mid
        return prob, high


def plot_mean_ci(data, group=None, value=None, *, x=None, y=None, show_points=True,
                 jitter=.12, seed=42, ax=None, columns="single", xlabel=None, ylabel=None):
    """Independent rows, two-sided Student t intervals for each group mean."""
    fig, ax, groups = _groups(data, group, value, x, y, ax, columns, xlabel, ylabel)
    ax._chart_type, ax._error_definition = "mean_ci", "95% CI (Student t)"
    singleton = [key for key, v in groups if len(v) == 1]
    if singleton:
        ax._error_definition = ("95% CI (Student t) for n≥2 only" if len(singleton)<len(groups)
                                else "none")
    rng = np.random.default_rng(seed)
    if show_points:
        ax._jitter_seed = seed
    for i, (key, v) in enumerate(groups):
        if show_points:
            _raw(ax, i, v, jitter, rng, offset=-.16)
        half = None
        if len(v) > 1:
            half = _student(len(v)-1)[1]*np.std(v, ddof=1)/math.sqrt(len(v))
        else:
            warnings.warn(f"{key}: n=1, no estimable CI")
        # Keep the interval beside the jitter cloud, including singleton groups.
        center = i+.19 if show_points else i
        bars = ax.errorbar(center, np.mean(v), yerr=half, capsize=3, color="black",
                           marker=MARKERS[i % 8], mfc="white", ms=5, ls="none", zorder=4)
        ax._group_artists[key] = bars.lines[0]
    ax.set_title("Mean only (n=1)" if len(singleton) == len(groups)
                 else "Mean ± "+ax._error_definition, fontsize=8)
    return fig, ax


def plot_regression_band(data, x, y, *, ax=None, columns="single", xlabel=None, ylabel=None):
    """Simple OLS with pointwise t intervals for the fitted conditional mean."""
    df = _complete(data, [x, y], [x, y])
    u, v = df[x].to_numpy(float), df[y].to_numpy(float)
    n = len(u)
    if n < 3 or not np.ptp(u):
        raise ValueError("OLS band requires at least three observations and varying x")
    dx, dy = u-u.mean(), v-v.mean()
    ss = dx @ dx
    slope = (dx @ dy)/ss
    intercept = v.mean()-slope*u.mean()
    residual = dy-slope*dx
    sse = residual @ residual
    sigma = math.sqrt(sse/(n-2))
    prob, crit = _student(n-2)
    p = prob(slope*math.sqrt(ss)/sigma) if sigma else (0. if slope else None)
    r2 = 1-sse/(dy @ dy) if np.ptp(v) else None
    grid = np.linspace(u.min(), u.max(), 160)
    fitted = v.mean()+slope*(grid-u.mean())
    margin = crit*sigma*np.sqrt(1/n+(grid-u.mean())**2/ss)
    fig, ax = _new_axis(ax, columns)
    ax._chart_type, ax._plot_fields = "regression", dict(x=x, y=y)
    ax._error_definition = "95% CI (OLS mean response)"
    ax._observations = ax.scatter(u, v, s=13, marker="o", color=OKABE_ITO[0], zorder=3)
    ax.fill_between(grid, fitted-margin, fitted+margin, color=OKABE_ITO[1], alpha=.22)
    ax.plot(grid, fitted, color=OKABE_ITO[1], ls="-", marker="", lw=1.4)
    ax.set(xlabel=xlabel or x, ylabel=ylabel or y)
    ax.margins(y=.18)
    corner = .98 if slope >= 0 else .02
    stats = (f"slope={slope:.3g}, intercept={intercept:.3g}\n"
             f"R²={format(r2, '.3g') if r2 is not None else 'NA'}, "
             f"p={format(p, '.3g') if p is not None else 'NA'}, n={n}")
    ax.text(.02, corner, stats, ha="left", va="top" if slope >= 0 else "bottom",
            transform=ax.transAxes, fontsize=7)
    return fig, ax


def plot_correlation_heatmap(data, columns=None, *, method="pearson", ax=None,
                             width=None, annot=True):
    """Listwise complete rows so every displayed cell has the same n."""
    keys = list(data.select_dtypes("number") if columns is None else columns)
    df = _complete(data, keys, keys)
    matrix = df.corr(method=method).to_numpy()
    fig, ax = _new_axis(ax, width or ("double" if len(keys) > 6 else "single"))
    ax._plot_fields, ax._chart_type = dict(columns=keys), "correlation"
    ax._correlation_method = method
    cmap = mpl.colors.LinearSegmentedColormap.from_list(
        "blue_orange", ["#00518a", "#fafafa", "#a33900"]).with_extremes(bad="#dddddd")
    im = ax.imshow(matrix, vmin=-1, vmax=1, cmap=cmap, interpolation="nearest")
    ax.set_xticks(range(len(keys)), keys, rotation=45, ha="right", rotation_mode="anchor")
    ax.set_yticks(range(len(keys)), keys)
    ax.set(xlabel="Variable", ylabel="Variable")
    if annot:
        for (i, j), r in np.ndenumerate(matrix):
            ax.text(j, i, f"{r:.2f}" if np.isfinite(r) else "NA",
                    color="white" if abs(r) > .65 else "black",
                    ha="center", va="center", fontsize=7)
    fig.colorbar(im, ax=ax, label=f"{method.title()} correlation", shrink=.85,
                 ticks=[-1, -.5, 0, .5, 1])
    return fig, ax


def create_multipanel_figure(nrows=2, ncols=2, *, columns="double", height_mm=None,
                             shared_legend=False, labels=None):
    """Return a 2-D axes array. Supply (handles, labels) or True for a shared legend."""
    import matplotlib.pyplot as plt
    columns = {1: "single", 2: "double"}.get(columns, columns)
    apply_publication_style(columns, height_mm or max(60, nrows*WIDTH_MM.get(columns, 85)/ncols*.8))
    fig = plt.figure(layout="constrained")
    fig.get_layout_engine().set(w_pad=.09, h_pad=.09, wspace=.06, hspace=.08)
    gs = fig.add_gridspec(nrows, ncols)
    axes = np.empty((nrows, ncols), dtype=object)
    for i, index in enumerate(np.ndindex(axes.shape)):
        ax = axes[index] = fig.add_subplot(gs[index])
        name = labels[i] if labels else (chr(65+i) if i < 26 else str(i+1))
        ax.annotate(name, (0, 1), xycoords="axes fraction", xytext=(-5, 9),
                    textcoords="offset points", ha="right", va="bottom",
                    fontsize=10, fontweight="bold", annotation_clip=False)
    if shared_legend is True:
        fig._shared_legend = True
    elif shared_legend:
        fig.legend(*shared_legend, loc="outside lower center", ncols=ncols, borderaxespad=1)
    return fig, axes


def fit_layout_safely(fig, pad_mm=1.6, iterations=8):
    """Iterate measured margins without resizing the page or changing data limits."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    if getattr(fig, "_shared_legend", False) and not fig.legends:
        handles = {}
        for ax in fig.axes:
            for artist, label in zip(*ax.get_legend_handles_labels()):
                handles.setdefault(label, artist)
        if handles:
            fig.legend(list(handles.values()), list(handles), loc="outside lower center",
                       ncols=min(4, len(handles)), borderaxespad=1)
    old_canvas = fig.canvas
    try:
        canvas = FigureCanvasAgg(fig)
        pad = pad_mm / 25.4
        w, h = fig.get_size_inches()
        for attempt in range(iterations):
            canvas.draw()
            box = fig.get_tightbbox(canvas.get_renderer())
            if box is None:
                raise ValueError("No visible content")
            dl, dr, db, dt = np.maximum(0, [pad-box.x0, box.x1+pad-w,
                                           pad-box.y0, box.y1+pad-h])
            if max(dl, dr, db, dt) < 0.001:
                return fig
            engine = fig.get_layout_engine()
            if engine is not None and not engine.adjust_compatible:
                if fig.get_constrained_layout():
                    margin = pad + 0.01 * (attempt + 1)
                    engine.set(w_pad=margin, h_pad=margin)
                continue
            if fig.get_tight_layout():
                engine.set(pad=(pad + 0.01 * (attempt+1)) * 72 / mpl.rcParams["font.size"])
                continue
            p = fig.subplotpars
            left, right = p.left + dl/w, p.right - dr/w
            bottom, top = p.bottom + db/h, p.top - dt/h
            if left >= right or bottom >= top:
                break
            fig.subplots_adjust(left=left, right=right, bottom=bottom, top=top)
        raise ValueError("Content outside page margins. Wrap labels or reposition artists.")
    finally:
        fig.set_canvas(old_canvas)


def _artist_anchor(fig, spec):
    """Extract plotted coordinates, never the source column used for verification."""
    ax = fig.axes[spec.get("panel", 0)]
    axis = spec.get("axis", "y")
    if axis not in ("x", "y"):
        raise ValueError("Artist axis must be x or y")
    if "line" in spec:
        line = ax.lines[spec["line"]]
        data = line.get_ydata(orig=False) if axis == "y" else line.get_xdata(orig=False)
    elif "scatter" in spec:
        scatter = [c for c in ax.collections if isinstance(c, PathCollection)][spec["scatter"]]
        data = scatter.get_offsets()[:, int(axis == "y")]
    elif "bar" in spec:
        bars = [c for c in ax.containers if isinstance(c, BarContainer)][spec["bar"]]
        data = bars.datavalues
    else:
        raise ValueError("Expected line, scatter or bar artist")
    values = np.ma.asarray(data, dtype="<f8").filled(np.nan)
    if "point" in spec:
        return {spec["stat"]: float(values[spec["point"]])}
    finite = values[~np.isnan(values)]
    return {"raw_sha256": hashlib.sha256(finite.astype("<f8").tobytes()).hexdigest()}


def _records(meta, fig):
    sources = meta.get("sources", meta.get("source", []))
    if not isinstance(sources, list):
        sources = [sources]
    records, frames = [], []
    for source in sources:
        spec = dict(source) if isinstance(source, dict) else {"path": source}
        path = Path(spec.pop("path")).resolve(strict=True)
        frames.append(read_table(path, **spec))
        records.append(dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest(), **spec))
    series = []
    for item in meta.get("series", []):
        item = dict(item)
        if "artist" in item:
            item["plotted"] = _artist_anchor(fig, item["artist"])
        if "summary" not in item:
            frame = select_rows(frames[item.get("source_index", 0)], item.get("where"))
            values = frame[item["column"]].dropna()
            summary = {"count": int(values.size)}
            if values.size and values.dtype.kind in "iuf":
                summary.update({key: float(values.agg(key)) for key in ("min", "mean", "max")})
            else:
                summary["nunique"] = int(values.nunique())
            item["summary"] = summary
        series.append(item)
    return records, series


def _visuals(fig):
    """Capture actual artist encodings even if the caller overrode the style."""
    styles, axes = [], []
    for i, ax in enumerate(fig.axes):
        if not ax.get_visible():
            continue
        axis = dict(x=ax.get_xlabel(), y=ax.get_ylabel(), title=ax.get_title(),
                    xlim=list(ax.get_xlim()), ylim=list(ax.get_ylim()),
                    chart_type=getattr(ax, "_chart_type", ""), panel=i)
        if hasattr(ax, "_jitter_seed"):
            axis["jitter_seed"] = ax._jitter_seed
        if hasattr(ax, "_correlation_method"):
            axis["method"] = ax._correlation_method
            axis["palette"] = [mpl.colors.to_hex(ax.images[0].cmap(i)) for i in (0., .5, 1.)]
            axis["color_range"] = list(ax.images[0].get_clim())
        axes.append(axis)
        def add(color, marker="", line="", alpha=None):
            r, g, b, a = mpl.colors.to_rgba(color, alpha)
            if a:
                rgb = [round(255 * (a * c + 1 - a)) for c in (r, g, b)]
                styles.append(dict(panel=i, rgb=rgb, marker=str(marker), linestyle=str(line)))
        for line in ax.lines:
            if axis["chart_type"] in ("box", "violin"):
                continue
            # Caps, whiskers and medians are components of a single statistical mark.
            if line.get_label() == "_nolegend_" and not any(
                    isinstance(c, ErrorbarContainer) and c.lines[0] is line for c in ax.containers):
                continue
            if line.get_visible() and len(line.get_xdata()) and line.get_marker() not in ("_", "|"):
                add(line.get_color(), line.get_marker(), line.get_linestyle(), line.get_alpha())
        for container in ax.containers:
            if isinstance(container, BarContainer) and container.patches:
                axis.update(chart_type="bar", orientation=container.orientation)
                bounds = ax.get_ylim() if container.orientation == "vertical" else ax.get_xlim()
                if not min(bounds) <= 0 <= max(bounds):
                    raise ValueError("Bar chart must include the zero baseline")
                bar = container.patches[0]
                add(bar.get_facecolor(), bar.get_hatch() or "")
        for collection in ax.collections:
            if not collection.get_visible() or len(collection.get_facecolors()) != 1:
                continue
            if isinstance(collection, PathCollection) and collection.get_paths():
                shape = hashlib.sha256(collection.get_paths()[0].vertices.tobytes()).hexdigest()
                add(collection.get_facecolors()[0], shape)
            elif isinstance(collection, PolyCollection) and not axis["chart_type"] and (
                    not ax.lines or not collection.get_label().startswith("_")):
                add(collection.get_facecolors()[0], collection.get_hatch() or "")
    has_errors = any(isinstance(c, ErrorbarContainer) and (c.has_xerr or c.has_yerr)
                     for ax in fig.axes for c in ax.containers)
    return dict(axes=axes, styles=styles, has_error_bars=has_errors)


def _export(fig, out_stem, formats, dpi):
    stem = Path(out_stem)
    formats = [ext.lower().lstrip(".") for ext in formats]
    if not formats or set(formats) - {"png", "svg", "pdf"} or not math.isfinite(dpi) or dpi <= 0:
        raise ValueError("Expected PNG/PDF/SVG formats and positive dpi")
    width = round(fig.get_figwidth() * 25.4, 6)
    if width not in WIDTH_MM.values():
        width = min(WIDTH_MM.values(), key=lambda w: abs(w-width))
    fig.set_figwidth(width / 25.4)
    fit_layout_safely(fig)
    visuals = _visuals(fig)
    stem.parent.mkdir(parents=True, exist_ok=True)
    paths = []
    with mpl.rc_context({"savefig.bbox": None, "pdf.fonttype": 42}):
        for fmt in formats:
            path = stem.parent / f"{stem.name}.{fmt}"
            # PNG stores integral pixels/metre. Round upward to satisfy a strict DPI floor.
            ppm_dpi = math.ceil(dpi / 0.0254) * 0.0254
            options = {"pil_kwargs": {"dpi": (ppm_dpi, ppm_dpi)}} if fmt == "png" else {}
            fig.savefig(path, format=fmt, dpi=dpi, facecolor="white", transparent=False, **options)
            paths.append(path)
    return paths, visuals


def _write_entry(fig, paths, dpi, entry):
    from PIL import Image
    paths = [Path(p).resolve(strict=True) for p in paths]
    stem, root = paths[0].stem, paths[0].parent
    manifest = root / "figure_manifest.json"
    records = {}
    for path in paths:
        ext = path.suffix[1:].lower()
        if path.parent != root or path.stem != stem or ext not in ("pdf", "svg", "png"):
            raise ValueError("Use one export stem and directory per figure")
        info = dict(name=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        if ext == "png":
            with Image.open(path) as im:
                info.update(pixels=list(im.size), dpi=im.info.get("dpi"))
                if info["dpi"]:
                    dpi = math.floor(min(info["dpi"])+.001)
        records[ext] = info
    colors = [mpl.colors.to_hex(np.array(s["rgb"])/255) for s in entry["styles"]]
    colors.extend(c for a in entry["axes"] for c in a.get("palette", []))
    entry.update(palette=list(dict.fromkeys(colors)), dpi=dpi, files=records,
                 size_mm=[round(float(v)*25.4, 6) for v in fig.get_size_inches()])
    index = json.loads(manifest.read_text("utf-8")) if manifest.exists() else {"figures": {}}
    index["figures"][stem] = entry
    manifest.write_text(json.dumps(index, ensure_ascii=False, indent=2, allow_nan=False) + "\n", "utf-8")
    return manifest


def save_publication_figure(fig, out_stem, formats=("png", "pdf"), dpi=300, *, metadata=None):
    """Write formats and update the manifest. Drafts without metadata need auto_manifest."""
    meta = dict(getattr(fig, "publication_metadata", {}) if metadata is None else metadata)
    sources, series = _records(meta, fig)
    paths, visuals = _export(fig, out_stem, formats, dpi)
    n = meta.get("n")
    entry = dict(sources=sources, series=series, n=n.get("total") if isinstance(n, dict) else n,
                 sample=meta.get("sample", {}), units=meta.get("units", {}),
                 error_bars=meta.get("error_bars", ""), caption=meta.get("caption", ""), **visuals)
    for key in ("chart_type", "ylim_min", "ylim", "xlim", "orientation", "missing_note"):
        if key in meta:
            entry[key] = meta[key]
    return _write_entry(fig, paths, dpi, entry)


def _snapshot(frame):
    """JSON snapshot for a DataFrame without a durable path. Preserve float precision."""
    content = dict(columns=list(frame.columns), rows=[
        [None if pd.isna(v) or (isinstance(v, float) and not math.isfinite(v)) else
         v.item() if isinstance(v, np.generic) else v for v in row]
        for row in frame.itertuples(index=False, name=None)])
    raw = json.dumps(content, default=str, allow_nan=False)
    return dict(snapshot=json.loads(raw), sha256=hashlib.sha256(raw.encode()).hexdigest())


def _mapping(fields, frame):
    roles = dict(fields or {})
    y = roles.get("y", roles.get("value"))
    group = roles.get("group", roles.get("category"))
    x = roles.get("x")
    if x and not group and not pd.api.types.is_numeric_dtype(frame[x]):
        group, x = x, None
    numeric = roles.get("columns") or ([k for k in (x, y) if k and k != group]
                                        if y else list(frame.select_dtypes("number")))
    numeric = list(dict.fromkeys(k for k in numeric if k != group))
    if not numeric:
        raise ValueError("Specify a numeric value column")
    return group, numeric


def _anchors(ax, panel, frame, fields):
    group, numeric = _mapping(fields, frame)
    valid = _complete(frame, ([group] if group else [])+numeric, numeric)
    sample = dict(complete=numeric, groups=[group] if group else [])
    groups = valid.groupby(group, sort=False, observed=True) if group else [(None, valid)]
    items = []
    for key, part in groups:
        for index, column in enumerate(numeric):
            v = part[column].to_numpy(float)
            q1, median, q3 = np.percentile(v, [25, 50, 75])
            stats = dict(count=len(v), mean=math.fsum(v)/len(v), median=median,
                         iqr=q3-q1, min=float(min(v)), max=float(max(v)),
                         std=float(np.std(v, ddof=1)) if len(v)>1 else None)
            item = dict(panel=panel, column=column, summary=stats, **sample)
            if group:
                item["where"] = {group: key.item() if isinstance(key, np.generic) else key}
            artist = getattr(ax, "_group_artists", {}).get(key, getattr(ax, "_observations", None))
            if isinstance(artist, PathCollection):
                points = [c for c in ax.collections if isinstance(c, PathCollection)]
                item["artist"] = dict(panel=panel, scatter=points.index(artist),
                                      axis="y" if group or index else "x")
            elif artist is not None:
                item["artist"] = dict(panel=panel, line=list(ax.lines).index(artist),
                                      point=0, stat="mean")
            if "artist" in item:
                item["plotted"] = _artist_anchor(ax.figure, item["artist"])
            items.append(item)
    return sample, len(valid), items


def _unit(label):
    match = re.search(r"[\[(（]([^\[\]()（）]+)[\])）]\s*$", label)
    return match[1].strip() if match else "unspecified"


def auto_manifest(fig, df_or_sources, fields=None, files=None, *, table=None, source_path=None,
                  field_mapping=None, x=None, y=None, group=None, value=None, units=None,
                  error_bars=None, caption=None, output_paths=None, out_stem=None,
                  dpi=300, formats=("png", "pdf"), chart_type=None, missing_note=None):
    """Write and return figure_manifest.json. Pass saved files or out_stem for export.

    Use fields={'group':'batch','y':'signal'} or x=..., y=... for custom axes.
    Templates infer roles. A bare DataFrame embeds only the mapped columns as a
    snapshot. Supply source_path for independent recovery from the original table.
    """
    source = source_path if source_path is not None else df_or_sources
    if isinstance(source, pd.DataFrame):
        frame = source.copy()
        frame.columns = frame.columns.map(str)
        record = None
    else:
        spec = dict(source) if isinstance(source, dict) else dict(path=source)
        if table is not None:
            spec["table"] = table
        path = Path(spec.pop("path")).resolve(strict=True)
        frame = read_table(path, **spec)
        record = dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest(), **spec)

    mapping = fields or field_mapping or {k: v for k, v in
        (("x", x), ("y", y or value), ("group", group)) if v is not None}
    panels = [(i, a) for i, a in enumerate(fig.axes) if a.get_visible()
              and a.get_label() != "<colorbar>"]
    series, samples, notes = [], [], []
    for i, ax in panels:
        roles = mapping or getattr(ax, "_plot_fields", {})
        sample, count, items = _anchors(ax, i, frame, roles)
        samples.append((sample, count))
        series.extend(items)
        notes.append(f"panel {i+1}: {len(frame)-count} missing/nonfinite rows excluded")
    sample, n = samples[0] if all(s == samples[0] for s in samples) else ({}, len(frame))
    if record is None:
        keys = list(dict.fromkeys(k for item in series for k in item["groups"]+item["complete"]))
        record = _snapshot(frame[keys])
    paths = files or output_paths
    if paths is None:
        if out_stem is None:
            raise ValueError("Provide saved files or out_stem")
        paths, visual = _export(fig, out_stem, formats, dpi)
    else:
        if isinstance(paths, (str, Path)):
            paths = [paths]
        visual = _visuals(fig)
    for (i, ax), (selection, count) in zip(panels, samples):
        axis = next(a for a in visual["axes"] if a["panel"] == i)
        axis.update(n=count, sample=selection, excluded=len(frame)-count,
                    units={k: _unit(axis[k]) for k in ("x", "y")})
        if selection["groups"]:
            axis["units"]["x"] = "categorical"
        if axis["chart_type"] == "correlation":
            axis["units"].update(x="categorical", y="categorical")
    first = visual["axes"][0]
    auto_units = first["units"]
    auto_units.update(units or {})
    definitions = list(dict.fromkeys(a._error_definition for _, a in panels
                                      if hasattr(a, "_error_definition")))
    definition = error_bars or (" / ".join(definitions) if definitions else
                                "unspecified" if visual["has_error_bars"] else "none")
    note = missing_note or ". ".join(notes)
    text = caption or f"{first['y']} by {first['x']}."
    if not re.search(r"\bn\s*[:=：]", text, re.I):
        text += f" n={n}."
    for k, unit in auto_units.items():
        if not re.search(r"(?<![A-Za-z0-9])"+re.escape(unit)+r"(?![A-Za-z0-9])", text):
            text += f" {k} ({unit})."
    if definition.casefold() not in text.casefold():
        text += f" Uncertainty: {definition}."
    if first["chart_type"] == "correlation":
        text += f" {first['method'].title()} correlation, complete observations."
    if len(panels) > 1:
        text += " " + " ".join(f"Panel {a['panel']+1}: {a['y']} by {a['x']} (n={a['n']})."
                               for a in visual["axes"] if "sample" in a)
    text += f" {note}."
    entry = dict(sources=[record], n=n, sample=sample, series=series, units=auto_units,
                 error_bars=definition, missing_note=note, caption=text,
                 chart_type=chart_type or first["chart_type"], **visual)
    return _write_entry(fig, paths, dpi, entry)


def build_result_json(case="/input/case.json", output_dir="/app/output", *, figures=None,
                      script=None, caption=None, manifest="figure_manifest.json",
                      extra=None, **fields):
    """Assemble and validate the on-disk contract before replacing result.json.

    caption and script are artifact paths. Omit caption to export the verified
    manifest captions to captions.md. Use extra for case-specific findings.
    """
    if __package__:
        from .verify_figure import _artifact, _json, validate_result, verify_manifest
    else:
        from verify_figure import _artifact, _json, validate_result, verify_manifest
    case = case if isinstance(case, dict) else _json(case)
    root = Path(output_dir).resolve()
    target = root/"result.json"
    contract = case["output_contract"]
    spec = contract if isinstance(contract, dict) else {}
    schema = spec.get("result_schema", spec)
    fields = {**(extra or {}), **fields}
    if "case_id" in fields and fields.pop("case_id") != case["case_id"]:
        raise ValueError("case_id mismatch")
    def relative(name):
        return _artifact(root, str(name)).relative_to(root).as_posix()
    manifest = relative(fields.pop("manifest_path", manifest))
    reports = verify_manifest(root/manifest)
    entries = _json(root/manifest)["figures"]
    outputs = [relative((root/manifest).parent/r["file"]) for r in reports]
    figures = fields.pop("figure_paths", figures) or outputs
    if isinstance(figures, (str, Path)):
        figures = [figures]
    figures = [relative(p) for p in figures]
    if set(figures) != set(outputs):
        raise ValueError("Figure paths disagree with audited manifest")
    script = fields.pop("script_path", fields.pop("plot_script_path", fields.pop("plot_script", script)))
    if script is None:
        candidates = sorted(root.glob("*.py"))
        if len(candidates) != 1:
            raise ValueError("Provide the plotting script path")
        script = candidates[0]
    script = relative(script)
    caption = fields.pop("caption_path", caption)
    json.dumps(fields, allow_nan=False)
    if caption is None:
        caption = root/"captions.md"
        text = "\n\n".join(f"## {stem}\n\n{e['caption']}" for stem, e in entries.items())+"\n"
        if not caption.exists():
            caption.write_text(text, encoding="utf-8")
    caption = relative(caption)
    body = (root/caption).read_text("utf-8-sig")
    for e in entries.values():
        if e["caption"] not in body:
            raise ValueError("Standalone caption differs from verified manifest")
    notes = sorted({w for r in reports for w in r["warnings"]})
    values = dict(case_id=case["case_id"], figures=figures, script=script,
                  caption=caption, manifest=manifest, status="ok", compliant=True,
                  warnings=notes, samples={k: dict(n=e["n"], missing=e.get("missing_note"))
                                          for k, e in entries.items()})
    aliases = dict(figure_paths=figures, plot_script=script, script_path=script,
                   plot_script_path=script, caption_path=caption, captions=caption,
                   manifest_path=manifest, figure_manifest=manifest,
                   compliance_status="pass", output_contract=contract)
    wanted = set(spec.get("required_keys", [])) | set(schema.get("required", []))
    props = schema.get("properties", {})
    values.update({k: v for k, v in aliases.items() if k in wanted or k in props})
    if schema.get("additionalProperties") is False:
        values = {k: v for k, v in values.items() if k in props or k=="case_id"}
    protected = {**values, **aliases}
    for k in fields.keys() & protected.keys() - {"status"}:
        if fields[k] != protected[k]:
            raise ValueError(f"Cannot override verified field {k}")
    values.update(fields)
    validate_result(case, values, target)
    target.write_text(json.dumps(values, ensure_ascii=False, allow_nan=False, indent=2)+"\n", "utf-8")
    return target


def main():
    parser = argparse.ArgumentParser(description="Build a checked result.json from exported figures")
    parser.add_argument("command", choices=["result", "build-result", "build-result-json"])
    parser.add_argument("--case", default="/input/case.json")
    parser.add_argument("--output", "--output-dir", default="/app/output")
    parser.add_argument("--figures", nargs="+")
    parser.add_argument("--script", "--plot-script")
    parser.add_argument("--caption", "--caption-path")
    parser.add_argument("--manifest", default="figure_manifest.json")
    parser.add_argument("--extra", help="JSON object of case-specific result fields")
    args = parser.parse_args()
    try:
        path = build_result_json(args.case, args.output, figures=args.figures, script=args.script,
                                 caption=args.caption, manifest=args.manifest,
                                 extra=json.loads(args.extra or "{}"))
        print(json.dumps(dict(ok=True, result=str(path)), separators=(",", ":")))
    except Exception as exc:
        print(json.dumps(dict(ok=False, errors=[str(exc)]), separators=(",", ":")))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
