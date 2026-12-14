"""Audit closed artifacts without importing the plotting script or Matplotlib.

CLI: python -B verify_figure.py --case /path/to/case.json [--output /app/output]
The case supplies case_id and output_contract. Supported contracts include
an offline JSON Schema subset, required_keys/required_files or a list of relative files.
Library callers may run verify_figure, verify_manifest and verify_result separately.
"""
import argparse
import hashlib
import json
import math
import re
import statistics
from itertools import combinations
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image, ImageDraw, ImageFont

if __package__:
    from .data_profiler import read_table
else:
    from data_profiler import read_table


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _json(path):
    def invalid(token):
        raise ValueError(f"Invalid JSON number {token}")
    return json.loads(Path(path).read_text("utf-8-sig"), parse_constant=invalid)



def _overlaps(boxes):
    """Sweep by left edge. Coordinates are physical points (top-left origin)."""
    active, pairs = [], []
    for text, box in sorted(boxes, key=lambda item: item[1][0]):
        x, y, right, bottom = box
        active = [(t, b) for t, b in active if b[2] >= x-.5]
        for other, b in active:
            dx = min(right, b[2])-x
            dy = min(bottom, b[3])-max(y, b[1])
            if min(dx, dy) < -.5:
                continue
            area = min((right-x)*(bottom-y), (b[2]-b[0])*(b[3]-b[1]))
            if area <= 0:
                continue
            fraction = max(dx, 0)*max(dy, 0)/area
            pairs.append(dict(texts=[other, text], boxes_pt=[[round(float(v), 2) for v in rect]
                                                           for rect in (b, box)],
                              kind="overlap" if fraction >= .2 else "close",
                              fraction=round(float(fraction), 3)))
        active.append((text, box))
    return sorted(pairs, key=lambda p: -p["fraction"])


def _live_boxes(fig):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.text import Text
    old = fig.canvas
    boxes = []
    try:
        canvas = FigureCanvasAgg(fig)
        canvas.draw()
        renderer = canvas.get_renderer()
        scale = 72/fig.dpi
        for artist in fig.findobj(Text):
            if not artist.get_visible() or not artist.get_text().strip():
                continue
            x, y, r, b = artist.get_window_extent(renderer).extents
            if r > x and b > y and r > 0 and x < fig.bbox.width and b > 0 and y < fig.bbox.height:
                boxes.append((artist.get_text(), (x*scale, (fig.bbox.height-b)*scale,
                                                   r*scale, (fig.bbox.height-y)*scale)))
    finally:
        fig.set_canvas(old)
    return boxes


def _svg_boxes(root, size):
    """Approximate SVG text boxes if no vector renderer is installed."""
    view = root.get("viewBox", "").replace(",", " ").split()
    factor = size[0]*72/25.4/float(view[2]) if view else .75
    boxes = []

    def walk(node, matrix, style):
        style = {**style, **node.attrib}
        for prop in node.get("style", "").split(";"):
            k, _, v = prop.partition(":")
            if v:
                style[k.strip()] = v.strip()
        if style.get("display") == "none" or style.get("visibility") == "hidden":
            return
        for name, args in re.findall(r"(\w+)\(([^)]*)\)", node.get("transform", "")):
            a = [float(v) for v in args.replace(",", " ").split()]
            m = np.eye(3)
            if name == "translate":
                m[0, 2], m[1, 2] = a[0], a[1] if len(a)>1 else 0
            elif name == "scale":
                m[0, 0], m[1, 1] = a[0], a[-1]
            elif name == "matrix":
                m[:2, :] = np.array(a).reshape(3, 2).T
            elif name == "rotate":
                c, s = math.cos(math.radians(a[0])), math.sin(math.radians(a[0]))
                m[:2, :2] = [[c, -s], [s, c]]
                if len(a) == 3:
                    m[:2, 2] = a[1:] - m[:2, :2] @ a[1:]
            matrix = matrix @ m
        if node.tag.rsplit("}", 1)[-1] == "text":
            def number(k, default):
                match = re.match(r"[-+.\d]+", style.get(k, ""))
                return float(match[0]) if match else default
            text = "".join(node.itertext()).strip()
            x, y, h = number("x", 0), number("y", 0), number("font-size", 12)
            w = h*sum(1 if ord(ch)>255 else .58 for ch in text)
            x -= w*{"middle": .5, "end": 1}.get(style.get("text-anchor"), 0)
            corners = np.array([[u, v, 1] for u in (x, x+w) for v in (y-.8*h, y+.2*h)])
            pts = (corners @ matrix.T)[:, :2]*factor
            if text:
                boxes.append((text, (*pts.min(0), *pts.max(0))))
        for child in node:
            walk(child, matrix, style)
    walk(root, np.eye(3), {})
    return boxes


