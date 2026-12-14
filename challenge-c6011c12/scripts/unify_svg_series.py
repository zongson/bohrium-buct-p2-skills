"""Unify a series without moving its scientific objects. Run with INPUT OUTPUT."""
import sys
sys.dont_write_bytecode = True

import json
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from inspect_series import (SVG, XLINK, SHAPES, TEXT, DEFS, PROPS, URL, arguments,
                            box, cascade, check_links, digest, inside, is_bg, is_edge,
                            key, local, number, parse_svg, png_info, role, svg_info, visible)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def flatten(obj):
    fields = {}
    for k, v in obj.items():
        name = key(k)
        if isinstance(v, dict):
            nested = flatten(v)
            fields.update(nested)
            fields.update({name+k: value for k, value in nested.items()})
        elif isinstance(v, list) and name in {"palette", "colors", "colorscheme", "themecolors"}:
            fields["palette"] = [c.strip() for c in v if isinstance(c, str) and c.strip()]
        elif isinstance(v, (int, float, str)):
            fields[name] = str(v).strip()
    return fields


def style_for(src):
    f = flatten(src.style)
    def pick(names, fallback):
        return next((f[n] for n in names.split() if f.get(n)), fallback)
    ref = {}
    if src.reference:
        try:
            root = parse_svg(src.reference.read_bytes())
        except (OSError, ET.ParseError, ValueError):
            if src.reference in src.svgs:
                raise
            src.warnings.append("Invalid reference SVG, using defaults")
            root = ET.Element("svg")
        for e, parents, own, st in cascade(root, src.warnings):
            if not visible((e, parents, own, st)):
                continue
            tag = local(e.tag)
            if tag in TEXT:
                ref.setdefault("family", st["font-family"])
                ref.setdefault("size", st["font-size"])
                ref.setdefault("text", st["fill"])
            elif is_bg(e, root):
                ref["bg"] = st["fill"]
            elif tag in SHAPES:
                edge = is_edge(e, st)
                if st["stroke"] != "none":
                    ref.setdefault("edge" if edge else "border", st["stroke"])
                    ref.setdefault("width", st["stroke-width"])
                if not edge and st["fill"] != "none" and not st["fill"].startswith("url("):
                    ref.setdefault("node", st["fill"])
            elif tag == "svg":
                ref.setdefault("bg", own.get("background-color", own.get("background", "transparent")))
    colors = f.get("palette", [])
    if not isinstance(colors, list):
        colors = []
    if not any(f.get(k) for k in ("font", "family", "fontfamily", "fontname", "typographyfamily")):
        src.warnings.append("font_family defaulted from reference or sans-serif")
    if not any(k in f for k in ("linewidth", "strokewidth", "strokewidthpx", "linewidthpx")):
        src.warnings.append("stroke_width defaulted from reference or policy")
    primary = pick("primary primarycolor main maincolor", colors[0] if colors else ref.get("border", ref.get("edge", "#245276")))
    border = pick("nodestroke nodeborder nodebordercolor bordercolor outline strokecolor stroke border", primary)
    width = pick("strokewidth strokewidthpx linewidth linewidthpx lineweight borderwidth nodestrokewidth", ref.get("width", "2"))
    if number(width) <= 0:
        src.warnings.append("Invalid stroke width, using 2")
        width = "2"
    style = {
        "font_family": pick("fontfamily fontname typographyfamily family font", ref.get("family", "sans-serif")),
        "font_size": pick("fontsize fontsizepx fontbasepx basefontsize basefontsizepx labelfontsize labelsize labelsizepx textsize typographysize size", ref.get("size", "16")),
        "title_size": pick("titlefontsize titlesize", ""),
        "font_weight": pick("fontweight typographyweight", ""),
        "background": pick("backgroundcolor backgroundfill background canvasbackground canvascolor canvas bg bgcolor", colors[4] if len(colors)>4 else ref.get("bg", "transparent")),
        "text_color": pick("textcolor fontcolor textfill labelcolor text label foreground ink", colors[3] if len(colors)>3 else ref.get("text", "#172536")),
        "node_fill": pick("nodefill nodesfill nodefillcolor nodebackground nodebg nodecolor boxfill fillcolor fill node surface secondary secondarycolor auxiliary light",
                         colors[1] if len(colors)>1 else ref.get("node", "#e7f2fa")),
        "node_stroke": border,
        "edge_color": pick("edgecolor edgestroke arrowcolor arrowstroke connectorcolor connectorstroke linecolor edge arrow connector line",
                           border if f or colors else ref.get("edge", border)),
        "stroke_width": width,
        "edge_width": pick("edgewidth edgestrokewidth arrowwidth connectorwidth", width),
        "accent": pick("accent accentcolor highlight", colors[2] if len(colors)>2 else primary),
    }
    defaults = {"font_size": "16", "title_size": "", "font_family": "sans-serif", "font_weight": "",
                "stroke_width": "2", "edge_width": "2", "background": "transparent"}
    for field, value in style.items():
        bad_size = field.endswith(("_width", "_size")) and value and (
            not re.fullmatch(r"\d*\.?\d+(?:px|pt|em|rem|%)?", value) or number(value) <= 0)
        if bad_size or re.search(r"[;{}]|url\s*\(", value, re.I):
            src.warnings.append("Invalid style value, defaulted "+field)
            style[field] = defaults.get(field, "#245276")
    return style


