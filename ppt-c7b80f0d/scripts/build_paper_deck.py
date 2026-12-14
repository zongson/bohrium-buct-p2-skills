"""Build editable slides from a template and an agent-authored JSON plan.

{"slides":[{"role":"result","title":"A claim","bullets":["One observation"],
 "figures":[{"path":"assets/panel.png","caption":"Figure 1. Short label"}],
 "notes":"Talk through the evidence and its limits.",
 "source_refs":[{"page":2,"section":"Results","figure":"1"}]}]}
Select master_index/layout_index (zero based) or layout_name as needed.
Use idx for a placeholder, box_in=[x,y,width,height] for explicit placement.
An image box includes its caption unless the caption has its own box.
For custom arrangements specify boxes for all adjacent objects.
"""
import argparse
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import uuid

import pptx
from pptx import Presentation
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt
from PIL import Image

if __package__:
    from . import extract_paper_assets as src
else:
    import extract_paper_assets as src


def clear_examples(deck):
    """Detach all sample slides, including custom shows and section references."""
    root = deck._element
    for node in root.xpath("./p:custShowLst | .//*[local-name()='sectionLst']"):
        node.getparent().remove(node)
    ids = deck.slides._sldIdLst
    for node in list(ids):
        ids.remove(node)
    for rel in list(deck.part.rels.values()):
        if rel.reltype == RT.SLIDE:
            if root.xpath(f".//*[@r:id='{rel.rId}']"):
                raise ValueError(f"unresolved sample slide reference {rel.rId}")
            deck.part.drop_rel(rel.rId)
    if any(p.content_type.endswith("presentationml.slide+xml") for p in deck.part.package.iter_parts()):
        raise ValueError("sample slide linked from retained template parts; remove navigation links first")


def resolve_layout(deck, page):
    i = page.get("master_index", 0)
    if not 0 <= i < len(deck.slide_masters):
        raise ValueError(f"unknown master_index {i}")
    layouts = deck.slide_masters[i].slide_layouts
    j, name = page.get("layout_index"), page.get("layout_name")
    if j is None and name is None:
        def score(layout):
            kinds = [src.kind(s) for s in layout.placeholders]
            content = sum(k in ("OBJECT", "BODY") for k in kinds)
            return (bool(set(kinds) & src.TITLES), "OBJECT" in kinds, content == 1, content > 0)
        j = max(range(len(layouts)), key=lambda k: score(layouts[k]))
    matches = [(k, layout) for k, layout in enumerate(layouts)
               if (j is None or k == j) and (name is None or name == layout.name)]
    if (j is None and name is None) or len(matches) != 1:
        raise ValueError(f"specify one valid layout: master={i}, index={j}, name={name}")
    return i, *matches[0]


