"""Read presentation structure and source material without changing the inputs."""
import argparse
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
BODY = {"BODY", "OBJECT", "VERTICAL_BODY"}
PICTURE = {"PICTURE", "BITMAP"}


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


def detach_samples(deck):
    """Keep template artwork, removing only navigation to the discarded slides."""
    warnings = []
    root = deck._element
    for node in root.xpath("./p:custShowLst | .//*[local-name()='sectionLst']"):
        node.getparent().remove(node)
    ids = deck.slides._sldIdLst
    for node in list(ids):
        ids.remove(node)

    def unlink(part):
        for rel in list(part.rels.values()):
            if rel.is_external or rel.reltype != RT.SLIDE:
                continue
            xml = getattr(part, "_element", None)
            if xml is not None:
                for node in xml.iterfind(".//*[@%s]" % qn("r:id")):
                    if node.get(qn("r:id")) != rel.rId:
                        continue
                    if node.tag in (qn("a:hlinkClick"), qn("a:hlinkHover"), qn("a:hlinkMouseOver")):
                        node.getparent().remove(node)
                    else:
                        del node.attrib[qn("r:id")]
                    warnings.append(dict(code="sample_link_removed", part=str(part.partname),
                                         relationship=rel.rId))
            part.rels.pop(rel.rId)

    unlink(deck.part)
    # Only parts still reachable after dropping the presentation relationships matter.
    for part in list(deck.part.package.iter_parts()):
        unlink(part)
    return warnings


def theme(master):
    root = ET.fromstring(master.part.part_related_by(RT.THEME).blob)
    result = {"name": root.get("name")}
    for tag in ("fontScheme", "clrScheme"):
        el = root.find(".//" + qn("a:" + tag))
        result[tag] = ET.tostring(el, encoding="unicode") if el is not None else None
    return result


def table_merges(table):
    return [[i, j, i+c.span_height-1, j+c.span_width-1]
            for i, row in enumerate(table.rows) for j, c in enumerate(row.cells)
            if c.is_merge_origin]


def describe_shape(s, assets=None, prefix=""):
    try:
        return _describe_shape(s, assets, prefix)
    except (AttributeError, KeyError, TypeError, ValueError, NotImplementedError) as exc:
        return dict(id=s.shape_id, name=s.name, shape_type=s.element.tag,
                    limitation=f"unsupported shape: {exc}")