def normalizer(terms):
    if not terms:
        return lambda s: s
    def bounded(word):
        return (r"(?<![A-Za-z0-9_])" if word[0].isascii() and word[0].isalnum() else "") + re.escape(word) + (
            r"(?![A-Za-z0-9_])" if word[-1].isascii() and word[-1].isalnum() else "")
    pattern = re.compile("|".join(bounded(w) for w in sorted(terms, key=len, reverse=True)))
    def normalize(text):
        return pattern.sub(lambda m: terms[m.group()], text)
    normalize.pattern = pattern
    return normalize


def replace_terms(root, terms):
    if not terms:
        return
    norm = normalizer(terms)
    def fields(e):
        yield e, "text"
        for c in e:
            yield from fields(c)
            yield c, "tail"
    for label in root.iter():
        if local(label.tag) not in {"text", "title", "desc"}:
            continue
        slots = [(e, attr) for e, attr in fields(label) if getattr(e, attr)]
        parts = [getattr(e, attr) for e, attr in slots]
        joined = "".join(parts)
        for match in reversed(list(norm.pattern.finditer(joined))):
            start, end = match.span()
            pos = 0
            for i, part in enumerate(parts):
                nxt = pos+len(part)
                if pos < end and start < nxt:
                    parts[i] = part[:max(0, start-pos)] + (terms[match.group()] if pos <= start else "") + part[end-pos:]
                pos = nxt
        for (e, attr), val in zip(slots, parts):
            setattr(e, attr, val)


def svg_tag(name):
    return "{"+SVG+"}"+name


def paint(root, style, icon=False, warnings=None):
    """Materialize CSS so old selectors cannot override unified presentation attributes."""
    rows = list(cascade(root, warnings))
    has_bg = False
    for e, parents, own, st in rows:
        tag = local(e.tag)
        if tag == "style":
            parents[-1].remove(e)
            continue
        if tag == "svg" or not e.tag.startswith("{"):
            e.tag = svg_tag(tag)
        e.attrib.pop("style", None)
        for k in PROPS:
            e.attrib.pop(k, None)
        for k, value in own.items():
            if k not in PROPS:
                e.set(k, value)
        if tag == "stop":
            e.set("stop-color", style["accent"] if number(e.get("offset")) else style["node_fill"])
        if tag not in SHAPES | TEXT:
            continue
        marker = any(local(p.tag) == "marker" for p in parents)
        edge = is_edge(e, st) or marker
        accent = re.search("accent|highlight|emphasis|primary", role(e))
        fill = (style["text_color"] if tag in TEXT else style["edge_color"] if edge else
                style["accent"] if icon or accent else style["node_fill"])
        stroke = style["edge_color"] if edge else style["node_stroke"]
        if is_bg(e, root) and not icon and not any(local(p.tag) in DEFS for p in parents):
            fill = style["background"]
            has_bg = True
        elif st["fill"] in ("none", "transparent") or st["fill"].startswith("url("):
            fill = st["fill"]
        elif tag in {"line", "polyline"}:
            fill = "none"
        e.set("fill", fill)
        if st["stroke"] in ("none", "transparent") or number(st["stroke-width"]) == 0:
            e.set("stroke", "none")
        else:
            e.set("stroke", stroke)
            e.set("stroke-width", style["edge_width"] if edge else style["stroke_width"])
        if tag in TEXT:
            title = any("title" in role(p) for p in parents+[e])
            e.set("font-family", style["font_family"])
            e.set("font-size", (title and style["title_size"]) or style["font_size"])
            e.set("font-weight", style["font_weight"] or st["font-weight"])
    if not icon and not has_bg and style["background"] not in ("transparent", "none"):
        x, y, w, h = box(root)
        root.insert(0, ET.Element(svg_tag("rect"), {"data-role": "background", "x": str(x), "y": str(y),
                    "width": str(w) if w else "100%", "height": str(h) if h else "100%",
                    "fill": style["background"], "stroke": "none"}))