def detect_text_collisions(fig_or_path):
    """Inspect an editable figure or a saved PDF/SVG, returning text pairs and bboxes."""
    if hasattr(fig_or_path, "canvas"):
        return _overlaps(_live_boxes(fig_or_path))
    return verify_figure(fig_or_path)["collisions"]


def _baseline(meta):
    for axis in [meta, *meta.get("axes", [])]:
        kind = str(axis.get("chart_type") or meta.get("chart_type", "")).lower()
        if kind not in ("bar", "barh", "barplot"):
            continue
        key = "xlim" if kind == "barh" or axis.get("orientation") == "horizontal" else "ylim"
        bounds = axis.get(key)
        if bounds is not None:
            _check(min(bounds) <= 0 <= max(bounds), "Bar chart truncates the zero baseline")
        if key+"_min" in axis:
            _check(float(axis[key+"_min"]) <= 0, "Bar chart truncates the zero baseline")


def audit_encoding(metadata=None, fig=None):
    """Raise for explicit baseline violations. Return editorial warnings."""
    meta, notes = metadata or {}, []
    _baseline(meta)
    if fig is not None:
        positions = []
        for ax in fig.axes:
            for c in ax.containers:
                if hasattr(c, "orientation") and hasattr(c, "datavalues"):
                    _baseline(dict(chart_type="bar", orientation=c.orientation,
                                   ylim=ax.get_ylim(), xlim=ax.get_xlim()))
            bounds = tuple(ax.get_position().bounds)
            if bounds in positions:
                notes.append("Overlaid axes: justify dual scales or use separate panels")
            positions.append(bounds)
    if meta:
        if not meta.get("missing_note") and not re.search(
                r"missing|excluded|缺失|剔除", meta.get("caption", ""), re.I):
            notes.append("Describe missing values and exclusions")
        for key in ("x", "y"):
            if meta.get("units", {}).get(key) in (None, "", "unspecified"):
                notes.append(f"Specify {key} units or declare dimensionless data")
        if not meta.get("n"):
            notes.append("Specify sample size n")
        if meta.get("error_bars") in (None, "", "unspecified"):
            notes.append("Specify uncertainty / error bars")
        styles = meta.get("styles", [])
        if any(a["panel"] == b["panel"] and a["rgb"] != b["rgb"] and
               all(a[k] == b[k] for k in ("marker", "linestyle"))
               for a, b in combinations(styles, 2)):
            notes.append("Add redundant markers or line styles for colorblind readers")
    return notes


