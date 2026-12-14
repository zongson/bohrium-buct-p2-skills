"""Index a research PDF and a target PPTX template. Page numbers start at 1."""
import argparse
import math
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

from lxml import etree as ET
from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn
from pptx.util import Inches

TITLES = {"TITLE", "CENTER_TITLE", "VERTICAL_TITLE"}
LATENT = {"DATE", "FOOTER", "SLIDE_NUMBER", "HEADER"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def kind(shape):
    if not shape.is_placeholder:
        return None
    t = shape.placeholder_format.type
    return getattr(t, "name", str(t).split()[0])


def geometry(shape):
    return [shape.left, shape.top, shape.width, shape.height]


def notes(slide):
    if slide.has_notes_slide:
        tf = slide.notes_slide.notes_text_frame
        if tf is not None:
            return tf.text
    return ""


def theme(master):
    root = ET.fromstring(master.part.part_related_by(RT.THEME).blob)
    result = {"name": root.get("name")}
    for tag in ("fontScheme", "clrScheme"):
        el = root.find(".//" + qn("a:" + tag))
        result[tag] = ET.tostring(el, encoding="unicode") if el is not None else None
    return result


def describe_shape(s, assets=None, prefix=""):
    box = [round(x / Inches(1), 6) if x is not None else None for x in geometry(s)]
    item = dict(id=s.shape_id, name=s.name, box_in=box, shape_type=str(s.shape_type))
    if s.is_placeholder:
        item.update(idx=s.placeholder_format.idx, type=kind(s))
    if s.has_text_frame:
        item["text"] = s.text
        item["paragraphs"] = [dict(level=p.level, text=p.text) for p in s.text_frame.paragraphs]
    if s.has_table:
        item["rows"] = [[c.text for c in r.cells] for r in s.table.rows]
    if hasattr(s, "shapes"):
        item["children"] = [describe_shape(c, assets, prefix) for c in s.shapes]
    if s.element.tag == qn("p:pic"):
        try:
            pic = s.image
            item.update(pixels=list(pic.size), sha256=digest(pic.blob),
                        crop=[s.crop_left, s.crop_top, s.crop_right, s.crop_bottom])
            if assets:
                dest = Path(assets) / f"{prefix}-{s.shape_id}-{item['sha256'][:12]}.{pic.ext}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(pic.blob)
                item["path"] = str(dest.resolve())
        except Exception as exc:
            item["limitation"] = f"picture unavailable: {exc}"
    return item


def describe_layout(obj, index):
    return dict(index=index, name=obj.name, part=str(obj.part.partname),
                hf=[dict(e.attrib) for e in obj._element.xpath("./p:hf")],
                placeholders=[describe_shape(s) for s in obj.placeholders])


def inspect_ppt(path, assets=None):
    deck = Presentation(str(path))
    w, h = deck.slide_width, deck.slide_height
    result = dict(path=str(path), sha256=digest(Path(path).read_bytes()),
                  width_in=w/Inches(1), height_in=h/Inches(1), ratio=w/h,
                  first_slide_number=int(deck._element.get("firstSlideNum", "1")),
                  masters=[], slides=[])
    lookup = {}
    for i, master in enumerate(deck.slide_masters):
        row = describe_layout(master, i)
        row.update(theme=theme(master), layouts=[])
        for j, layout in enumerate(master.slide_layouts):
            row["layouts"].append(describe_layout(layout, j))
            lookup[layout.part] = (i, j)
        result["masters"].append(row)
    for n, slide in enumerate(deck.slides, 1):
        layout = slide.slide_layout
        i, j = lookup[layout.part]
        title = slide.shapes.title
        result["slides"].append(dict(
            page=n, master_index=i, layout_index=j, layout_name=layout.name,
            title=title.text if title is not None and title.has_text_frame else "",
            notes=notes(slide), shapes=[describe_shape(s, assets, f"slide{n}") for s in slide.shapes]))
    return result


def mupdf():
    try:
        import pymupdf as lib
    except ImportError:
        import fitz as lib
    if not hasattr(lib, "open"):
        raise ImportError("PyMuPDF unavailable")
    return lib


# Physical page numbers are 1-based. Crop coordinates are PDF points, top-left
# origin in the displayed page. Keep duplicate caption occurrences (e.g. continued tables).
LABEL = r"(?:fig(?:ure)?\.?|table|图|表)"
NUMBER = r"(?:[A-Z]?\d+(?:[.\-–]\d+)*[A-Z]?|[IVXLCDM]+|[一二三四五六七八九十百]+)"
CAPTION = re.compile(
    rf"^\s*(?P<label>{LABEL})\s*(?P<number>{NUMBER})(?![a-zA-Z0-9])"
    r"\s*[.:：、|．\-–—]?\s*(?P<title>.*)$", re.I)
HEADING = re.compile(
    r"^(?:(?P<number>\d+(?:\.\d+)*|[IVX]+)[.、]?\s+(?=[^\d\W]|[^\x00-\x7f])"
    r"|第[一二三四五六七八九十\d]+[章节]\s*"
    r"|(?:abstract|introduction|background|related work|(?:materials and |experimental )?methods?"
    r"|methodology|experiments?|results(?: and discussion)?|discussion|conclusions?|limitations"
    r"|references|acknowledg[e]?ments?|supplementary material|appendix(?: [A-Z])?"
    r"|摘要|引言|背景|研究方法|材料与方法|实验(?:方法)?|方法|结果(?:与讨论)?|讨论|结论|参考文献|致谢)"
    r"(?=$|\s*[:：]))", re.I)
DECIMAL = r"[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+(?:[.]\d+)?|[.]\d+)(?:[eE][+\-−]?\d+|\s*[×x]\s*10[+\-−⁻⁺\d⁰¹²³⁴⁵⁶⁷⁸⁹]+)?"
UNIT = (r"(?:wt%|vol%|mol%|%|％|‰|°[CF]?|℃|℉|倍|秒|分钟|小时|天|年|克|千克|毫升|纳米|毫米|厘米|米|次|个|例"
        r"|(?:[fpnuμµmcdkMGT]?(?:mol|Pa|Hz|J|W|V|A|K|N|S|F|L|l|g|m|s|M|eV|Ω|B|Da|Ah|Wh)"
        r"|min|h|days?|rpm|ppm|ppb|dB|px|dpi|bp|fps)(?:\^?[+\-−⁻]?[0-9¹²³⁰]+)?(?![A-Za-z]))")
SPACE = r"[^\S\r\n]"
JOIN_UNIT = rf"(?:{SPACE}*[/·⋅]{SPACE}*|{SPACE}+(?=[A-Za-zμµΩ]+\^?[+\-−⁻¹²³]))"
VALUE = re.compile(rf"(?<![A-Za-z0-9_.])(?P<value>{DECIMAL}(?:{SPACE}*±{SPACE}*{DECIMAL})?)"
                   rf"(?:{SPACE}*(?P<unit>{UNIT}(?:{JOIN_UNIT}{UNIT})*))?")
PROSE = re.compile(r"^(?:shows?|depicts?|illustrates?|summari[sz]es?|presents?|reports?|"
                   r"compares?|indicates?|lists?|is|was|and|in|of|provides?)\b|^(?:所示|显示|给出|中|为|说明)", re.I)


def number_id(raw):
    return raw.upper().replace("–", "-")


def section_title(line):
    m = HEADING.match(line)
    if not m or (len(line) > 110 and not line[m.end():].lstrip().startswith((":", "："))):
        return None
    if line[m.end():].lstrip().startswith((":", "：")):
        return line[:m.end()].strip()
    if line.endswith((".", "。", ";", "；")):
        return None
    return line


def pdf_page(n, text, images):
    return dict(page=n, text=text, images=images)


def index_text(info):
    sections, captions, mentions = [], {}, []
    active = None
    for page in info["pages"]:
        n, text = page["page"], page["text"]
        page["sections"] = [active["title"]] if active else []
        # Layout-preserving extractors can put both columns on the same line.
        lines = [(line_no, fragment.strip()) for line_no, raw in enumerate(text.splitlines(), 1)
                 for fragment in re.split(rf"(?:\s{{4,}}|\t+)(?={LABEL}\s*{NUMBER})", raw.strip(), flags=re.I)]
        for i, (line_no, line) in enumerate(lines):
            if not line:
                continue
            cap = CAPTION.match(line)
            if cap:
                title = cap["title"]
                if PROSE.match(title):
                    continue
                kind = "Figure" if cap["label"].lower().startswith(("f", "图")) else "Table"
                num = number_id(cap["number"])
                parts = [line]
                for _, tail in lines[i+1:i+9]:
                    if (not tail or CAPTION.match(tail) or section_title(tail)
                            or ((len(parts) > 1 or title) and parts[-1].endswith((".", "。", "!", "?")))):
                        break
                    parts.append(tail)
                record = dict(page=n, line=line_no, number=num, kind=kind, caption=" ".join(parts))
                captions.setdefault(f"{kind} {num}", []).append(record)
            elif (heading := section_title(line)):
                if active and i == 0:
                    page["sections"].clear()
                active = dict(title=heading, page=n, end_page=n, line=line_no)
                sections.append(active)
                page["sections"].append(heading)
            if active:
                active["end_page"] = n
        for match in VALUE.finditer(text):
            start, end = match.span()
            mentions.append(dict(page=n, offset=start, value=match["value"], unit=match["unit"] or "",
                                 context=text[max(start-36, 0):end+36]))
    info.update(page_count=len(info["pages"]), sections=sections, captions=captions,
                figure_ids=[key[7:] for key in captions if key.startswith("Figure ")],
                table_ids=[key[6:] for key in captions if key.startswith("Table ")],
                numeric_mentions=mentions)
    info["figures"] = info.get("figures") or info["figure_ids"]
    info["tables"] = info.get("tables") or info["table_ids"]
    return info


def export_crops(doc, specs, folder, prefix, dpi):
    """specs: [{"page": 2, "bbox": [x0,y0,x1,y1], "dpi": 360}]."""
    lib = mupdf()
    crops = []
    for i, spec in enumerate(specs, 1):
        n = spec["page"]
        resolution = spec.get("dpi", dpi)
        if type(n) is not int or not 1 <= n <= len(doc):
            raise ValueError(f"crop {i}: invalid page {n}")
        if type(resolution) is not int or resolution < 1:
            raise ValueError(f"crop {i}: invalid dpi")
        page = doc[n-1]
        box = spec.get("bbox", list(page.rect))
        if len(box) != 4 or not all(math.isfinite(x) for x in box):
            raise ValueError(f"crop {i}: invalid bbox")
        rect = lib.Rect(box)
        if rect.is_empty or not page.rect.contains(rect):
            raise ValueError(f"crop {i}: bbox outside page or empty")
        if rect.width * rect.height * (resolution/72)**2 > 100_000_000:
            raise ValueError(f"crop {i}: reduce dpi or bbox")
        pix = page.get_pixmap(clip=rect, dpi=resolution, alpha=False, annots=False)
        dest = Path(folder) / f"{prefix}-p{n}-crop{i}-{resolution}.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        pix.save(str(dest))
        crops.append(dict(page=n, bbox=list(rect), dpi=resolution, path=str(dest.resolve()),
                          pixels=[pix.width, pix.height], sha256=digest(dest.read_bytes())))
    return crops


def aligned_tables(words):
    """Group baselines, split at wide gutters and require repeated column anchors."""
    lines = []
    for word in sorted(words, key=lambda w: (w[1], w[0])):
        if not lines or word[1] - lines[-1][0][1] > 4:
            lines.append([])
        lines[-1].append(word)
    group = []
    for line in lines + [[]]:
        cells = []
        for left, top, right, bottom, text, *_ in sorted(line):
            if cells and left - cells[-1][2] < 12:
                cells[-1][2] = right
                cells[-1][4] += " " + text
            else:
                cells.append([left, top, right, bottom, text])
        if group and (len(cells) != len(group[0]) or cells[0][1]-group[-1][0][3] > 30
                      or any(min(abs(a[k]-b[k]) for k in (0, 2)) > 10
                             for a, b in zip(group[0], cells))):
            if len(group) >= 2:
                yield ([min(row[0][0] for row in group), group[0][0][1],
                        max(row[-1][2] for row in group), group[-1][0][3]],
                       [[cell[4] for cell in row] for row in group])
            group = []
        if len(cells) >= 2:
            group.append(cells)


def table_records(page, n, captions, limits, plumber=False):
    from contextlib import redirect_stdout
    from io import StringIO
    grids = []
    try:
        with redirect_stdout(StringIO()):
            found = page.find_tables()
            for table in (found if plumber else found.tables):
                data = table.extract()
                if len(data) >= 2 and len(data[0]) >= 2:
                    grids.append((list(table.bbox), data))
    except Exception as exc:
        limits.append(f"page {n}: table finder unavailable: {exc}")
    method = "grid"
    if not grids:
        method = "aligned_text"
        words = ([(w["x0"], w["top"], w["x1"], w["bottom"], w["text"])
                  for w in page.extract_words()] if plumber else page.get_text("words"))
        grids = list(aligned_tables(words))
    records = []
    for box, data in grids:
        candidates = [(max(0, box[1]-b[3], b[1]-box[3]), text, num)
                      for b, text, num in captions if b[0] < box[2] and box[0] < b[2]]
        gap, caption, num = min(candidates, default=(999, "", ""))
        if gap > 90:
            if method == "aligned_text" and (len(data) < 3 or not any(
                    re.search(r"\d", v) for row in data[1:] for v in row)):
                continue
            caption, num = "", f"p{n}_{len(records)+1}"
        rows = [[(cell or "").strip() for cell in row] for row in data]
        records.append(dict(table_id=num, page=n, caption=caption, bbox=box,
                            headers=rows[0], rows=rows[1:], extraction_method=method))
    return records


def page_assets(page, n, images, assets, info):
    lib = mupdf()
    lines, figures, tables = [], [], []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"]).strip()
            box = lib.Rect(line["bbox"])
            lines.append((box, text))
            m = CAPTION.match(text)
            if m and not PROSE.match(m["title"]):
                target = figures if m["label"].lower().startswith(("图", "f")) else tables
                target.append((box, text, number_id(m["number"])))
    records = table_records(page, n, tables, info["limitations"])
    info["tables"].extend(records)
    if not figures or not assets:
        return
    try:
        paths = [d["rect"] + (-1, -1, 1, 1) for d in page.get_drawings()]
    except Exception:
        paths = []
    paths = [r for r in paths if r.get_area() < .9*page.rect.get_area()
             and not any(lib.Rect(t["bbox"]).contains((r.tl+r.br)*.5) for t in records)]
    bitmaps = {im["xref"]: im for im in images if "path" in im}
    placements = [(lib.Rect(im["bbox"]), bitmaps[im["xref"]]) for im in page.get_image_info(xrefs=True)
                  if im["xref"] in bitmaps]
    for cap, text, num in figures:
        def across(r):
            return r.x0 < cap.x1 and r.x1 > cap.x0
        barriers = [b for b, line in lines if b != cap and across(b)
                    and (len(line) > 40 or CAPTION.match(line))]
        barriers += [lib.Rect(t["bbox"]) for t in records if across(lib.Rect(t["bbox"]))]
        top = max([0] + [b.y1 for b in barriers if b.y1 <= cap.y0])
        bottom = min([page.cropbox.height] + [b.y0 for b in barriers if b.y0 >= cap.y1])
        def distance(r):
            if not across(r):
                return math.inf
            if top <= r.y0 and r.y1 <= cap.y0:
                return cap.y0-r.y1
            if cap.y1 <= r.y0 and r.y1 <= bottom:
                return r.y0-cap.y1
            return math.inf
        item = dict(figure_id=num, page=n, caption=text)
        bitmap = min(placements, key=lambda pair: distance(pair[0]), default=None)
        seed = min(paths, key=distance, default=None)
        gap = distance(seed) if seed is not None else math.inf
        if bitmap and distance(bitmap[0]) <= min(90, gap):
            rect, image = bitmap
            item.update(image, extraction_method="embedded", bbox=list(rect * page.rotation_matrix))
        else:
            if gap <= 120:
                region = lib.Rect(seed)
                while True:
                    before = list(region)
                    for r in paths:
                        if (top <= r.y0 and r.y1 <= cap.y0 if seed.y1 <= cap.y0
                                else cap.y1 <= r.y0 and r.y1 <= bottom):
                            if (region + (-24, -24, 24, 24)).intersects(r):
                                region |= r
                    if before == list(region):
                        break
                for b, label in lines:
                    if b != cap and len(label) <= 35 and (region + (-18, -16, 18, 16)).intersects(b):
                        region |= b
                region += (-5, -5, 5, 5)
                zone = (top, cap.y0) if seed.y1 <= cap.y0 else (cap.y1, bottom)
            elif not paths and cap.y0-top >= 48:
                # Avoid including even short prose lines above an unrecognized panel.
                top = max([top] + [b.y1 for b, line in lines if across(b) and b.y1 < cap.y0
                                   and (len(line) >= 24 or line.endswith((".", "。")))])
                if cap.y0-top < 48:
                    continue
                zone = (top, cap.y0)
                region = lib.Rect(0, top, page.cropbox.width, cap.y0)
                item["estimated"] = True
            else:
                info["limitations"].append(f"page {n} Figure {num}: inspect manually")
                continue
            region &= lib.Rect(0, zone[0], page.cropbox.width, zone[1])
            clip = region * page.rotation_matrix & page.rect
            if clip.is_empty or clip.get_area()*(220/72)**2 > 100_000_000:
                continue
            pix = page.get_pixmap(clip=clip, dpi=220, alpha=False, annots=False)
            if pix.is_unicolor:
                continue
            dest = Path(assets)/f"fig_p{n:02}_figure_{num}_{len(info['figures'])+1}.png"
            dest.parent.mkdir(parents=True, exist_ok=True)
            pix.save(str(dest))
            item.update(extraction_method="vector_crop", bbox=list(clip), dpi=220,
                        path=str(dest.resolve()), pixels=[pix.width, pix.height], sha256=digest(dest.read_bytes()))
        info["figures"].append(item)


def inspect_pdf(path, assets=None, crops=(), dpi=300):
    path = Path(path)
    info = dict(path=str(path), sha256=digest(path.read_bytes()), pages=[], crops=[], figures=[], tables=[],
                backend=None, limitations=[], encrypted=None)
    limits = info["limitations"]
    prefix = info["sha256"][:12]
    if crops and not assets:
        raise ValueError("crops require an assets directory")
    try:
        with mupdf().open(str(path)) as doc:
            info["backend"] = "PyMuPDF"
            info["encrypted"] = bool(doc.needs_pass or (doc.metadata or {}).get("encryption"))
            if doc.needs_pass:
                limits.append("encrypted PDF requires password; no text or assets extracted")
                return index_text(info)
            for n, page in enumerate(doc, 1):
                images = []
                for xref, mask, w, h, *_ in page.get_images(full=True):
                    img = dict(xref=xref, pixels=[w, h], mask=mask)
                    images.append(img)
                    if assets:
                        try:
                            data = doc.extract_image(xref)
                            dest = Path(assets) / f"{prefix}-p{n}-x{xref}.{data['ext']}"
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(data["image"])
                            img.update(path=str(dest.resolve()), sha256=digest(data["image"]))
                        except Exception as exc:
                            limits.append(f"page {n} xref {xref}: {exc}")
                row = pdf_page(n, page.get_text("text", sort=True), images)
                row["bbox"] = list(page.rect)
                info["pages"].append(row)
                try:
                    page_assets(page, n, images, assets, info)
                except Exception as exc:
                    limits.append(f"page {n}: asset detection: {exc}")
            if crops:
                try:
                    info["crops"] = export_crops(doc, crops, assets, prefix, dpi)
                except Exception as exc:
                    limits.append(f"crop export failed: {exc}")
            limits.append("XObjects may omit inline/vector figures. Inspect masks and crop complete panels.")
    except Exception as exc:
        limits.append(f"PyMuPDF: {exc}")
        info.update(pages=[], backend=None, figures=[], tables=[])
        if crops:
            limits.append("crop export unavailable without PyMuPDF")
        for tool in ("pdfplumber", "pypdf", "pdftotext"):
            try:
                if tool == "pypdf":
                    from pypdf import PdfReader
                    with path.open("rb") as stream:
                        reader = PdfReader(stream)
                        info["encrypted"] = reader.is_encrypted
                        texts = [p.extract_text() or "" for p in reader.pages]
                elif tool == "pdfplumber":
                    import pdfplumber
                    with pdfplumber.open(str(path)) as doc:
                        texts = [p.extract_text() or "" for p in doc.pages]
                        for n, p in enumerate(doc.pages, 1):
                            try:
                                caps = []
                                for line in getattr(p, "extract_text_lines", lambda: [])():
                                    m = CAPTION.match(line["text"])
                                    if m and m["label"].lower() in ("table", "表"):
                                        caps.append(([line[k] for k in ("x0", "top", "x1", "bottom")],
                                                     line["text"], number_id(m["number"])))
                                info["tables"].extend(table_records(p, n, caps, limits, True))
                            except Exception as exc:
                                limits.append(f"page {n}: table extraction: {exc}")
                else:
                    cmd = [shutil.which(tool) or tool, "-enc", "UTF-8", str(path.resolve()), "-"]
                    proc = subprocess.run(cmd, capture_output=True, timeout=90)
                    if proc.returncode:
                        raise ValueError(proc.stderr.decode(errors="replace")[:400])
                    texts = proc.stdout.decode("utf-8").removesuffix("\f").split("\f")
                info.update(backend=tool, pages=[pdf_page(i, t, []) for i, t in enumerate(texts, 1)])
                limits.append("text only; embedded images unavailable")
                break
            except Exception as exc:
                if re.search("password|encrypt", str(exc), re.I):
                    info["encrypted"] = True
                limits.append(f"{tool}: {exc}")
    for page in info["pages"]:
        if not page["text"].strip():
            limits.append(f"page {page['page']}: no extractable text; possible scan, inspect or OCR")
    if info["pages"]:
        limits.append("Sections, captions and numeric mentions are heuristic. Check reading order against the paper.")
    return index_text(info)


def extract_paper_assets(pdf, template, out="paper_index.json", assets=None, crops=(), dpi=300):
    out = Path(out)
    if out.resolve() in (Path(pdf).resolve(), Path(template).resolve()):
        raise ValueError("index must not overwrite an input")
    info = inspect_pdf(pdf, assets or out.parent / "assets", crops, dpi)
    info["template"] = inspect_ppt(template)
    write_json(out, info)
    return info


def inherited_pt(shape, level=0):
    """Resolve the nearest level default without writing formatting to the slide."""
    style = "titleStyle" if kind(shape) in TITLES else "bodyStyle"
    if kind(shape) in LATENT or not shape.is_placeholder:
        style = "otherStyle"
    layout = shape.part.slide.slide_layout
    sources = []
    current = shape
    for _ in range(3):
        if current is None:
            break
        sources.append((current.element, "./p:txBody/a:lstStyle"))
        current = getattr(current, "_base_placeholder", None)
    sources.append((layout.slide_master._element, "./p:txStyles/p:" + style))
    for node, prefix in sources:
        for key in (f"lvl{level+1}pPr", "defPPr"):
            size = node.xpath(f"{prefix}/a:{key}/a:defRPr/@sz")
            if size:
                return int(size[0])/100
    return 32 if kind(shape) in TITLES else 18


def estimate(frame, width, height, defaults, floor=12):
    """Conservative text-fit signal in points, not a typesetting engine."""
    import unicodedata
    available = max(1, (width - frame.margin_left - frame.margin_right) / 12700)
    room = max(1, (height - frame.margin_top - frame.margin_bottom) / 12700)
    total, largest, widest = 0, 0, 0
    for para in frame.paragraphs:
        base = para.font.size
        default = base.pt if base else defaults(para.level)
        size = max((r.font.size.pt if r.font.size else default for r in para.runs), default=default)
        largest = max(largest, size)
        line_width = max(1, available - para.level * 18)
        count = 0
        for line in para.text.split("\v"):
            length = size * sum(1 if unicodedata.east_asian_width(c) in "WF" else
                                .32 if c.isspace() else .55 for c in line)
            if frame.word_wrap is False:
                widest = max(widest, length / line_width)
            count += max(1, math.ceil(length / line_width))
        spacing = para.line_spacing
        pitch = spacing.pt if hasattr(spacing, "pt") else size * 1.18 * (spacing or 1)
        total += count * pitch + ((para.space_before or 0) + (para.space_after or 0)) / 12700
    if total > room + 1 or widest > 1.01:
        return dict(code="text_overflow", required_pt=round(total, 2), available_pt=round(room, 2),
                    suggested_pt=max(floor, math.floor(largest / max(1, math.sqrt(total/room), widest))),
                    action="shorten, split or enlarge; recheck after rendering")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", required=True)
    parser.add_argument("--pdf", "--paper", required=True)
    parser.add_argument("--assets", help="default: assets/ next to paper_index.json")
    parser.add_argument("--out", default="paper_index.json")
    parser.add_argument("--crop", action="append", default=[], metavar="PAGE:X0,Y0,X1,Y1",
                        help="repeatable, displayed page points from top left; omit :bbox for whole page")
    parser.add_argument("--crops", help="JSON file of {page, bbox?, dpi?} objects in a list")
    parser.add_argument("--dpi", type=int, default=300)
    args = parser.parse_args()
    specs = read_json(args.crops) if args.crops else []
    for value in args.crop:
        page, sep, coords = value.partition(":")
        spec = dict(page=int(page))
        if sep:
            spec["bbox"] = [float(v) for v in coords.split(",")]
        specs.append(spec)
    index = extract_paper_assets(args.pdf, args.template, args.out, args.assets, specs, args.dpi)
    print(json.dumps(dict(backend=index["backend"], page_count=index["page_count"],
                          figures=index["figure_ids"], tables=index["table_ids"],
                          figure_assets=sum(isinstance(v, dict) for v in index["figures"]),
                          structured_tables=sum(isinstance(v, dict) for v in index["tables"]),
                          limitations=index["limitations"]), separators=(",", ":")))
    if not index["pages"] or len(index["crops"]) != len(specs):
        return 1
    return 0 if all(p["text"].strip() for p in index["pages"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