def fit_image(pixels, box):
    x, y, w, h = box
    if min(*pixels, w, h) <= 0:
        raise ValueError("invalid picture dimensions")
    scale = min(w / pixels[0], h / pixels[1])
    a, b = [round(v * scale) for v in pixels]
    return (x + (w-a)//2, y + (h-b)//2, a, b)


def remove(shape):
    shape.element.getparent().remove(shape.element)


def bind_object(shape, ph):
    if ph is not None:
        nv = shape.element.xpath("./*/p:nvPr")[0]
        nv.insert(0, deepcopy(ph.element.xpath("./*/p:nvPr/p:ph")[0]))
        remove(ph)


def choose(slide, used, role, idx):
    types = dict(title=src.TITLES, subtitle={"SUBTITLE"}, body={"BODY", "OBJECT", "VERTICAL_BODY"},
                 picture={"PICTURE", "OBJECT", "BITMAP"}, table={"TABLE", "OBJECT"})
    candidates = [s for s in slide.placeholders if s.placeholder_format.idx not in used
                  and src.kind(s) not in src.LATENT]
    if idx is not None:
        return next((s for s in candidates if s.placeholder_format.idx == int(idx)), None)
    if role in ("picture", "table"):
        candidates.sort(key=lambda s: src.kind(s) == "OBJECT")
    return next((s for s in candidates if src.kind(s) in types[role]), None)


def requests(page, slide, canvas):
    """Use the layout content area for automatic columns, or respect explicit boxes in inches."""
    for role in ("title", "subtitle"):
        value = page.get(role)
        if value is not None:
            yield role, value if isinstance(value, dict) else {"text": value}
    body = page.get("body", page.get("bullets"))
    items = []
    if body:
        items.append(("body", body if isinstance(body, dict) else {"text": body}))
    for key in ("images", "figures"):
        for image in page.get(key, []):
            items.append(("picture", dict(image)))
    items.extend(("table", table) for table in page.get("tables", []))

    def auto(item):
        return not any(k in item for k in ("idx", "box", "box_in"))

    count = sum(auto(item) for _, item in items)
    w, h = canvas
    area = [.06*w, .24*h, .88*w, .63*h]
    candidates = [s for s in slide.placeholders if src.kind(s) in
                  {"BODY", "OBJECT", "PICTURE", "TABLE", "VERTICAL_BODY"}
                  and None not in src.geometry(s)]
    if candidates:
        x = min(s.left for s in candidates)
        y = min(s.top for s in candidates)
        area = [x, y, max(s.left+s.width for s in candidates)-x,
                max(s.top+s.height for s in candidates)-y]
    elif page.get("subtitle"):
        area = [.06*w, .35*h, .88*w, .52*h]
    x, y, width, height = (v/Inches(1) for v in area)
    gap, fraction = .18, .42 if count == 2 and body else 1/max(1, count)
    cursor = x
    remaining = count
    for role, original in items:
        item = dict(original)
        if auto(item) and (count > 1 or role == "picture" and item.get("caption")):
            col = (width-gap*(count-1))*fraction if remaining > 1 else x+width-cursor
            item["box_in"] = [cursor, y, col, height]
            item["auto_slot"] = True
            cursor += col+gap
            remaining -= 1
        if role != "picture" or not item.get("caption"):
            yield role, item
            continue
        caption = item["caption"]
        caption = dict(caption) if isinstance(caption, dict) else {"text": caption}
        caption.setdefault("font_pt", 14)
        item.setdefault("alt", str(caption["text"]))
        if "box" not in caption and "box_in" not in caption:
            box = item.pop("box", item.get("box_in"))
            if box is None:
                ph = slide.placeholders[int(item["idx"])]
                box = [v/Inches(1) for v in src.geometry(ph)]
            left, top, cw, ch = map(float, box)
            label_h = float(item.get("caption_height_in", .60))
            item["box_in"] = [left, top, cw, ch-label_h-.04]
            caption["box_in"] = [left, top+ch-label_h, cw, label_h]
        yield role, item
        yield "caption", caption
    for idx, value in page.get("placeholders", {}).items():
        item = value if isinstance(value, dict) else {"text": value}
        yield item.get("role", "body"), dict(item, idx=int(idx))
    for item in page.get("texts", []):
        yield "body", item


def set_text(shape, item, floor, warnings):
    tf = shape.text_frame
    tf.clear()
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.NONE
    content = item.get("text", item.get("bullets"))
    if isinstance(content, str):
        content = content.split("\n")
    if not isinstance(content, list) or not content:
        raise ValueError("text requires a string or list of paragraphs")
    for k, val in enumerate(content):
        entry = val if isinstance(val, dict) else {"text": val}
        p = tf.paragraphs[0] if not k else tf.add_paragraph()
        p.level = entry.get("level", 0)
        p.text = str(entry["text"])
        pt = entry.get("font_pt", item.get("font_pt"))
        if pt is not None and float(pt) < floor:
            warnings.append(dict(code="font_adjusted", shape=shape.name, requested=pt, applied=floor))
            pt = floor
        if pt is not None or src.inherited_pt(shape, p.level) < floor:
            p.font.size = Pt(float(pt or floor))
    return src.estimate(tf, shape.width, shape.height, lambda level: src.inherited_pt(shape, level), floor)


def add_table(slide, item, box, ph, warnings):
    rows = item["rows"]
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        raise ValueError("need a rectangular table")
    pt = float(item.get("font_pt", 16))
    if pt < 12:
        warnings.append(dict(code="table_font_adjusted", requested=pt, applied=12))
        pt = 12
    shape = slide.shapes.add_table(len(rows), len(rows[0]), *box)
    bind_object(shape, ph)
    table = shape.table
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            cell = table.cell(i, j)
            cell.text = str(value)
            for para in cell.text_frame.paragraphs:
                para.font.size = Pt(pt)
            warn = src.estimate(cell.text_frame, table.columns[j].width, table.rows[i].height, lambda _: pt)
            if warn:
                warnings.append(dict(warn, cell=[i, j], shape=shape.name))
    return shape


def add_footers(slide, plan, n, number, exceptions):
    layout = slide.slide_layout
    values = {}
    for key, role in (("footer", "FOOTER"), ("page_numbers", "SLIDE_NUMBER"),
                      ("date", "DATE"), ("header", "HEADER")):
        if key in plan:
            values[role] = plan[key]
    if n in plan.get("omit_footer_pages", []):
        return {}
    result = {}
    for role, value in values.items():
        if not value:
            continue
        tag = {"FOOTER": "ftr", "SLIDE_NUMBER": "sldNum", "DATE": "dt", "HEADER": "hdr"}[role]
        hf = layout._element.xpath("./p:hf") or layout.slide_master._element.xpath("./p:hf")
        if hf and hf[0].get(tag) in ("false", "0"):
            exceptions.append(dict(code="disabled_footer", role=role))
            continue
        source = next((p for p in layout.placeholders if src.kind(p) == role), None)
        if source is None or None in src.geometry(source):
            exceptions.append(dict(code="missing_footer_placeholder", role=role))
            continue
        slide.shapes.clone_placeholder(source)
        shape = slide.placeholders[source.placeholder_format.idx]
        text = str(number if role == "SLIDE_NUMBER" else value)
        if role == "SLIDE_NUMBER":
            field = OxmlElement("a:fld")
            field.set("id", "{" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"slide:{n}")).upper() + "}")
            field.set("type", "slidenum")
            t = OxmlElement("a:t")
            t.text = text
            field.append(t)
            shape.text_frame.paragraphs[0]._p.append(field)
        else:
            shape.text = text
        if src.inherited_pt(shape) < 10:
            shape.text_frame.paragraphs[0].font.size = Pt(10)
        result[role] = text
    return result