def _render(path, required_dpi, boxes, notes):
    fmt = path.suffix.lower()
    if fmt == ".png":
        with Image.open(path) as im:
            _check(im.format == "PNG", "Expected PNG content")
            im.verify()
        with Image.open(path) as im:
            dpi = im.info.get("dpi", (0, 0))
            _check(min(dpi) >= required_dpi, f"PNG DPI {dpi} below {required_dpi}")
            size = [px * 25.4 / d for px, d in zip(im.size, dpi)]
            rgba = im.convert("RGBA")
            white = Image.new("RGB", im.size, "white")
            white.paste(rgba, mask=rgba.getchannel("A"))
            return white, size, dpi
    _check(fmt in (".pdf", ".svg"), "Unsupported figure format")
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz
        except ImportError:
            fitz = None
    data = path.read_bytes()
    if fmt == ".svg":
        from xml.etree import ElementTree
        root = ElementTree.fromstring(data)
        _check(root.tag.split("}")[-1] == "svg", "Expected SVG content")
        for node in root.iter():
            _baseline({k.removeprefix("data-").replace("-", "_"): v for k, v in node.attrib.items()
                       if k.replace("-", "_").endswith(("chart_type", "ylim_min", "xlim_min"))})
        # SVG user units are CSS pixels, whereas MuPDF treats px as points.
        size = []
        for key in ("width", "height"):
            match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(mm|cm|in|pt|px)?\s*", root.get(key, ""))
            _check(match, "Missing absolute SVG dimensions")
            unit = match[2] or "px"
            size.append(float(match[1]) * {"mm": 1, "cm": 10, "in": 25.4,
                                           "pt": 25.4/72, "px": 25.4/96}[unit])
    if fitz is None:
        notes.append("PyMuPDF unavailable: vector raster and clipping checks skipped")
        if fmt == ".svg":
            boxes.extend(_svg_boxes(root, size))
            _check(boxes or any(n.tag.split("}")[-1] in
                   {"path","image","line","polyline","polygon","circle","ellipse","rect"}
                   for n in root.iter()), "Blank SVG")
        else:
            _check(data.startswith(b"%PDF-") and b"%%EOF" in data[-1024:], "Damaged PDF")
            _check(not re.search(rb"/Subtype\s*/Type3\b", data), "PDF contains Type 3 fonts")
            match = re.search(rb"/MediaBox\s*\[([^]]+)\]", data)
            _check(match, "Cannot verify PDF size without PyMuPDF")
            x, y, right, top = map(float, match[1].split())
            size = [(right-x)*25.4/72, (top-y)*25.4/72]
        return None, size, None
    with fitz.open(stream=data, filetype=fmt[1:]) as doc:
        _check(len(doc) == 1 and not doc.needs_pass, "Expected one readable figure page")
        page = doc[0]
        for span in page.get_texttrace():
            text = "".join(chr(c[0]) for c in span["chars"] if c[0] >= 0)
            if text.strip() and span["opacity"] and span["type"] != 3:
                box = span["bbox"]
                boxes.append((text, tuple(v*size[i%2]*72/25.4/page.rect[i%2+2]
                                          for i, v in enumerate(box)) if fmt == ".svg" else box))
        if not boxes and fmt == ".svg":
            boxes.extend(_svg_boxes(root, size))
        if not boxes:
            notes.append("No searchable text layer. Inspect labels in the live figure")
        if fmt == ".pdf":
            _check(doc.is_pdf and not doc.is_repaired, "Damaged PDF")
            _check(not any(font[2].replace(" ", "") == "Type3" for font in page.get_fonts(full=True)),
                   "PDF contains Type 3 fonts")
            size = [page.rect.width * 25.4 / 72, page.rect.height * 25.4 / 72]
        _check(0 < min(size) and max(size) <= 1500, "Invalid page dimensions")
        scale = [mm * required_dpi / (25.4 * pt)
                 for mm, pt in zip(size, (page.rect.width, page.rect.height))]
        _check(math.prod(size) * (required_dpi/25.4)**2 <= 80_000_000, "Page exceeds raster budget")
        pixels = page.get_pixmap(matrix=fitz.Matrix(*scale), colorspace=fitz.csRGB, alpha=False)
        return Image.frombytes("RGB", (pixels.width, pixels.height), pixels.samples), size, None


def _grayscale(image, gray, styles):
    """Screen rendered color samples. Close gray levels require redundant encodings."""
    rgb = np.asarray(image)
    measured = []
    for style in styles:
        r, g, b = style["rgb"]
        mask = np.ones(gray.shape, dtype=bool)
        for channel, target in enumerate((r, g, b)):
            plane = rgb[:, :, channel]
            mask &= (plane >= max(0, target-3)) & (plane <= min(255, target+3))
        _check(mask.sum() >= 4, f"Series color {style['rgb']} missing from rendering")
        level = float(np.median(gray[mask]))
        _check(255 - level >= 32, f"Insufficient grayscale contrast on white ({level:g})")
        measured.append(level)
    for i, j in combinations(range(len(styles)), 2):
        a, b = styles[i], styles[j]
        if a["panel"] == b["panel"] and abs(measured[i] - measured[j]) < 18:
            _check(any(a[k] != b[k] for k in ("marker", "linestyle")),
                   f"Indistinguishable grayscale series {i} and {j}")
    return measured