def asset_records(src):
    """Normalize keyed maps, record lists and the portable inline source format."""
    src.asset_errors.clear()
    raw = src.assets
    if isinstance(raw, dict):
        for name in ("assets", "icons", "mapping", "mappings", "assets_map", "asset_map"):
            if name in raw:
                raw = raw[name]
                break
    records = []
    def visit(obj, label="", filename=""):
        if label.endswith(".svg") and isinstance(obj, dict) and "source_svg" not in obj:
            obj = {"file": label, **obj}
            label = Path(label).stem
        if isinstance(obj, list):
            for item in obj:
                visit(item, label, filename)
            return
        if isinstance(obj, str):
            obj = {"file": obj}
        if not isinstance(obj, dict):
            return
        def get(*names):
            return next((obj[k] for k in names if obj.get(k)), "")
        path = get("file", "path", "svg_path", "asset_path", "icon_path", "src", "source", "svg_file",
                   "asset_file", "icon_file", "asset", "icon", "svg", "href", "filename")
        inline = obj.get("source_svg")
        if not inline and not isinstance(path, str):
            path = ""
        if not inline and not path:
            for k, v in obj.items():
                if k in {"version", "description", "schema_version", "notes"}:
                    continue
                if k.startswith(("series_", "series-")) and k.endswith((".svg", ".png")) and not isinstance(v, str):
                    visit(v, "", k)
                elif k.endswith(".svg") and isinstance(v, list):
                    visit({"file": k, "aliases": v}, Path(k).stem, filename)
                else:
                    visit(v, k, filename)
            return
        required = obj.get("required", True) is not False
        try:
            if not inline:
                base = src.map_path.parent if src.map_path else src.base
                p = inside(base, path)
                if not p.is_file():
                    p = inside(src.base, path)
                if not p.is_file() and Path(path).name == path:
                    options = [f for f in src.images if f.name == path]
                    if len(options) == 1:
                        p = inside(src.base, options[0])
                inline = p.read_text(encoding="utf-8-sig")
            check_links(parse_svg(inline))
        except (OSError, ValueError, ET.ParseError, TypeError) as exc:
            if str(exc).startswith("Path leaves directory"):
                raise
            message = f"Skipped asset {path or label}: {exc}"
            src.warnings.append(message)
            if required:
                src.asset_errors.append(message)
            return
        name = get("id", "key", "name", "asset_id", "icon_id", "concept") or label or Path(path).stem
        aliases = [name, label, Path(path).stem]
        for k in ("aliases", "labels", "label", "node", "node_id", "node_label", "target", "target_id", "targetId", "match", "selector", "placeholder", "term", "targets", "keywords", "use_for", "match_labels", "node_ids", "terms", "applies_to"):
            val = obj.get(k, [])
            aliases.extend(val if isinstance(val, list) else [val])
        records.append({"id": str(name), "required": required, "file": Path(path).name, "source_svg": inline,
                        "aliases": sorted({str(a) for a in aliases if a and isinstance(a, str)}),
                        "series": get("series", "figure", "diagram") or filename,
                        "sha256": digest(inline.encode())})
    visit(raw)
    if raw and not records:
        src.warnings.append("No usable SVG assets")
    return {"version": 1, "assets": records}


def icon_group(record, index, bounds, style):
    original = parse_svg(record["source_svg"])
    check_links(original)
    paint(original, style, icon=True)
    prefix = "seriesAsset%d_" % index
    for node in original.iter():
        if node.get("id"):
            node.set("id", prefix+node.get("id"))
        for k, val in node.items():
            if local(k) == "href":
                node.set(k, "#"+prefix+val[1:])
            elif URL.search(val):
                node.set(k, URL.sub(lambda m: m.group().replace("#", "#"+prefix), val))
    x, y, w, h = bounds
    a, b, iw, ih = box(original)
    if min(iw, ih, w, h) <= 0:
        return None
    scale = min(w/iw, h/ih)
    transform = "translate(%g %g) scale(%.10g) translate(%g %g)" % (
        x+(w-scale*iw)/2, y+(h-scale*ih)/2, scale, -a, -b)
    g = ET.Element(svg_tag("g"), {"data-series-icon": record["id"],
                   "data-source-sha256": record["sha256"], "transform": transform})
    for k in ("width", "height", "x", "y", "viewBox", "preserveAspectRatio", "version"):
        original.attrib.pop(k, None)
    original.tag = svg_tag("g")
    g.append(original)
    return g