def _describe_shape(s, assets, prefix):
    box = [round(x / Inches(1), 6) if x is not None else None for x in geometry(s)]
    item = dict(id=s.shape_id, name=s.name, box_in=box, shape_type=str(s.shape_type))
    if s.is_placeholder:
        item.update(idx=s.placeholder_format.idx, type=kind(s))
    if s.has_text_frame and s.element.xpath("./p:txBody"):
        item["text"] = s.text
        # python-pptx's level getter inserts pPr, which would change a retained layout.
        item["paragraphs"] = [dict(level=int(next(iter(p._p.xpath("./a:pPr/@lvl")), 0)), text=p.text)
                              for p in s.text_frame.paragraphs]
    if s.has_table:
        item["rows"] = [[c.text for c in r.cells] for r in s.table.rows]
        item["merges"] = table_merges(s.table)
    if hasattr(s, "shapes"):
        item["children"] = [describe_shape(c, assets, prefix) for c in s.shapes]
    if s.element.tag == qn("p:pic"):
        try:
            pic = s.image
            item.update(pixels=list(pic.size), aspect_ratio=pic.size[0]/pic.size[1],
                        sha256=digest(pic.blob), alt=s.element.xpath("./*/p:cNvPr")[0].get("descr", ""),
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


def recommended_layouts(masters):
    """Rank actual placeholders across masters. Names help distinguish similar layouts."""
    best, scores = {}, {}
    for master in masters:
        for layout in master["layouts"]:
            slots = [{k: p[k] for k in ("idx", "type", "box_in")}
                     for p in layout["placeholders"] if p.get("type") and p["type"] not in LATENT]
            types = [p["type"] for p in slots]
            title = bool(TITLES.intersection(types))
            body = sum(t in BODY for t in types)
            obj = types.count("OBJECT")
            pic = bool(PICTURE.intersection(types))
            name = layout["name"].casefold()
            single = 6 * (body == 1) + 3 * bool(obj) + 2 * bool(body) - len(slots)
            rank = {
                "cover": 9 * ("CENTER_TITLE" in types) + 6 * ("SUBTITLE" in types)
                         + 4 * bool(re.search("cover|title slide|封面", name)),
                "section": 9 * bool(re.search("section|章节|节标题|分节", name))
                           + 3 * ("BODY" in types) + (len(slots) == 1),
                "content": single,
                "two_column": 7 * (body >= 2) + 3 * (body == 2) + min(2, obj),
                "picture_caption": 12 * pic + 3 * bool(body) + bool(obj),
                "table": 15 * ("TABLE" in types) + 6 * bool(obj) + single / 2,
                "conclusion": single + 14 * bool(re.search("conclu|summary|closing|结论|总结|结束", name)),
            }
            for role, merit in rank.items():
                score = merit + 3 * title - sum(None in p["box_in"] for p in slots)
                if score > scores.get(role, float("-inf")):
                    scores[role] = score
                    best[role] = dict(master_index=master["index"], layout_index=layout["index"],
                                      layout_name=layout["name"], placeholders=slots)
    return best


def flatten(shapes):
    for shape in shapes:
        if "children" in shape:
            yield from flatten(shape["children"])
        else:
            yield shape


def deck_markdown(deck):
    lines = []
    for slide in deck["slides"]:
        lines.append(f"<!-- Slide {slide['page']} | layout: {slide['layout_name']} -->")
        if slide["title"]:
            lines.append("## " + slide["title"])
        for s in flatten(slide["shapes"]):
            if s.get("type") in LATENT:
                continue
            if not s.get("inferred_title") and (s.get("type") not in TITLES or s.get("text") != slide["title"]):
                for p in s.get("paragraphs", []):
                    if p["text"].strip():
                        lines.append("  " * p["level"] + "- " + p["text"])
            if "rows" in s:
                rows = s["rows"]
                lines.append(f"Table {len(rows)}×{len(rows[0])}")
                lines.extend(" | ".join(row) for row in rows[:3])
                if len(rows) > 3:
                    lines.append("…")
            if "pixels" in s:
                w, h = s["pixels"]
                lines.append(f"Image {w}×{h} px ({s['aspect_ratio']:.3f}:1) {s['alt']}".rstrip())
            if "limitation" in s:
                lines.append(s["limitation"])
        if slide["notes"]:
            lines.append("> Notes: " + slide["notes"].replace("\n", "\n> "))
        lines.append("")
    return "\n".join(lines)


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
    result["recommended_layouts"] = recommended_layouts(result["masters"])
    for n, slide in enumerate(deck.slides, 1):
        layout = slide.slide_layout
        i, j = lookup[layout.part]
        shapes = [describe_shape(s, assets, f"slide{n}") for s in slide.shapes]
        title = next((s["text"] for s in shapes if s.get("type") in TITLES and s.get("text")), "")
        if not title:
            # Only promote a single unambiguous heading in the top band of a free-form slide.
            candidates = [s for s in shapes if not s.get("type") and s.get("text", "").strip()
                          and len(s["paragraphs"]) == 1 and None not in s["box_in"]
                          and s["box_in"][1] + s["box_in"][3] <= .24 * result["height_in"]
                          and s["box_in"][2] >= .4 * result["width_in"]]
            if len(candidates) == 1:
                candidates[0]["inferred_title"] = True
                title = candidates[0]["text"]
        result["slides"].append(dict(
            page=n, master_index=i, layout_index=j, layout_name=layout.name,
            title=title, notes=notes(slide), shapes=shapes))
    return result


def mupdf():
    try:
        import pymupdf as lib
    except ImportError:
        import fitz as lib
    if not hasattr(lib, "open"):
        raise ImportError("PyMuPDF unavailable")
    return lib


def pdf_page(n, text, images):
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    return dict(page=n, text=text, images=images,
                heading_candidates=[s for s in lines if re.match(
                    r"^(?:\d+(?:\.\d+)*\s+\D|abstract|introduction|methods|results|discussion|conclusion|摘要|方法|结果|讨论|结论)", s, re.I)],
                caption_candidates=[s for s in lines if re.match(
                    r"^(?:fig(?:ure)?\.?|table|图|表)\s*[A-Z]?\d+", s, re.I)])


def inspect_pdf(path, assets=None):
    path = Path(path)
    info = dict(path=str(path), sha256=digest(path.read_bytes()), pages=[], limitations=[])
    limits = info["limitations"]
    try:
        with mupdf().open(str(path)) as doc:
            info["backend"] = "PyMuPDF"
            if doc.needs_pass:
                limits.append("encrypted PDF requires password")
                return info
            for n, page in enumerate(doc, 1):
                images = []
                for xref, mask, w, h, *_ in page.get_images(full=True):
                    img = dict(xref=xref, pixels=[w, h], mask=mask)
                    images.append(img)
                    if assets:
                        try:
                            data = doc.extract_image(xref)
                            dest = Path(assets) / f"{info['sha256'][:10]}-p{n}-x{xref}.{data['ext']}"
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(data["image"])
                            img["path"] = str(dest.resolve())
                        except Exception as exc:
                            limits.append(f"page {n} xref {xref}: {exc}")
                text = page.get_text("text", sort=True)
                if not text.strip():
                    limits.append(f"page {n}: no extractable text; inspect scan or OCR")
                info["pages"].append(pdf_page(n, text, images))
        limits.append("XObject inventory may miss inline/vector figures; verify masks, labels and captions.")
        return info
    except Exception as exc:
        limits.append(f"PyMuPDF: {exc}")
        info["pages"] = []
    for tool in ("pypdf", "pdfplumber", "pdftotext"):
        try:
            if tool == "pypdf":
                from pypdf import PdfReader
                with path.open("rb") as stream:
                    texts = [p.extract_text() or "" for p in PdfReader(stream).pages]
            elif tool == "pdfplumber":
                import pdfplumber
                with pdfplumber.open(str(path)) as doc:
                    texts = [p.extract_text() or "" for p in doc.pages]
            else:
                cmd = [shutil.which(tool) or tool, "-enc", "UTF-8", str(path.resolve()), "-"]
                raw = subprocess.run(cmd, check=True, capture_output=True, timeout=90).stdout
                texts = raw.decode("utf-8").removesuffix("\f").split("\f")
            info.update(backend=tool, pages=[pdf_page(i, t, []) for i, t in enumerate(texts, 1)])
            limits.append("text only; image inventory unavailable")
            if any(not t.strip() for t in texts):
                limits.append("pages without text require visual inspection/OCR")
            return info
        except Exception as exc:
            limits.append(f"{tool}: {exc}")
    info["backend"] = None
    return info


def inspect_sources(template, starter=None, pdfs=(), assets=None):
    target = inspect_ppt(template)
    return dict(template=target, recommended_layouts=target["recommended_layouts"],
                starter=inspect_ppt(starter, assets) if starter else None,
                papers=[inspect_pdf(path, assets) for path in pdfs])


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
    import math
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
    parser.add_argument("--starter")
    parser.add_argument("--pdf", action="append", default=[], help="repeat for multiple sources")
    parser.add_argument("--assets", help="optional work directory for embedded originals")
    parser.add_argument("--out", required=True)
    parser.add_argument("--deck-md", help="default: deck_markdown.md next to inventory")
    args = parser.parse_args()
    md = Path(args.deck_md or Path(args.out).with_name("deck_markdown.md"))
    inputs = {Path(p).resolve() for p in [args.template, args.starter, *args.pdf] if p}
    if len(inputs | {md.resolve(), Path(args.out).resolve()}) != len(inputs) + 2:
        parser.error("inventory and markdown must be distinct from each other and inputs")
    data = inspect_sources(args.template, args.starter, args.pdf, args.assets)
    write_json(args.out, data)
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(deck_markdown(data["starter"] or data["template"]), encoding="utf-8")
    target = data["template"]
    print(json.dumps(dict(deck_md=str(md), inventory=args.out,
                          canvas_in=[target["width_in"], target["height_in"]],
                          layouts=[len(m["layouts"]) for m in target["masters"]],
                          recommended_layouts={k: [v["master_index"], v["layout_index"], v["layout_name"]]
                                               for k, v in data["recommended_layouts"].items()},
                          template_pages=len(target["slides"]),
                          starter_pages=len(data["starter"]["slides"]) if data["starter"] else 0,
                          slides=[[p["page"], p["title"][:90], p["layout_name"]]
                                  for p in (data["starter"] or target)["slides"]],
                          pdf_pages=[len(p["pages"]) for p in data["papers"]]), separators=(",", ":")))


if __name__ == "__main__":
    main()