def verify_figure(path, required_dpi=300, expected_size_mm=None, styles=(), tolerance_mm=0.25,
                  *, fig=None, metadata=None):
    """Return physical measurements or raise on a failed check."""
    path = Path(path)
    _check(required_dpi > 0 and math.isfinite(required_dpi), "Invalid required DPI")
    _check(path.stat().st_size, "Empty figure file")
    boxes = []
    notes = audit_encoding(metadata, fig)
    image, size, dpi = _render(path, required_dpi, boxes, notes)
    collisions = _overlaps(_live_boxes(fig) if fig is not None else boxes)
    if collisions:
        notes.append(f"Check {len(collisions)} overlapping or close text pairs")
    report = dict(file=path.name, size_mm=size, dpi=dpi, errors=[], warnings=notes,
                  collisions=collisions, grayscale=[])
    if expected_size_mm is not None:
        _check(len(expected_size_mm) == 2 and
               all(abs(a-b) <= tolerance_mm for a, b in zip(size, expected_size_mm)),
               f"Physical size {size} differs from {expected_size_mm} mm")
    if image is None:
        return report
    gray = np.asarray(image.convert("L"))
    _check(min(gray.shape) > 4 and np.count_nonzero(gray < 240) >= 16 and np.ptp(gray) >= 24,
           "Blank or nearly blank figure")
    _check(all(edge.min() >= 250 for edge in (gray[:2], gray[-2:], gray[:, :2], gray[:, -2:])),
           "Ink touches the outer 2px border")
    report["grayscale"] = _grayscale(image, gray, styles)
    return report


def _contains(text, token):
    # Avoid accepting 's' from 'seconds', 'm' from 'mm', or SD from RSD.
    return re.search(r"(?<![A-Za-z0-9])" + re.escape(token) + r"(?![A-Za-z0-9])", text)


def _caption(entry):
    caption, units, n = entry["caption"], entry["units"], entry["n"]
    _check(isinstance(caption, str) and caption.strip(), "Missing standalone caption")
    _check(type(n) is int and n > 0 and
           re.search(r"(?<![A-Za-z])n\s*[=:：]\s*" + str(n) + r"(?!\d|\.\d)", caption, re.I),
           "Missing or inconsistent caption n")
    for axis in ("x", "y"):
        unit = units.get(axis)
        _check(isinstance(unit, str) and unit.strip() and _contains(caption, unit),
               f"Missing {axis} unit in metadata or caption")
        if unit not in ("categorical", "unspecified"):
            _check(any(_contains(a[axis], unit) for a in entry["axes"]), f"Missing {axis} axis unit")
    error = entry["error_bars"]
    _check(isinstance(error, str) and error.strip() and _contains(caption.casefold(), error.casefold()),
           "Missing or inconsistent error bar definition")
    none = error.casefold().strip() in {"none", "no error bars", "无", "无误差线", "无误差棒"}
    _check(not (entry["has_error_bars"] and none), "Visible error bars declared absent")
    # Bind explicit descriptive claims to recorded anchors, allowing rounding
    # at the printed precision. Never infer statistics from bare numbers.
    names = {"mean":"mean", "median":"median", "iqr":"iqr", "std":"std", "sd":"std",
             "均值":"mean", "中位数":"median", "标准差":"std", "四分位距":"iqr"}
    pattern = (r"(?<![A-Za-z])("+"|".join(names)+r")\s*[=:：]\s*"
               r"([-+]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")
    for match in re.finditer(pattern, caption, re.I):
        stat = names[match[1].casefold()]
        candidates = [s for s in entry["series"] if s["summary"].get(stat) is not None]
        prefix = caption[:match.start()].rstrip(" :：,，")
        scoped = [s for s in candidates if any(
            re.search(r"(?<!\w)"+re.escape(str(v))+r"$", prefix)
            for v in [s["column"], *s.get("where", {}).values()])]
        value = float(match[2])
        mantissa, _, exponent = match[2].lower().partition("e")
        places = len(mantissa.partition(".")[2])-int(exponent or 0)
        if candidates:
            _check(any(math.isclose(float(s["summary"][stat]), value, abs_tol=.5*10.**-places,
                                    rel_tol=1e-12) for s in scoped or candidates),
                   f"Caption {stat} drift: {value}")


def _rows(frames, item):
    index = item.get("source_index", 0)
    _check(type(index) is int and 0 <= index < len(frames), "Invalid source_index")
    frame = frames[index]
    for key, value in item.get("where", {}).items():
        col = frame[key]
        frame = frame[col.isna() if value is None else col == value]
    for key in item.get("groups", []):
        frame = frame.loc[frame[key].notna()]
    for key in item.get("complete", []):
        numbers = pd.to_numeric(frame[key], errors="coerce")
        frame = frame.assign(**{key: numbers}).loc[np.isfinite(numbers)]
    return frame