def embed(root, records, filename, style, terms):
    rows = [r for r in cascade(root) if visible(r)]
    used = []
    occupied = set()
    norm = normalizer(terms)
    for record in records["assets"]:
        scope = record["series"]
        if isinstance(scope, str):
            scope = [scope] if scope else []
        if scope and not {"*", "all", filename, Path(filename).stem}.intersection(scope):
            continue
        aliases = {key(v) for a in record["aliases"] for v in (a, norm(a)) if key(v)}
        places, placeholders = [], []
        labels = []
        for e, parents, own, st in rows:
            tag = local(e.tag)
            if not parents or e in occupied:
                continue
            href = e.get("href", e.get(XLINK, ""))
            names = [e.get(k, "") for k in ("id", "data-asset", "data-icon", "data-asset-id",
                     "data-node", "data-label", "aria-label", "data-key", "data-name", "{http://www.inkscape.org/namespaces/inkscape}label")]
            names.extend(v for k, v in e.items() if local(k) == "label")
            names += e.get("class", "").split()
            names += [re.sub(r"^(icon|asset|node|placeholder)[-_ ]+", "", v, flags=re.I)
                      for v in names]
            if href:
                names.append(Path(href.split("#")[0]).stem or href.lstrip("#"))
            if tag == "text":
                label = key("".join(e.itertext()))
                if aliases.intersection(key(v) for v in names) or any(a == label or (len(a) >= 3 and a in label) for a in aliases):
                    labels.append((e, parents))
            elif tag in {"image", "use", "g", "rect", "circle", "ellipse"} and not is_bg(e, root):
                if aliases.intersection(key(v) for v in names):
                    (places if tag in {"image", "use"} else placeholders).append((e, parents))
        if not places:
            places = placeholders or labels
        for e, parents in places:
            parent = parents[-1]
            tag = local(e.tag)
            x, y = number(e.get("x")), number(e.get("y"))
            w, h = number(e.get("width"), 24), number(e.get("height"), 24)
            if tag == "text":
                size = number(style["font_size"], 16)
                w = h = size*1.25
                tx, ty = x, y
                x, y = max(0, x-w/2), y-size-h
                if y < 0:
                    y = ty+size*.3
                for shape in parent:
                    if local(shape.tag) != "rect" or is_bg(shape, root):
                        continue
                    left, top = number(shape.get("x")), number(shape.get("y"))
                    sw, sh = number(shape.get("width")), number(shape.get("height"))
                    if left <= tx <= left+sw and top <= ty <= top+sh:
                        above, below = ty-size-top, top+sh-ty-size*.3
                        w = h = min(w, sw*.6, max(above, below)*.85)
                        x = left+(sw-w)/2
                        y = top+(above-h)/2 if above >= below else top+sh-(below+h)/2
                        break
            elif tag == "g":
                parent = e
                x, y = number(e.get("data-x"), x), number(e.get("data-y"), y)
                shape = next((c for c in e if local(c.tag) == "rect"), None)
                if shape is not None:
                    sw, sh = number(shape.get("width")), number(shape.get("height"))
                    w = h = min(sw*.35, sh*.35)
                    x = number(shape.get("x")) + (sw-w)/2
                    y = number(shape.get("y")) + sh*.04
            elif tag in ("rect", "circle", "ellipse"):
                if tag != "rect":
                    w, h = 2*number(e.get("rx", e.get("r"))), 2*number(e.get("ry", e.get("r")))
                    x, y = number(e.get("cx"))-w/2, number(e.get("cy"))-h/2
                side = min(w*.35, h*.35)
                x, y, w, h = x+(w-side)/2, y+h*.04, side, side
            g = icon_group(record, len(used), (x, y, w, h), style)
            if g is None:
                continue
            if tag in {"image", "use"}:
                for k, v in e.items():
                    if local(k) not in {"href", "x", "y", "width", "height", "preserveAspectRatio", "transform"}:
                        g.set(k, v)
                if e.get("transform"):
                    g.set("transform", e.get("transform")+" "+g.get("transform"))
                g.tail = e.tail
                parent.insert(list(parent).index(e), g)
                parent.remove(e)
            else:
                if e.get("transform") and tag != "g":
                    g.set("transform", e.get("transform")+" "+g.get("transform"))
                if tag == "g":
                    parent.append(g)
                else:
                    parent.insert(list(parent).index(e)+1, g)
            occupied.add(e)
            used.append(record["id"])
    return used


