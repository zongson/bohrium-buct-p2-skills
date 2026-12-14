"""Read-only inventory of an SVG/PNG series. JSON goes to stdout."""
import argparse
import csv
import hashlib
import json
import math
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from pathlib import Path

SVG = "http://www.w3.org/2000/svg"
XLINK = "{http://www.w3.org/1999/xlink}href"
ET.register_namespace("", SVG)
ET.register_namespace("xlink", XLINK[1:].split("}")[0])
SHAPES = {"rect", "circle", "ellipse", "polygon", "path", "line", "polyline", "use"}
TEXT = {"text", "tspan", "textPath"}
DEFS = {"defs", "symbol", "marker", "pattern", "mask", "clipPath"}
PROPS = {"fill", "stroke", "color", "stroke-width", "font-family", "font-size",
         "font-weight", "stop-color", "flood-color", "background", "background-color"}
DEFAULTS = {"fill": "black", "stroke": "none", "color": "black", "stroke-width": "1",
            "font-family": "serif", "font-size": "16", "font-weight": "normal"}
NUM = r"[-+]?(?:\d*\.?\d+)(?:[eE][-+]?\d+)?"
URL = re.compile(r"""url\s*\(\s*['"]?([^'")\s]+)""", re.I)


def local(value):
    return value.rsplit("}", 1)[-1]


def number(value, default=0.0):
    m = re.match(NUM, str(value))
    return float(m.group()) if m else default


def read_json(path, default=None):
    if path and path.is_file():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return default


def digest(data):
    return hashlib.sha256(data).hexdigest()


def key(value):
    return re.sub(r"[\W_]+", "", str(value).casefold())