def _recompute(entry):
    frames = []
    changed = []
    for spec in entry["sources"]:
        if "snapshot" in spec:
            data = spec["snapshot"]
            _check(hashlib.sha256(json.dumps(data, allow_nan=False).encode()).hexdigest()
                   == spec["sha256"], "Snapshot hash mismatch")
            frames.append(pd.DataFrame(data["rows"], columns=data["columns"]))
            continue
        opts = dict(spec)
        path, digest = Path(opts.pop("path")), opts.pop("sha256")
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            changed.append(path.name)
        frames.append(read_table(path, **opts))
    _check(frames and entry["series"], "Missing provenance or series anchors")
    sample = entry["sample"]
    frame = _rows(frames, sample)
    stat = sample.get("stat", "count")
    _check(stat in ("count", "nunique"), "Invalid sample statistic")
    if "column" in sample:
        values = frame[sample["column"]].dropna()
        n = len(set(values)) if stat == "nunique" else len(values)
    else:
        _check(stat == "count", "nunique requires a sample column")
        n = len(frame)
    _check(n == entry["n"], f"Source sample size drift: n={n}")
    for axis in entry.get("axes", []):
        if "sample" in axis:
            _check(len(_rows(frames, axis["sample"])) == axis["n"], "Panel sample size drift")
            _check(axis.get("excluded") == len(frames[0])-axis["n"], "Panel exclusion drift")
            for key in ("x", "y"):
                unit = axis["units"][key]
                _check(unit in ("categorical", "unspecified") or _contains(axis[key], unit),
                       f"Missing panel {key} axis unit")
    for item in entry["series"]:
        col = _rows(frames, item)[item["column"]].dropna()
        summary = item["summary"]
        _check(len(col) and isinstance(summary, dict) and summary, "Missing summary anchor or observations")
        values = col.tolist()
        # Independent arithmetic. Never use exporter aggregates as inputs.
        functions = {"count": len, "nunique": lambda x: len(set(x)),
                     "mean": statistics.fmean, "median": statistics.median, "sum": math.fsum,
                     "min": min, "max": max, "std": statistics.stdev,
                     "iqr": lambda x: float(np.diff(np.quantile(x, [.25, .75]))[0]),
                     "sem": lambda x: statistics.stdev(x) / math.sqrt(len(x))}
        anchors = [("Anchor", summary)]
        if "artist" in item:
            plotted = item.get("plotted", {})
            if "point" in item["artist"]:
                _check(set(plotted) == {item["artist"]["stat"]}, "Missing plotted point")
                anchors.append(("Plotted", plotted))
            else:
                raw = np.asarray(values, dtype="<f8").tobytes()
                _check(plotted.get("raw_sha256") == hashlib.sha256(raw).hexdigest(),
                       f"Plotted values differ from {item['column']}")
        for label, stats in anchors:
            for key, expected in stats.items():
                _check(key in functions, f"Unknown anchor {key}")
                if key == "std" and len(values)==1 and expected is None:
                    continue
                actual = functions[key](values)
                tolerance = 0 if key in ("count", "nunique", "min", "max") else 8 * math.ulp(actual)
                _check(type(expected) in (float, int) and math.isfinite(expected)
                       and math.isfinite(actual) and math.isclose(actual, expected,
                           rel_tol=1e-12 if tolerance else 0, abs_tol=tolerance),
                       f"{label} drift in {item['column']} {key}: {expected} vs {actual}")
    _check(not changed, f"Source bytes changed: {changed}")


def verify_manifest(manifest, required_dpi=300, *, contact_sheet=False):
    manifest = Path(manifest)
    entries = _json(manifest)["figures"]
    _check(entries, "No figures in manifest")
    reports = []
    for stem, entry in entries.items():
        notes = audit_encoding(entry)
        _check(Path(stem).name == stem and entry["files"], "Invalid stem or missing exports")
        _check(entry["size_mm"][0] in (85, 175), "Unexpected column width")
        _caption(entry)
        _recompute(entry)
        for fmt, record in entry["files"].items():
            _check(record["name"] == f"{stem}.{fmt}" and fmt in ("png", "pdf", "svg"),
                   "Invalid output file record")
            path = manifest.parent / record["name"]
            reports.append(verify_figure(path, max(required_dpi, entry["dpi"]),
                                         entry["size_mm"], entry["styles"]))
            reports[-1]["warnings"].extend(notes)
            _check(hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"],
                   f"Figure hash mismatch for {path.name}")
    if contact_sheet:
        _sheet([manifest.parent / r["file"] for r in reports], contact_sheet, manifest.parent)
    return reports