def build_page(deck, page, plan, base, n):
    page = dict(page)
    for key, aliases in {"title": ("heading", "claim_title", "claim"), "bullets": ("points", "items"),
                         "notes": ("speaker_notes",), "source_refs": ("evidence",),
                         "layout_index": ("layout_idx", "layout")}.items():
        for alias in aliases:
            if key not in page and alias in page:
                page[key] = page[alias]
    layout_id = page.get("layout_index")
    if isinstance(layout_id, str):
        if layout_id.strip().isdigit():
            page["layout_index"] = int(layout_id)
        else:
            page.setdefault("layout_name", page.pop("layout_index"))
    i, j, layout = resolve_layout(deck, page)
    slide = deck.slides.add_slide(layout)
    used, exceptions, warns, objects = set(), [], [], []
    w, h = deck.slide_width, deck.slide_height
    for role, item in requests(page, slide, (w, h)):
        idx = item.get("idx")
        box = item.get("box", item.get("box_in"))
        ph = choose(slide, used, role, idx) if (
            box is None or idx is not None or item.get("auto_slot")) else None
        if idx is not None and ph is None:
            raise ValueError(f"slide {n}: unavailable placeholder {idx}")
        if ph is not None:
            used.add(ph.placeholder_format.idx)
        if box is not None:
            box = [Inches(float(x)) for x in box]
        elif ph is not None and None not in src.geometry(ph):
            box = src.geometry(ph)
        else:
            box = [round(x) for x in (.06*w, .05*h, .88*w, .14*h)] if role == "title" else [
                round(x) for x in (.06*w, .24*h, .88*w, .63*h)]
            exceptions.append(dict(code="safe_area_fallback", role=role, idx=idx))
        if len(box) != 4 or min(box[2:]) <= 0:
            raise ValueError(f"slide {n}: invalid box {box}")
        if ph is None:
            exceptions.append(dict(code="no_placeholder", role=role, idx=idx, box_emu=box))
        elif item.get("box", item.get("box_in")) is not None:
            exceptions.append(dict(code="geometry_override", role=role, idx=idx))
        obj = dict(role=role, idx=ph.placeholder_format.idx if ph is not None else None)
        if role == "picture":
            data = (Path(base) / item["path"]).read_bytes()
            with Image.open(BytesIO(data)) as im:
                pixels = im.size
            shape = slide.shapes.add_picture(BytesIO(data), *fit_image(pixels, box))
            bind_object(shape, ph)
            obj.update(path=item["path"], sha256=src.digest(data), pixels=list(pixels),
                       container_emu=box, reference=item.get("reference"))
            if "caption" in item:
                obj["caption"] = item["caption"]
            if item.get("alt"):
                shape.element.xpath("./*/p:cNvPr")[0].set("descr", item["alt"])
        elif role == "table":
            if item.get("headers"):
                item = dict(item, rows=[item["headers"], *item["rows"]])
            shape = add_table(slide, item, box, ph, warns)
            obj.update(rows=[[str(v) for v in row] for row in item["rows"]], reference=item.get("reference"))
        else:
            shape = ph if ph is not None else slide.shapes.add_textbox(*box)
            if not shape.has_text_frame:
                raise ValueError(f"slide {n}: idx={idx} is not a text placeholder")
            if src.geometry(shape) != box:
                shape.left, shape.top, shape.width, shape.height = box
            warn = set_text(shape, item, 12, warns)
            if warn:
                warns.append(dict(warn, shape=shape.name))
            obj.update(text=shape.text)
        obj.update(shape_id=shape.shape_id, box_emu=src.geometry(shape))
        objects.append(obj)
    for ph in list(slide.placeholders):
        if ph.placeholder_format.idx not in used:
            remove(ph)
    number = int(deck._element.get("firstSlideNum", "1")) + n - 1
    footers = add_footers(slide, plan, n, number, exceptions)
    notes = page.get("notes", page.get("speaker_notes", ""))
    if notes:
        slide.notes_slide.notes_text_frame.text = notes
    for key in ("notes", "source_refs"):
        if not (notes if key == "notes" else page.get(key)):
            warns.append(dict(code="missing_" + key))
    return dict(page=n, master_index=i, layout_index=j, layout_name=layout.name,
                claim=page.get("claim", next((o["text"] for o in objects if o["role"] == "title"), "")),
                role=page.get("role", page.get("narrative_role")),
                source_refs=page.get("source_refs", []), notes=src.notes(slide), objects=objects, footers=footers,
                changes=page.get("changes", []), uncertainty=page.get("uncertainty"),
                warnings=warns, exceptions=exceptions)