def transform(path, style, records, terms, warnings=None):
    root = parse_svg(path.read_bytes())
    replace_terms(root, terms)
    paint(root, style, warnings=warnings)
    used = embed(root, records, path.name, style, terms)
    check_links(root)
    return root, used


def render(svg, target):
    """Use isolated renderers and only publish a validated PNG."""
    import importlib.util
    commands = []
    if importlib.util.find_spec("cairosvg"):
        commands.append(("cairosvg", [sys.executable, "-B", "-m", "cairosvg", str(svg), "-o"]))
    for name, args in [("rsvg-convert", [str(svg), "-o"]), ("resvg", [str(svg)]),
                       ("inkscape", [str(svg), "--export-type=png", "-o"])]:
        exe = shutil.which(name)
        if exe:
            commands.append((name, [exe]+args))
    issues = []
    if not commands:
        issues.append("CairoSVG, rsvg-convert, resvg and Inkscape unavailable")
    if importlib.util.find_spec("PyQt5"):
        qt = """
import sys
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QGuiApplication, QImage, QPainter
from PyQt5.QtSvg import QSvgRenderer
app = QGuiApplication(['preview','-platform','offscreen'])
renderer = QSvgRenderer(sys.argv[1])
size = renderer.defaultSize()
if not renderer.isValid() or size.width()*size.height()>50000000:
    sys.exit(1)
image = QImage(size, QImage.Format_ARGB32)
image.fill(Qt.transparent)
painter = QPainter(image)
renderer.render(painter)
painter.end()
sys.exit(0 if image.save(sys.argv[2]) else 1)
"""
        commands.append(("QtSvg", [sys.executable, "-B", "-c", qt, str(svg)]))
    with tempfile.TemporaryDirectory() as tmp:
        for name, cmd in commands:
            p = Path(tmp)/(name+".png")
            try:
                subprocess.run(cmd+[str(p)], capture_output=True, check=True, timeout=40)
                info = png_info(p)
                if info.get("blank"):
                    raise ValueError("Blank preview")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, target)
                if name == "QtSvg":
                    issues.append("Fallback QtSvg preview has limited SVG feature support")
                return name, info, issues
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                issues.append(name+" failed: "+type(exc).__name__)
    return None, None, issues+["No verified PNG preview"]


def prompt(style, labels):
    return ("Preserve all source panels, node counts, connector endpoints, orientation, numeric "
            "values, units and qualifiers. Use identical icons for each concept. Keep labels "
            "editable in a separate layer. No new scientific content. Style lock "
            + json.dumps(style, ensure_ascii=False) + ". Exact labels " + json.dumps(labels, ensure_ascii=False))


def required_files(contract):
    paths = []
    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            if value.get("required") is False:
                return
            for k, item in value.items():
                if k in {"path", "file", "filename", "name", "required_files", "files", "artifacts",
                         "outputs", "deliverables", "required_outputs", "required", "paths", "output_files"}:
                    visit(item)
                elif Path(k).suffix:
                    visit(k)
                elif isinstance(item, (dict, list)) or (isinstance(item, str) and Path(item).suffix.lower() in {".svg", ".png", ".json"}):
                    visit(item)
        elif isinstance(value, str) and re.fullmatch(r"[^\n*?{}]+\.[a-zA-Z0-9]{2,6}", value):
            paths.append(value.removeprefix("/app/output/"))
    visit(contract)
    return list(dict.fromkeys(paths))


def targets(src):
    required = required_files(src.contract)
    def select(path, suffix):
        names = [s for s in required if s.lower().endswith(suffix) and key(path.stem) in key(Path(s).stem)]
        return names[0] if len(names) == 1 else path.stem+suffix
    plan = {p.name: (select(p, ".svg"), select(p, ".png")) for p in src.svgs}
    paths = [name.casefold() for pair in plan.values() for name in pair]
    if len(set(paths)) != len(paths):
        raise ValueError("Ambiguous output filenames")
    return plan