def create_contact_sheet(paths, output_path, columns=3):
    """Make a labeled overview, leaving the full-resolution figures intact."""
    paths = list(map(Path, paths))
    cols = min(columns, len(paths))
    sheet = Image.new("RGB", (480*cols, 380*math.ceil(len(paths)/cols)), "white")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("msyh.ttc", 16)
    except OSError:
        font = ImageFont.load_default(size=16)
    for i, path in enumerate(paths):
        left, top = i%cols*480, i//cols*380
        with Image.open(path) as raw:
            thumb = raw.convert("RGBA")
            thumb.thumbnail((460, 330), Image.Resampling.LANCZOS)
            sheet.paste(thumb, (left+(480-thumb.width)//2, top+10+(330-thumb.height)//2), thumb)
        draw.text((left+12, top+348), path.name, font=font, fill="#192b3a")
    target = Path(output_path)
    _check(target.resolve() not in [p.resolve() for p in paths], "Cannot overwrite input figure")
    sheet.save(target, format="PNG")
    return target


def _sheet(paths, option, root):
    pngs = [p for p in paths if p.suffix.lower() == ".png"]
    if len(pngs) >= 2:
        return create_contact_sheet(pngs, root/"figures_contact_sheet.png" if option is True else option)


def _schema(value, schema, where="result"):
    """Offline subset for artifact contracts. Reject unsupported rules and remote references."""
    types = dict(string=str, object=dict, array=list, boolean=bool, integer=int,
                 number=(float, int), null=type(None))
    allowed = {"type", "required", "properties", "additionalProperties", "enum", "const",
               "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems",
               "items", "pattern", "oneOf", "allOf", "anyOf", "uniqueItems"}
    annotations = {"title", "description", "examples", "default", "$schema", "$id"}
    if isinstance(schema, bool):
        _check(schema, f"output_contract forbids {where}")
        return
    _check(isinstance(schema, dict) and not set(schema)-allowed-annotations and
           (where != "result" or set(schema) & allowed), "Unsupported output_contract schema")
    message = f"output_contract violation at {where}"
    if "type" in schema:
        kinds = schema["type"]
        _check(any(isinstance(value, types[k]) and (type(value) is not bool or k=="boolean")
                   for k in ([kinds] if isinstance(kinds, str) else kinds)), message)
    if "enum" in schema:
        _check(value in schema["enum"], message)
    if "const" in schema:
        _check(value == schema["const"], message)
    if isinstance(value, dict):
        for key in schema.get("required", []):
            _check(key in value, f"{message}: missing {key}")
        for key, child in value.items():
            rule = schema.get("properties", {}).get(key, schema.get("additionalProperties", True))
            _schema(child, rule, where+"."+key)
    if isinstance(value, list):
        for i, child in enumerate(value):
            _schema(child, schema.get("items", True), f"{where}[{i}]")
        if schema.get("uniqueItems"):
            _check(len({json.dumps(x, sort_keys=True) for x in value}) == len(value), message)
    if isinstance(value, str) and "pattern" in schema:
        _check(re.search(schema["pattern"], value), message)
    if type(value) in (float, int, str, list):
        low, high, actual = (("minLength", "maxLength", len(value)) if isinstance(value, str)
                             else ("minItems", "maxItems", len(value)) if isinstance(value, list)
                             else ("minimum", "maximum", value))
        _check(schema.get(low, -math.inf) <= actual <= schema.get(high, math.inf), message)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            matches = 0
            for option in schema[key]:
                try:
                    _schema(value, option, where)
                    matches += 1
                except ValueError as exc:
                    if "Unsupported" in str(exc):
                        raise
            _check(matches == len(schema[key]) if key=="allOf" else
                   matches == 1 if key=="oneOf" else matches > 0, message)


def _artifact(root, name):
    _check(isinstance(name, str) and name, "Invalid required file")
    path = (root/name).resolve()
    _check(path.is_relative_to(root.resolve()) and path.is_file() and path.stat().st_size,
           f"Missing or invalid required file {name}")
    return path


def validate_result(case, result, path):
    json.dumps(result, allow_nan=False)
    _check(isinstance(result, dict) and case.get("case_id") and
           result.get("case_id") == case["case_id"], "case_id mismatch")
    contract = case["output_contract"]
    if "output_contract" in result:
        _check(result["output_contract"] == contract, "output_contract mismatch")
    if isinstance(contract, list):
        contract = {"required_files": contract}
    _check(isinstance(contract, dict) and contract, "Empty or unsupported output_contract")
    files = contract.get("required_files", contract.get("files", []))
    keys = contract.get("required_keys", [])
    _check(isinstance(keys, list) and isinstance(files, list), "Invalid contract keys/files")
    for key in keys:
        _check(key in result, f"Missing required result key {key}")
    for spec in files:
        name = spec["path"] if isinstance(spec, dict) else spec
        if (path.parent/name).resolve() != path.resolve():
            _artifact(path.parent, name)
    schema = contract.get("result_schema", {k: v for k, v in contract.items()
                                           if k not in ("required_files", "files", "required_keys")})
    if schema:
        _schema(result, schema)
    _check(files or keys or schema, "No enforceable output_contract")
    return result


def verify_result(case, result_path="/app/output/result.json"):
    """Read the expected case independently. Never derive it from the result."""
    path = Path(result_path)
    result = validate_result(case if isinstance(case, dict) else _json(case), _json(path), path)
    manifest = result.get("manifest_path") or result.get("manifest") or result.get("figure_manifest")
    caption = result.get("caption_path") or result.get("caption") or result.get("captions")
    if isinstance(manifest, str) and isinstance(caption, str):
        source = _artifact(path.parent, manifest)
        entries = _json(source)["figures"]
        body = _artifact(path.parent, caption).read_text("utf-8-sig")
        for entry in entries.values():
            _check(entry["caption"] in body, "Standalone caption differs from verified manifest")
        names = result.get("figure_paths", result.get("figures"))
        if isinstance(names, list) and all(isinstance(n, str) for n in names):
            _check({_artifact(path.parent, name) for name in names} ==
                   {_artifact(source.parent, f["name"]) for e in entries.values()
                    for f in e["files"].values()}, "Result figures differ from manifest")
        script = next((result[k] for k in ("script_path", "plot_script_path", "plot_script", "script")
                       if k in result), None)
        if isinstance(script, str):
            _artifact(path.parent, script)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path)
    parser.add_argument("--case", type=Path)
    parser.add_argument("--output", type=Path, default=Path("/app/output"))
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--figures", "--figure", type=Path, nargs="+", default=[])
    parser.add_argument("--contact-sheet", nargs="?", const=True)
    parser.add_argument("--required-dpi", type=float, default=300)
    args = parser.parse_args()
    reports, errors, notes = [], [], []
    summary = dict(errors=errors, warnings=notes)
    paths = args.paths + args.figures
    if args.case:
        try:
            result = verify_result(args.case, args.output/"result.json")
            summary["case_id"] = result["case_id"]
        except Exception as exc:
            errors.append(str(exc))
    try:
        if args.manifest or not paths:
            manifest = args.manifest or args.output/"figure_manifest.json"
            reports = verify_manifest(manifest, args.required_dpi)
            paths = [manifest.parent/r["file"] for r in reports] + paths
            extra = paths[len(reports):]
        else:
            extra = paths
        for path in extra:
            try:
                reports.append(verify_figure(path, args.required_dpi))
            except Exception as exc:
                errors.append(f"{path.name}: {exc}")
        if args.contact_sheet and not errors and paths:
            root = args.output if args.output.is_dir() else paths[0].parent
            sheet = _sheet(paths, args.contact_sheet, root)
            if sheet:
                summary["contact_sheet"] = str(sheet)
    except Exception as exc:
        errors.append(str(exc))
    for report in reports:
        notes.extend(f"{report['file']}: {w}" for w in report.pop("warnings"))
        report.pop("errors")
        if len(report["collisions"]) > 10:
            report["collisions"] = report["collisions"][:10]
    summary.update(ok=not errors, figures=reports)
    if errors:
        summary["error"] = errors[0]
    print(json.dumps(summary, separators=(",", ":"), allow_nan=False))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