def build_paper_deck(template, plan, output="/app/output/presentation.pptx", content_map=None, base=None):
    """Accept an in-memory dict or JSON path. Relative image paths use the plan's directory."""
    if not isinstance(plan, dict):
        base = base or Path(plan).parent
        plan = src.read_json(plan)
    template, output = Path(template), Path(output)
    content_map = Path(content_map) if content_map else output.with_name("content_map.json")
    if len({p.resolve() for p in (template, output, content_map)}) != 3:
        raise ValueError("template, output and map paths must be distinct")
    if not plan.get("slides"):
        raise ValueError("empty slides")
    deck = Presentation(str(template))
    clear_examples(deck)
    report = dict(template=str(template), template_sha256=src.digest(template.read_bytes()),
                  plan_sha256=src.digest(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()),
                  python_pptx=pptx.__version__, sources=plan.get("sources", []),
                  changes=plan.get("changes", []), slides=[])
    for n, page in enumerate(plan["slides"], 1):
        report["slides"].append(build_page(deck, page, plan, base or ".", n))
    output.parent.mkdir(parents=True, exist_ok=True)
    deck.save(str(output))
    report["deck_sha256"] = src.digest(output.read_bytes())
    src.write_json(content_map, report)
    return report


def build_result(template, plan, paper_index, case="/input/case.json", outdir="/app/output"):
    if __package__:
        from . import verify_paper_deck as verify
    else:
        import verify_paper_deck as verify
    case = case if isinstance(case, dict) else src.read_json(case)
    if not verify.present(case.get("case_id")):
        raise ValueError("missing case_id")
    fields = verify.contract_fields(case["output_contract"])
    root = Path(outdir)
    deck, mapping = root/"presentation.pptx", root/"content_map.json"
    data = plan if isinstance(plan, dict) else src.read_json(plan)
    report = build_paper_deck(template, plan, deck, mapping)
    audit = verify.verify_and_render(template, deck, mapping, paper_index, root)
    audit["warnings"].extend(dict(w, page=row["page"]) for row in report["slides"] for w in row["warnings"])
    src.write_json(root/"verification.json", audit)
    preview = audit["render"]
    values = dict(data.get("result_fields", {}))
    values.update(case_id=case["case_id"], status=audit["status"], render_status=audit["render_status"],
                  editable_source=deck.name, pptx=deck.name, presentation=deck.name,
                  content_map=mapping.name, verification="verification.json",
                  pdf=None, export_artifact=None, slide_contact_sheet=None, contact_sheet=None,
                  previews=[Path(r["png"]).name for r in preview["pages"]],
                  slide_count=len(report["slides"]), sources=report["sources"], changes=report["changes"],
                  evidence=[dict(page=r["page"], source_refs=r["source_refs"]) for r in report["slides"]],
                  exceptions=[dict(e, page=r["page"]) for r in report["slides"] for e in r["exceptions"]],
                  limitations=audit["limitations"], errors=audit["errors"], warnings=audit["warnings"])
    if preview.get("pdf"):
        values["pdf"] = values["export_artifact"] = Path(preview["pdf"]).name
    if preview.get("slide_contact_sheet"):
        values["slide_contact_sheet"] = values["contact_sheet"] = Path(preview["slide_contact_sheet"]).name
    for key in fields:
        if key not in values and key in data:
            values[key] = data[key]
    core = {"case_id", "editable_source", "export_artifact", "slide_contact_sheet", "content_map",
            "status", "render_status", "limitations", "errors", "warnings", "verification", "previews"}
    if isinstance(case["output_contract"], dict) and case["output_contract"].get("additionalProperties") is False:
        core = {"case_id"}
    result = {k: v for k, v in values.items() if k in core or k in fields}
    check = verify.validate_result(case, result, root)
    if check["errors"]:
        values["errors"].extend(dict(code="contract", detail=e) for e in check["errors"])
        values["status"] = "failed"
        if "status" in result:
            result["status"] = "failed"
    src.write_json(root/"result.json", result)
    return {k: values[k] for k in ("case_id", "status", "render_status", "errors", "warnings")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=["build", "build-result"], default="build")
    parser.add_argument("--case", default="/input/case.json")
    parser.add_argument("--outdir", default="/app/output")
    parser.add_argument("--paper-index", "--index", default="/app/work/paper_index.json")
    parser.add_argument("--template", required=True)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--out", default="/app/output/presentation.pptx", help="editable .pptx")
    parser.add_argument("--content-map", help="default: content_map.json next to output")
    args = parser.parse_args()
    try:
        if args.action == "build-result":
            summary = build_result(args.template, args.plan, args.paper_index, args.case, args.outdir)
        else:
            report = build_paper_deck(args.template, args.plan, args.out, args.content_map)
            summary = dict(status="built", slides=len(report["slides"]),
                           warnings=[dict(w, page=r["page"]) for r in report["slides"]
                                     for w in r["warnings"] + r["exceptions"]])
    except (ValueError, KeyError, OSError, TypeError) as exc:
        summary = dict(status="failed", errors=[str(exc)])
    print(json.dumps(summary, separators=(",", ":")))
    return int(summary["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
