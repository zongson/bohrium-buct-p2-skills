"""Read presentation structure and source material without changing the inputs."""
import argparse
import sys
sys.dont_write_bytecode = True
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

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


def guard_output(path, root=None, inputs=()):
    path = Path(path)
    dest = path.resolve()
    if (".." in path.parts or path.is_symlink() or
            any(parent.is_symlink() for parent in path.parents) or
            (root and not dest.is_relative_to(Path(root).resolve())) or
            dest.is_relative_to(Path("/input").resolve()) or
            (dest.is_relative_to(Path("/app").resolve())
             and not dest.is_relative_to(Path("/app/output").resolve())) or
            (path.exists() and path.stat().st_nlink > 1) or
            any(dest == Path(p).resolve() for p in inputs if p)):
        raise ValueError(f"unsafe output path: {path}")
    return path


def write_json(path, data):
    path = guard_output(path)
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


def describe_shape(s):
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
        item["children"] = [describe_shape(c) for c in s.shapes]
    if s.element.tag == qn("p:pic"):
        try:
            pic = s.image
            item.update(pixels=list(pic.size), sha256=digest(pic.blob),
                        crop=[s.crop_left, s.crop_top, s.crop_right, s.crop_bottom])
        except Exception as exc:
            item["limitation"] = f"picture unavailable: {exc}"
    return item


def describe_layout(obj, index):
    return dict(index=index, name=obj.name, part=str(obj.part.partname),
                hf=[dict(e.attrib) for e in obj._element.xpath("./p:hf")],
                placeholders=[describe_shape(s) for s in obj.placeholders])


def inspect_ppt(path):
    deck = open_deck(path)
    w, h = deck.slide_width, deck.slide_height
    result = dict(path=str(path) if not hasattr(path, "getvalue") else None,
                  sha256=digest(path.getvalue() if hasattr(path, "getvalue") else Path(path).read_bytes()),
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
        if title is None:
            title = next((s for s in slide.shapes if s.name == "Slide title" and s.has_text_frame), None)
        result["slides"].append(dict(
            page=n, slide_id=slide.slide_id, part=str(slide.part.partname), layout_part=str(layout.part.partname), master_index=i, layout_index=j, layout_name=layout.name,
            title=title.text if title is not None and title.has_text_frame else "",
            notes=notes(slide), shapes=[describe_shape(s) for s in slide.shapes]))
    with ZipFile(path) as archive:
        for slide, row in zip(deck.slides, result["slides"]):
            enrich(row, slide, archive)
    return result


def mupdf():
    try:
        import pymupdf as lib
    except ImportError:
        import fitz as lib
    if not hasattr(lib, "open"):
        raise ImportError("PyMuPDF unavailable")
    return lib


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



def open_deck(path):
    deck = Presentation(path if hasattr(path, "read") else str(path))
    # python-pptx renames parts on the first .slides access. Restore the package
    # names, including holes after deletion, before resolving any relationships.
    original = [(rel.target_part, rel.target_part.partname) for rel in deck.part.rels.values()
                if rel.reltype == RT.SLIDE and not rel.is_external]
    _ = deck.slides
    for part, name in original:
        part.partname = name
    return deck


def fingerprint(obj):
    return digest(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def dependencies(part, archive):
    """Include nested chart workbooks, media, links and notes, without following slide cycles."""
    seen, signatures = set(), {}
    def visit(owner):
        if owner in seen:
            return
        seen.add(owner)
        edges = []
        for rel in owner.rels.values():
            edges.append((rel.rId, rel.reltype, rel.is_external, rel.target_ref))
            if not rel.is_external and rel.reltype not in (
                    RT.SLIDE, RT.SLIDE_MASTER, RT.SLIDE_LAYOUT, RT.NOTES_MASTER):
                visit(rel.target_part)
        path = str(owner.partname).lstrip("/")
        signatures[path] = [digest(archive.read(path)), sorted(edges)]
        rels = (Path(path).parent / "_rels" / (Path(path).name + ".rels")).as_posix()
        if rels in archive.NameToInfo:
            signatures[rels] = digest(archive.read(rels))
    visit(part)
    return signatures


def flatten(shapes):
    for shape in shapes:
        yield shape
        yield from flatten(shape.get("children", []))


def enrich(row, slide, archive):
    items = list(flatten(row["shapes"]))
    row["texts"] = [s["text"] for s in items if "text" in s]
    row["tables"] = [dict(id=s["id"], rows=s["rows"]) for s in items if "rows" in s]
    row["images"] = [s for s in items if "sha256" in s]
    row["layout"] = {k: row[k] for k in ("master_index", "layout_index", "layout_name", "layout_part")}
    row["dependencies"] = dependencies(slide.part, archive)
    row["fingerprint"] = fingerprint({k: row[k] for k in (
        "title", "shapes", "notes", "layout", "dependencies")})


def runtime_path(root, name):
    root = Path(root)
    candidates = (root / name, root / "artifacts" / name)
    return next((p for p in candidates if p.is_file()), candidates[0])


def inspect_workorder_and_deck(case, material, workorder, template, starter=None):
    files = {"case": case, "material": material, "workorder": workorder}
    result = {key: read_json(path) for key, path in files.items()}
    result["input_sha256"] = {key: digest(Path(path).read_bytes()) for key, path in files.items()}
    result["template"] = inspect_ppt(template)
    result["starter"] = inspect_ppt(starter) if starter else None
    result["mode"] = "edit" if starter else "generate"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", default="/input")
    parser.add_argument("--case")
    parser.add_argument("--material")
    parser.add_argument("--workorder", "--work-order")
    parser.add_argument("--template")
    parser.add_argument("--starter", "--starting-deck")
    parser.add_argument("--out")
    args = parser.parse_args()
    root = Path(args.input_dir)
    starter = runtime_path(root, "starting-deck.pptx")
    files = [args.case or root / "case.json", args.material or root / "material.json",
             args.workorder or runtime_path(root, "artifacts/slide-workorder.json"),
             args.template or runtime_path(root, "target-template.pptx"),
             args.starter or (starter if starter.exists() else None)]
    if args.out and Path(args.out).resolve() in {Path(p).resolve() for p in files if p}:
        parser.error("inspection output must not overwrite an input")
    report = inspect_workorder_and_deck(*files)
    if args.out:
        write_json(args.out, report)
    else:
        print(json.dumps(report, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