def metrics(src, reports):
    """Compare corresponding labels and per-figure mean style levels."""
    from statistics import fmean, pvariance
    from itertools import combinations
    palettes, sizes, widths = [], [], []
    hits = total = kept = objects = 0
    norm = normalizer(src.terms)
    for p in src.svgs:
        before = svg_info(parse_svg(p.read_bytes()))
        after = reports.get(p.name, {})
        palettes.append(set(c.lower() for c in after.get("colors", [])))
        for field, values in (("font_sizes", sizes), ("stroke_widths", widths)):
            if after.get(field):
                values.append(fmean(number(v) for v in after[field]))
        a, b = before["node_count"], after.get("node_count", 0)
        kept += min(a, b)
        objects += max(a, b)
        if src.terms:
            for i, label in enumerate(before["labels"]):
                matches = list(norm.pattern.finditer(label))
                total += len(matches)
                actual = after.get("labels", [])
                if i < len(actual) and norm(label) == actual[i]:
                    hits += len(matches)
    overlaps = [len(a & b)/len(a | b) if a | b else 1.0 for a,b in combinations(palettes, 2)]
    return {"palette_overlap_ratio": fmean(overlaps) if overlaps else 1.0 if palettes else None,
            "font_size_variance": pvariance(sizes) if sizes else None,
            "stroke_width_variance": pvariance(widths) if widths else None,
            "node_conservation_ratio": kept/objects if objects else 1.0 if palettes else None,
            "terms_hit_rate": hits/total if total else 1.0 if palettes else None,
            "terms_hits": hits, "terms_total": total}


def unify(src, out):
    if not src.series:
        raise ValueError("No series found")
    style, records = style_for(src), asset_records(src)
    plans = targets(src)
    out = Path(out).resolve()
    if src.base.is_relative_to(out):
        raise ValueError("Separate output required")
    out.mkdir(parents=True, exist_ok=True)
    for name in [*required_files(src.contract), "result.json", "unified_style.json", "reusable_assets_map.json"]:
        inside(out, name)
    figures, issues, used, labels = [], list(dict.fromkeys(src.warnings)), set(), {}
    if src.case.get("case_id") is None:
        issues.append("No case_id supplied. Identity cannot be verified.")
    if not src.contract:
        issues.append("No output_contract supplied. Only the default file layout can be checked.")
    for p in src.svgs:
        root, icons = transform(p, style, records, src.terms, issues)
        svg, png = plans[p.name]
        path = inside(out, svg)
        path.parent.mkdir(parents=True, exist_ok=True)
        ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
        engine, preview, notes = render(path, inside(out, png))
        issues.extend(p.name+": "+msg for msg in notes)
        used.update(icons)
        info = svg_info(root)
        labels[p.name] = info["labels"]
        figures.append({"source": p.name, "svg": svg, "png": png if preview else None,
                        "renderer": engine, "preview": preview, "assets": icons, "summary": info})
    missing = sorted({a["id"] for a in records["assets"] if a.get("required", True)}-used)
    if missing:
        issues.append("Unmatched assets: "+", ".join(missing))
    raster = {p.name: png_info(p) for p in src.series if p.suffix.lower() == ".png"}
    if raster:
        issues.append("Raster inputs require visual review and separate image editing. No model was called.")
    write_json(out/"unified_style.json", style)
    write_json(out/"reusable_assets_map.json", records)
    return write_result(src, out, figures, issues, raster, style, labels)


def write_result(src, out, figures, issues, raster, style, labels):
    files = ["unified_style.json", "reusable_assets_map.json"] + [
        item[k] for item in figures for k in ("svg", "png") if item[k]]
    result = {"case_id": src.case.get("case_id"), "figures": figures, "files": files,
              "unified_style": files[0], "reusable_assets_map": files[1],
              "raster_inputs": raster, "limitations": issues, "resources": src.resources,
              "style_lock_prompt": prompt(style, labels), "output_contract": src.contract}
    result["metrics"] = metrics(src, {r["source"]: r["summary"] for r in figures})
    issues[:] = list(dict.fromkeys(issues))
    result["warnings"] = issues
    write_json(inside(out, "result.json"), result)
    return result


if __name__ == "__main__":
    inputs, destination = arguments(__doc__, output=True)
    print(json.dumps(unify(inputs, destination), separators=(",", ":")))