def terms(path, warnings=None):
    warnings = [] if warnings is None else warnings
    if not path:
        return {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        first = stream.readline()
        stream.seek(0)
        delimiter = max(",;\t", key=first.count)
        rows = list(csv.reader(stream, delimiter=delimiter))
    if not rows:
        return {}
    head = [key(s) for s in rows[0]]
    def column(names):
        return next((i for i, s in enumerate(head) if s in names.split()), None)
    a = column("source sourcetext oldname before variants synonym rawterm inputterm sourceterm sourcelabel original originalterm originallabel variant alias from raw old oldterm oldlabel term input 原词 原术语")
    b = column("target targettext after newname standardname canonicalname unifiedterm normalizedterm output outputterm correct targetterm targetlabel preferred preferredterm preferredlabel canonical canonicalterm normalized unified standard standardterm to new newterm newlabel replacement 规范术语 标准术语")
    header = a is not None or b is not None
    a = 0 if a is None else a
    b = (1 if a == 0 else 0) if b is None else b
    if a == b:
        a = 1 if b == 0 else 0
    result = {}
    for line, row in enumerate(rows[int(header):], 1+int(header)):
        if not any(row):
            continue
        if len(row) <= max(a, b) or not row[a].strip() or not row[b].strip():
            warnings.append(f"terms.csv row {line}: skipped incomplete pair")
            continue
        old, new = row[a].strip(), row[b].strip()
        if result.setdefault(old, new) != new:
            warnings.append(f"terms.csv row {line}: retained first mapping for {old}")
    return result


def resources(path):
    # Read only safe tool identifiers from simple YAML lists/maps, never endpoints.
    tools = set()
    pattern = re.compile(r"image[-_ ]?(?:gen|model|edit|synth|to[-_ ]?image)|(?:text|img)[-_ ]?to[-_ ]?image|gpt-image|生图|图编", re.I)
    if path:
        for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = line.partition("#")[0].strip().removeprefix("-").strip()
            field, sep, value = line.partition(":")
            if sep and field.strip() in {"name", "type", "id", "tool", "model", "capability"}:
                field = value
            name = field.strip(" '\"")
            candidates = [name]
            if field in {"tools", "models", "capabilities"} and value.strip().startswith("["):
                candidates = [v.strip(" '\"") for v in value.strip()[1:-1].split(",")]
            for candidate in candidates:
                if (pattern.search(candidate) and re.fullmatch(r"[\w.-]{1,64}", candidate)
                        and value.strip().lower() != "false"
                        and not re.search(r"key|auth|credential|private|passw|token|secret", candidate, re.I)):
                    tools.add(candidate)
    return {"present": bool(path), "image_model": bool(tools), "image_tools": sorted(tools),
            "inspection": "YAML identifier hints only, availability unverified"}


def parse_svg(data):
    if isinstance(data, bytes):
        data = data.decode("utf-8-sig")
    if re.search(r"<!ENTITY|<!DOCTYPE[^>]*\[|<\?xml-stylesheet", data, re.I):
        raise ValueError("Untrusted XML declarations")
    root = ET.fromstring(data)
    if local(root.tag) != "svg":
        raise ValueError("Expected SVG")
    seen = set()
    for e in root.iter():
        tag = local(e.tag)
        if tag in {"script", "foreignObject", "set", "animate", "animateTransform",
                   "animateMotion", "animateColor", "iframe", "audio", "video", "discard"}:
            raise ValueError("Active SVG element " + tag)
        if e.get("id"):
            if e.get("id") in seen:
                raise ValueError("Duplicate SVG id " + e.get("id"))
            seen.add(e.get("id"))
        for k, v in e.items():
            if local(k).lower().startswith("on") or local(k) == "base":
                raise ValueError("Active attribute " + k)
            if local(k) == "href" and not v.startswith("#") and tag not in {"image", "use"}:
                raise ValueError("External href")
        for value in [*e.attrib.values(), e.text if tag == "style" else ""]:
            if re.search(r"@import|javascript:|expression\s*\(", value or "", re.I):
                raise ValueError("Active CSS")
            if any(not x.startswith("#") for x in URL.findall(value or "")):
                raise ValueError("External CSS URL")
    return root


def check_links(root):
    ids = {e.get("id") for e in root.iter() if e.get("id")}
    for e in root.iter():
        for k, v in e.items():
            refs = [v] if local(k) == "href" else URL.findall(v)
            for ref in refs:
                if local(e.tag) == "image" and ref.startswith("data:image/png;base64,"):
                    continue
                if not ref.startswith("#") or ref[1:] not in ids:
                    raise ValueError("Broken or external reference " + ref[:80])


def declarations(raw):
    out = {}
    for part in raw.split(";"):
        prop, _, val = part.partition(":")
        if val.strip():
            out[prop.strip().lower()] = val.strip()
    return out


def matches(e, selector):
    return all((e.get("id") == t[1:] if t.startswith("#") else
                t[1:] in e.get("class", "").split() if t.startswith(".") else
                t in ("*", local(e.tag))) for t in re.findall(r"[.#]?[\w-]+|\*", selector))


def cascade(root, warnings=None):
    """Resolve presentation attributes, basic CSS selectors and inline styles."""
    rules = []
    for element in root.iter():
        if local(element.tag) != "style":
            continue
        css = re.sub(r"/\*.*?\*/", "", element.text or "", flags=re.S)
        for group, block in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            for sel in group.split(","):
                sel = sel.strip()
                if not re.fullmatch(r"[\w.*#-]+(?:\s+[\w.*#-]+)*", sel):
                    if warnings is not None:
                        warnings.append("Skipped unsupported CSS selector "+sel)
                    continue
                specificity = (sel.count("#"), sel.count("."), sum(s[0].isalpha() for s in sel.split()))
                rules.append((specificity, sel.split(), declarations(block)))
        if re.sub(r"[^{}]+\{[^{}]*\}", "", css).strip():
            if warnings is not None:
                warnings.append("Skipped unsupported stylesheet structure")
    rules.sort(key=lambda t: t[0])
    def walk(e, ancestors, inherited):
        own = {k: v for k, v in e.items() if k in PROPS}
        important = {}
        def apply(props):
            for k, val in props.items():
                if val.endswith("!important"):
                    important[k] = val[:-10].strip()
                else:
                    own[k] = val
        for _, chain, props in rules:
            if matches(e, chain[-1]):
                parents = iter(reversed(ancestors))
                if all(any(matches(p, token) for p in parents) for token in reversed(chain[:-1])):
                    apply(props)
        apply(declarations(e.get("style", "")))
        own.update(important)
        effective = dict(inherited)
        effective.update({k: v for k, v in own.items() if v != "inherit"})
        for prop in ("fill", "stroke"):
            if effective[prop].lower() == "currentcolor":
                effective[prop] = effective["color"]
        yield e, ancestors, own, effective
        passed = {k: effective[k] for k in DEFAULTS}
        for child in e:
            yield from walk(child, ancestors + [e], passed)
    yield from walk(root, [], DEFAULTS)


def box(root):
    vals = re.findall(NUM, root.get("viewBox", ""))
    if len(vals) == 4:
        return tuple(map(float, vals))
    return 0, 0, number(root.get("width")), number(root.get("height"))


def role(e):
    return " ".join(e.get(k, "") for k in ("data-role", "role", "id", "class", "data-type")).lower()


def is_bg(e, root):
    if local(e.tag) != "rect":
        return False
    if re.search(r"\b(?:background|bg)\b", role(e)):
        return True
    x, y, w, h = box(root)
    return all(e.get(k) == "100%" or (n > 0 and number(e.get(k)) == n)
               for k, n in (("width", w), ("height", h))) and (
                   number(e.get("x")) == x and number(e.get("y")) == y)


def is_edge(e, style):
    tag = local(e.tag)
    return (tag in {"line", "polyline"} or (tag in {"path", "polygon"} and
            (style.get("fill") == "none" or "marker-end" in e.attrib or
             re.search(r"edge|link|connector|arrow", role(e)) or
             (tag == "path" and not e.get("d", "").lower().rstrip().endswith("z")))))


def center(e, parents):
    x = number(e.get("cx", e.get("x"))) + number(e.get("width")) / 2
    y = number(e.get("cy", e.get("y"))) + number(e.get("height")) / 2
    for node in reversed(parents + [e]):
        for op, raw in reversed(re.findall(r"(\w+)\(([^)]*)\)", node.get("transform", ""))):
            a = list(map(float, re.findall(NUM, raw)))
            if op == "translate":
                x, y = x + a[0], y + (a[1] if len(a) > 1 else 0)
            elif op == "scale":
                x, y = x*a[0], y*a[-1]
            elif op == "matrix":
                x, y = a[0]*x+a[2]*y+a[4], a[1]*x+a[3]*y+a[5]
            elif op == "rotate":
                c, s = math.cos(math.radians(a[0])), math.sin(math.radians(a[0]))
                u, v = a[1:] or (0, 0)
                x, y = u+c*(x-u)-s*(y-v), v+s*(x-u)+c*(y-v)
    return x, y


def visible(row):
    e, parents, _, style = row
    return (not any(local(p.tag) in DEFS or p.get("data-series-icon") for p in parents+[e])
            and all(p.get("display") != "none" and declarations(p.get("style", "")).get("display") != "none"
                    for p in parents)
            and style.get("display") != "none" and style.get("visibility") != "hidden")


def svg_info(root, warnings=None):
    rows = list(cascade(root, warnings))
    scene = [r for r in rows if visible(r)]
    nodes, groups, labels, links, positions = [], [], [], [], []
    colors, fonts, sizes, widths = set(), set(), set(), set()
    for e, parents, own, st in rows:
        tag = local(e.tag)
        if tag in SHAPES | TEXT | {"stop"}:
            for prop in (("stop-color",) if tag == "stop" else ("fill", "stroke")):
                val = st.get(prop, "none")
                if val not in ("none", "transparent") and not val.startswith("url("):
                    colors.add(val)
            if st["stroke"] != "none":
                widths.add(st["stroke-width"])
            if tag in TEXT:
                fonts.add(st["font-family"])
                sizes.add(st["font-size"])
        for prop in ("background-color", "background"):
            if prop in own:
                colors.add(own[prop])
    for e, parents, own, st in scene:
        tag = local(e.tag)
        if tag == "text":
            labels.append("".join(e.itertext()))
            positions.append(center(e, parents))
        if tag == "g" and re.search(r"(?:^|[\s_-])(?:node|step|stage|box)(?:\d|[\s_-]|$)", role(e)):
            groups.append(e)
        if is_edge(e, st):
            links.append(e)
        elif tag == "use" and not e.get("href", e.get(XLINK, "")).startswith("#"):
            continue  # An external icon is not a scientific node.
        elif tag in SHAPES and not is_bg(e, root):
            nodes.append((e, parents))
    points = [center(e, p) for e, p in nodes]
    if groups:
        points = [next((center(e, p) for e, p in nodes if g in p), center(g, parents))
                  for g, parents, _, _ in scene if g in groups]
    if len(set(points)) < 2:
        points = positions
    _, _, w, h = box(root)
    if len(set(points)) > 1:
        xs, ys = zip(*points)
        w, h = max(xs)-min(xs), max(ys)-min(ys)
    return {"viewBox": root.get("viewBox"), "width": root.get("width"), "height": root.get("height"),
            "direction": "horizontal" if w >= h else "vertical",
            "node_count": len(groups) or len(nodes) or len(labels), "edge_count": len(links),
            "labels": labels, "colors": sorted(colors), "font_families": sorted(fonts),
            "font_sizes": sorted(sizes), "stroke_widths": sorted(widths)}


def png_info(path):
    data = path.read_bytes()
    def require(valid, reason):
        if not valid:
            raise ValueError(reason)
    require(data.startswith(b"\x89PNG\r\n\x1a\n"), "Bad PNG signature")
    i, stream, chunks = 8, bytearray(), []
    while i < len(data):
        n, kind = struct.unpack_from(">I4s", data, i)
        raw = data[i+8:i+8+n]
        require(zlib.crc32(kind+raw) == struct.unpack_from(">I", data, i+8+n)[0], "Bad PNG CRC")
        chunks.append(kind)
        if kind == b"IDAT":
            stream.extend(raw)
        i += n+12
    require(chunks and chunks[0] == b"IHDR" and chunks[-1] == b"IEND" and stream, "Incomplete PNG")
    w, h, depth, typ, comp, filt, interlace = struct.unpack_from(">IIBBBBB", data, 16)
    require(w and h and w*h <= 50000000 and not comp and not filt and interlace <= 1,
            "Invalid or oversized PNG")
    bits = depth * {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[typ]
    row = 1 + (bits*w+7)//8
    dec = zlib.decompressobj()
    pixels = dec.decompress(stream, (row+16)*h+128)
    require(dec.eof and (interlace or (len(pixels) == row*h and all(b <= 4 for b in pixels[::row]))),
            "Invalid PNG scanlines")
    info = {"width": w, "height": h, "sha256": digest(data)}
    try:
        from PIL import Image
        with Image.open(path) as im:
            im.load()
            rgb = im.convert("RGBA")
            info["blank"] = all(a == b for a, b in rgb.getextrema()) or not rgb.getbbox()
            rgb.thumbnail((128, 128))
            info["dominant_colors"] = ["#%02x%02x%02x" % p[:3] for p, count in
                                       Counter(p for p in rgb.getdata() if p[3]).most_common(8)]
    except ImportError:
        info["limitations"] = ["Pixel sampling unavailable without Pillow"]
    return info


def differences(figures):
    out = {}
    for field in ("colors", "font_families", "font_sizes", "stroke_widths"):
        values = {k: v[field] for k, v in figures.items() if field in v}
        if len(set(map(tuple, values.values()))) > 1:
            out[field] = values
    return out


def inside(base, path):
    p = (base / path).resolve()
    if not p.is_relative_to(base.resolve()):
        raise ValueError("Path leaves directory " + str(path))
    return p


class Inputs:
    def __init__(self, base, *, style=None, assets=None, terms_file=None, reference=None,
                 resources_file=None, case=None, output=None):
        self.base = Path(base).resolve(strict=True)
        excluded = Path(output).resolve() if output else None
        if excluded and self.base.is_relative_to(excluded):
            raise ValueError("Use a separate output directory")
        files = sorted(p for p in self.base.rglob("*") if p.is_file()
                       and (not excluded or not p.resolve().is_relative_to(excluded)))
        def find(*names):
            return next((p for name in names for p in files if p.name == name), None)
        self.warnings = []
        self.asset_errors = []
        def select(arg, *names):
            if arg and Path(arg).is_file():
                return Path(arg).resolve()
            if arg:
                self.warnings.append("Missing optional input: "+str(arg))
            return find(*names)

        def config(path, kinds):
            try:
                data = read_json(path, {})
                if isinstance(data, kinds):
                    return data
            except (OSError, ValueError):
                pass
            self.warnings.append(f"{path.name}: invalid configuration, using defaults")
            return {}
        self.style = config(select(style, "style.json", "unified_style.json"), dict)
        self.map_path = select(assets, "assets_map.json", "reusable_assets_map.json")
        self.assets = config(self.map_path, (dict, list))
        try:
            self.terms = terms(select(terms_file, "terms.csv"), self.warnings)
        except (OSError, UnicodeError, csv.Error):
            self.warnings.append("Unreadable terms.csv; no substitutions applied")
            self.terms = {}
        env = select(resources_file, "resources.yaml")
        if not env and (self.base.parent/"environment/resources.yaml").is_file():
            env = self.base.parent/"environment/resources.yaml"
        if not env:
            env = next((p for p in (Path("/app/environment/resources.yaml"), Path("/environment/resources.yaml"))
                        if p.is_file()), None)
        self.resources = resources(env)
        case_file = select(case, "case.json", "task.json", "input.json", "request.json", "case_spec.json")
        if not case_file and self.base.parent == Path("/app"):
            case_file = next((p for p in [Path("/app/case.json"), Path("/app/task.json")] if p.is_file()), None)
        self.case = read_json(case_file, {})
        self.contract = self.case.get("output_contract", read_json(find("output_contract.json"), {}))
        self.images = [p for p in files if p.suffix.lower() in {".svg", ".png"}]
        series = [p for p in self.images if p.stem.lower().startswith(("series_", "series-"))]
        self.series = series or [p for p in self.images if p.name not in json.dumps(self.assets, ensure_ascii=False)
                                 and p.stem.lower() not in {"reference", "ref", "style_reference"}]
        if len({p.name.lower() for p in self.series}) != len(self.series):
            raise ValueError("Ambiguous output filenames for duplicate series")
        self.svgs = [p for p in self.series if p.suffix.lower() == ".svg"]
        ref = self.style.get("reference_svg", self.style.get("reference"))
        self.reference = (Path(reference).resolve() if reference else
                          inside(self.base, ref) if isinstance(ref, str) and ref.endswith(".svg") else
                          find("reference.svg", "style_reference.svg", "ref.svg") or next(iter(self.svgs), None))

        if self.reference and not self.reference.is_file():
            self.warnings.append("Reference missing, using first series SVG")
            self.reference = next(iter(self.svgs), None)

    def report(self):
        images = {}
        for p in self.images:
            try:
                images[p.relative_to(self.base).as_posix()] = (
                    svg_info(parse_svg(p.read_bytes()), self.warnings) if p.suffix.lower() == ".svg" else png_info(p))
            except (ValueError, ET.ParseError, OSError, struct.error, zlib.error):
                if p in self.series:
                    raise
                self.warnings.append("Unreadable auxiliary image: "+p.name)
        series = [p.relative_to(self.base).as_posix() for p in self.series]
        return {"warnings": self.warnings, "figures": images, "series": series, "style": self.style,
                "assets_map": self.assets, "terms": self.terms, "resources": self.resources,
                "differences": differences({k: images[k] for k in series})}


def arguments(description, output=False, audit=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("directory", nargs="?")
    parser.add_argument("--input-dir", "--input", "--inputs", dest="base")
    for arg in ("style", "reference", "case"):
        parser.add_argument("--"+arg)
    parser.add_argument("--assets-map", "--assets", dest="assets")
    parser.add_argument("--terms", dest="terms_file")
    parser.add_argument("--resources", dest="resources_file")
    if output:
        parser.add_argument("destination", nargs="?")
        parser.add_argument("--output-dir", "--output", "--out", dest="output")
    if audit:
        parser.add_argument("--comparison-sheet-out", nargs="?", const="series_comparison_sheet.png")
        parser.add_argument("--preview-pngs", nargs="+")
    opts = vars(parser.parse_args())
    sheet = opts.pop("comparison_sheet_out", None)
    previews = opts.pop("preview_pngs", None)
    directory = opts.pop("directory")
    opts["base"] = opts["base"] or directory or ("/input" if Path("/input/case.json").is_file() else "/app/input")
    if output:
        dest = opts.pop("destination")
        opts["output"] = opts["output"] or dest or "/app/output"
    src = Inputs(**opts)
    src.sheet, src.previews = sheet, previews
    return src, Path(opts["output"]) if output else None


if __name__ == "__main__":
    inputs, _ = arguments(__doc__)
    print(json.dumps(inputs.report(), separators=(",", ":")))
