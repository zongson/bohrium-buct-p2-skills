"""Execute a page plan against a real target presentation and emit an audit map."""
import argparse
from copy import deepcopy
from io import BytesIO
import json
import math
from pathlib import Path
import re
import tempfile
import uuid

import pptx
from pptx import Presentation
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt
from PIL import Image

if __package__:
    from . import inspect_ppt_and_sources as src
    from . import verify_and_render_ppt as audit
else:
    import inspect_ppt_and_sources as src
    import verify_and_render_ppt as audit


def normalize_page(raw):
    page = dict(raw)
    for name, aliases in {
        "page": ("slide",), "title": ("heading",), "notes": ("speaker_notes",),
        "bullets": ("points", "items"), "images": ("figures",), "tables": ("table",),
        "layout_index": ("layout_idx", "layout")
    }.items():
        for key in aliases:
            if name not in page and key in page:
                page[name] = page[key]
    index = page.get("layout_index")
    if isinstance(index, str) and not index.strip().isdigit():
        page.setdefault("layout_name", page.pop("layout_index"))
    for name in ("images", "tables", "texts"):
        items = page.get(name) or []
        if not isinstance(items, list):
            items = [items]
        if name == "tables" and items and isinstance(items[0], list):
            if not items[0] or not isinstance(items[0][0], list):
                items = [items]
        field = {"images": "path", "tables": "rows", "texts": "text"}[name]
        page[name] = [v if isinstance(v, dict) else {field: v} for v in items]
    return page


def page_role(page, n):
    blocks = len(page["texts"]) + bool(page.get("body") or page.get("bullets"))
    images, tables = len(page["images"]), len(page["tables"])
    if blocks + images + tables >= 2:
        if images == blocks == 1 and not tables and len(str(page.get("bullets", ""))) < 100:
            return "picture_caption"
        return "two_column"
    if tables:
        return "table"
    if images:
        return "picture_caption"
    if re.search(r"conclu|summary|takeaways|结论|总结|展望", str(page.get("title")), re.I):
        return "conclusion"
    if not blocks:
        return "cover" if n == 1 or page.get("subtitle") else "section"
    return "content"


def resolve_layout(deck, page, recommendations, n, warnings):
    role = page_role(page, n)
    master, index, name = page.get("master_index"), page.get("layout_index"), page.get("layout_name")
    if index is not None or name is not None:
        for i, base in enumerate(deck.slide_masters):
            if master is not None and str(master) != str(i):
                continue
            for j, layout in enumerate(base.slide_layouts):
                if ((index is None or str(index).strip() == str(j)) and
                        (name is None or str(name).strip().casefold() == layout.name.casefold())):
                    return i, j, layout
    choice = recommendations.get(name if isinstance(name, str) else "", recommendations[role])
    i, j = choice["master_index"], choice["layout_index"]
    if index is not None or name is not None or (master is not None and str(master) != str(i)):
        warnings.append(dict(code="layout_fallback", requested=[master, index, name],
                             selected=[i, j, choice["layout_name"]]))
    return i, j, deck.slide_masters[i].slide_layouts[j]


def migration_plan(starter, draft, recommendations):
    """Keep extracted originals beside the draft so subsequent --plan runs can reuse them."""
    draft = Path(draft).resolve()
    assets = draft.with_name(draft.stem + "_assets")
    draft.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=draft.parent) as work:
        source = src.inspect_ppt(starter, work)
        for slide in source["slides"]:
            for shape in src.flatten(slide["shapes"]):
                if "path" in shape:
                    original = Path(shape["path"])
                    assets.mkdir(exist_ok=True)
                    dest = assets / original.name
                    original.replace(dest)
                    shape["path"] = dest.relative_to(draft.parent).as_posix()
    plan = dict(sources=[str(starter)], slides=[], source_sha256=source["sha256"])
    for row in source["slides"]:
        n = row["page"]
        page = dict(page=n, notes=row["notes"], evidence=dict(source=str(starter), page=n),
                    images=[], tables=[], texts=[], warnings=[])
        for shape in src.flatten(row["shapes"]):
            kind = shape.get("type")
            if kind in src.LATENT:
                continue
            if "rows" in shape:
                page["tables"].append(dict(rows=shape["rows"], merges=shape["merges"]))
            elif "path" in shape:
                page["images"].append(dict(path=shape["path"], alt=shape["alt"]))
                if any(shape["crop"]):
                    page["warnings"].append(dict(code="crop_reset", shape=shape["name"]))
            elif shape.get("text", "").strip():
                paragraphs = shape["paragraphs"]
                if (kind in src.TITLES or shape.get("inferred_title")) and "title" not in page:
                    page["title"] = shape["text"]
                    if shape.get("inferred_title"):
                        page["warnings"].append(dict(code="inferred_title", shape=shape["name"]))
                elif kind == "SUBTITLE" and "subtitle" not in page:
                    page["subtitle"] = shape["text"]
                elif "bullets" not in page:
                    page["bullets"] = paragraphs
                else:
                    page["texts"].append(dict(text=paragraphs))
            elif "limitation" in shape or not kind or ("text" not in shape and "CHART" in shape["shape_type"]):
                page["warnings"].append(dict(code="unmigrated_shape", shape=shape["name"],
                                             detail=shape.get("limitation", shape["shape_type"])))
        choice = recommendations[page_role(page, n)]
        page.update({k: choice[k] for k in ("master_index", "layout_index", "layout_name")})
        plan["slides"].append(page)
    src.write_json(draft, plan)
    return plan


def fit_image(pixels, box):
    x, y, w, h = box
    scale = min(w / pixels[0], h / pixels[1])
    a, b = [max(1, round(v * scale)) for v in pixels]
    return (x + (w-a)//2, y + (h-b)//2, a, b)


def remove(shape):
    shape.element.getparent().remove(shape.element)


def bind_object(shape, ph):
    if ph is not None:
        nv = shape.element.xpath("./*/p:nvPr")[0]
        nv.insert(0, deepcopy(ph.element.xpath("./*/p:nvPr/p:ph")[0]))
        remove(ph)


def choose(slide, used, role, idx):
    types = dict(title=src.TITLES, subtitle={"SUBTITLE", "BODY"}, body=src.BODY,
                 picture=src.PICTURE | {"OBJECT"}, table={"TABLE", "OBJECT"})
    candidates = [s for s in slide.placeholders if s.placeholder_format.idx not in used
                  and src.kind(s) not in src.LATENT]
    if idx is not None:
        return next((s for s in candidates if str(s.placeholder_format.idx) == str(idx)), None)
    if role in ("picture", "table"):
        candidates.sort(key=lambda s: src.kind(s) == "OBJECT")
    return next((s for s in candidates if src.kind(s) in types[role]), None)


def requests(page):
    for role in ("title", "subtitle", "body"):
        value = page.get(role, page.get("bullets") if role == "body" else None)
        if value is not None:
            yield role, value if isinstance(value, dict) else {"text": value}
    placeholders = page.get("placeholders") or {}
    entries = placeholders.items() if isinstance(placeholders, dict) else (
        (v.get("idx"), v) for v in placeholders if isinstance(v, dict))
    for idx, value in entries:
        item = value if isinstance(value, dict) else {"text": value}
        yield item.get("role", "body"), dict(item, idx=idx)
    for key, role in (("texts", "body"), ("images", "picture"), ("tables", "table")):
        for item in page[key]:
            yield role, item


def readable_size(value, floor, warnings, **where):
    try:
        size = float(value)
        if math.isfinite(size) and floor <= size <= 400:
            return size
    except (ValueError, TypeError):
        pass
    warnings.append(dict(code="font_clamped", requested=value, applied=floor, **where))
    return floor


def fit_text(frame, width, height, defaults, warnings, **where):
    problem = src.estimate(frame, width, height, defaults)
    if not problem:
        return
    sizes = [p.font.size.pt if p.font.size else defaults(p.level) for p in frame.paragraphs]
    ceiling = problem["suggested_pt"]
    if ceiling < max(sizes):
        for para, size in zip(frame.paragraphs, sizes):
            if size > ceiling:
                para.font.size = Pt(ceiling)
        warnings.append(dict(code="font_reduced", applied=ceiling, **where))
        problem = src.estimate(frame, width, height, defaults)
    if problem:
        warnings.append(dict(problem, **where))


def set_text(shape, item, warnings):
    tf = shape.text_frame
    tf.clear()
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.NONE
    content = item.get("text", item.get("bullets", item.get("points", item.get("items"))))
    if isinstance(content, str):
        content = content.split("\n")
    for k, val in enumerate(content if isinstance(content, list) else [content]):
        entry = val if isinstance(val, dict) else {"text": val}
        p = tf.paragraphs[0] if not k else tf.add_paragraph()
        try:
            p.level = min(8, max(0, int(entry.get("level", 0))))
        except (ValueError, TypeError):
            warnings.append(dict(code="invalid_level", shape=shape.name))
        p.text = "" if entry.get("text") is None else str(entry["text"])
        pt = entry.get("font_pt", item.get("font_pt"))
        inherited = src.inherited_pt(shape, p.level)
        if pt is not None or inherited < 12:
            p.font.size = Pt(readable_size(inherited if pt is None else pt, 12, warnings, shape=shape.name))
    fit_text(tf, shape.width, shape.height, lambda level: src.inherited_pt(shape, level),
             warnings, shape=shape.name)


def add_table(slide, item, box, ph, warnings):
    rows = item.get("rows")
    if not rows or not all(isinstance(row, list) for row in rows) or not any(rows):
        warnings.append(dict(code="invalid_table"))
        return None
    cols = max(map(len, rows))
    if any(len(row) != cols for row in rows):
        warnings.append(dict(code="ragged_table_padded"))
    pt = readable_size(item.get("font_pt", 16), 12, warnings, role="table")
    shape = slide.shapes.add_table(len(rows), cols, *box)
    bind_object(shape, ph)
    table = shape.table
    for region in item.get("merges", []):
        try:
            i, j, end_i, end_j = region
            if 0 <= i <= end_i < len(rows) and 0 <= j <= end_j < cols:
                table.cell(i, j).merge(table.cell(end_i, end_j))
                continue
        except (ValueError, TypeError, IndexError):
            pass
        warnings.append(dict(code="invalid_table_merge", region=region))
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            cell = table.cell(i, j)
            cell.text = str(value)
            for para in cell.text_frame.paragraphs:
                para.font.size = Pt(pt)
            if not cell.is_spanned:
                width = sum(table.columns[k].width for k in range(j, j+cell.span_width))
                height = sum(table.rows[k].height for k in range(i, i+cell.span_height))
                fit_text(cell.text_frame, width, height, lambda _: pt, warnings, cell=[i, j], shape=shape.name)
    return shape


def template_footers(deck):
    rules = {}
    for slide in deck.slides:
        rule = {src.kind(s): s.text for s in slide.placeholders
                if src.kind(s) in src.LATENT and s.has_text_frame and s.text.strip()}
        rules.setdefault(slide.slide_layout.part, []).append(rule)
    return rules


def add_footers(slide, plan, n, number, rules, exceptions):
    layout = slide.slide_layout
    examples = rules.get(layout.part, [])
    baseline = examples or [r for group in rules.values() for r in group]
    values = {}
    for role in sorted(src.LATENT):
        choices = {r.get(role) for r in baseline}
        if role == "SLIDE_NUMBER":
            choices = {bool(v) for v in choices}
        if len(choices) > 1:
            exceptions.append(dict(code="ambiguous_template_footer", role=role))
        elif choices:
            values[role] = choices.pop()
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


def placements(slide, page, w, h, warnings, exceptions):
    reserved, slots, flow = set(), [], []
    for role, item in requests(page):
        if role not in {"title", "subtitle", "body", "picture", "table"}:
            warnings.append(dict(code="unsupported_role", role=role))
            continue
        if role not in ("picture", "table") and not any(
                item.get(k) is not None and item.get(k) != [] and str(item.get(k)).strip()
                for k in ("text", "bullets", "points", "items")):
            warnings.append(dict(code="empty_text", role=role))
            continue
        idx = item.get("idx")
        box = item.get("box", item.get("box_in"))
        if box is not None:
            try:
                box = [Inches(float(x)) for x in box]
                if len(box) != 4 or min(box[2:]) <= 0:
                    box = None
            except (TypeError, ValueError, OverflowError):
                box = None
            if box is None:
                warnings.append(dict(code="invalid_box", role=role))
        ph = choose(slide, reserved, role, idx) if box is None or idx is not None else None
        if ph is not None:
            reserved.add(ph.placeholder_format.idx)
        else:
            exceptions.append(dict(code="no_placeholder", role=role, idx=idx))
        if box is not None:
            if ph is not None:
                exceptions.append(dict(code="geometry_override", role=role, idx=idx))
        else:
            if ph is not None:
                box = src.geometry(ph)
                if None in box or min(box[2:]) <= 0:
                    box = None
            if box is None:
                exceptions.append(dict(code="safe_area_fallback", role=role, idx=idx))
                if role == "title":
                    box = [round(x) for x in (.06*w, .05*h, .88*w, .14*h)]
            if role != "title":
                flow.append(len(slots))
        slots.append([role, item, ph, box])

    # Split the available body area when a layout cannot accommodate every block.
    if any(slots[k][3] is None for k in flow):
        titles = [box for role, _, _, box in slots if role == "title"]
        top = max([.06*h] + [y+height+.02*h for _, y, _, height in titles])
        bottom = .88*h
        if top > .65*h:
            top, bottom = .06*h, min(box[1] for box in titles) - .02*h
        cols = math.ceil(math.sqrt(len(flow)))
        rows = math.ceil(len(flow)/cols)
        gap = .015*h
        width = (.88*w - (cols-1)*gap)/cols
        height = (max(.15*h, bottom-top) - (rows-1)*gap)/rows
        for pos, k in enumerate(flow):
            row, col = divmod(pos, cols)
            span = cols-col if pos == len(flow)-1 else 1
            slots[k][3] = [round(x) for x in (.06*w+col*(width+gap), top+row*(height+gap),
                                              span*(width+gap)-gap, height)]
        warnings.append(dict(code="body_grid", rows=rows, columns=cols))
    return slots


def build_page(deck, page, plan, base, n, rules, recommendations):
    used, exceptions, warns, objects = set(), [], list(page.get("warnings", [])), []
    i, j, layout = resolve_layout(deck, page, recommendations, n, warns)
    slide = deck.slides.add_slide(layout)
    for role, item, ph, box in placements(slide, page, deck.slide_width, deck.slide_height, warns, exceptions):
        obj = dict(role=role, idx=ph.placeholder_format.idx if ph is not None else None)
        if role == "picture":
            try:
                data = (Path(base) / item["path"]).read_bytes()
                with Image.open(BytesIO(data)) as im:
                    pixels = im.size
                shape = slide.shapes.add_picture(BytesIO(data), *fit_image(pixels, box))
            except (OSError, KeyError, TypeError, ValueError, NotImplementedError) as exc:
                warns.append(dict(code="picture_skipped", detail=str(exc)))
                continue
            bind_object(shape, ph)
            obj.update(path=item["path"], sha256=src.digest(data), pixels=list(pixels),
                       container_emu=box, reference=item.get("reference"))
            if item.get("alt"):
                shape.element.xpath("./*/p:cNvPr")[0].set("descr", item["alt"])
        elif role == "table":
            shape = add_table(slide, item, box, ph, warns)
            if shape is None:
                continue
            obj.update(rows=[[c.text for c in r.cells] for r in shape.table.rows],
                       merges=src.table_merges(shape.table), reference=item.get("reference"))
        else:
            shape = ph if ph is not None else slide.shapes.add_textbox(*box)
            if not shape.has_text_frame:
                warns.append(dict(code="text_fallback", idx=obj["idx"]))
                shape = slide.shapes.add_textbox(*box)
                obj["idx"] = None
            if src.geometry(shape) != box:
                shape.left, shape.top, shape.width, shape.height = box
            set_text(shape, item, warns)
            obj.update(text=shape.text)
        if obj["idx"] is not None:
            used.add(obj["idx"])
        obj.update(shape_id=shape.shape_id, box_emu=src.geometry(shape))
        objects.append(obj)
    for ph in list(slide.placeholders):
        if ph.placeholder_format.idx not in used:
            remove(ph)
    number = int(deck._element.get("firstSlideNum", "1")) + n - 1
    footers = add_footers(slide, plan, n, number, rules, exceptions)
    notes = page.get("notes") or ""
    if notes:
        tf = slide.notes_slide.notes_text_frame
        if tf is not None:
            tf.text = notes
        else:
            warns.append(dict(code="notes_placeholder_unavailable"))
    for key in ("notes", "evidence"):
        if not page.get(key):
            warns.append(dict(code="missing_" + key))
    return dict(page=n, source_page=page.get("page", n), master_index=i, layout_index=j, layout_name=layout.name,
                claim=page.get("claim", next((o["text"] for o in objects if o["role"] == "title"), "")),
                evidence=page.get("evidence"), notes=notes, objects=objects, footers=footers,
                changes=page.get("changes", []), uncertainty=page.get("uncertainty"),
                warnings=warns, exceptions=exceptions)


def adapt_deck(template, plan, output, content_map=None, base=None, *, migrate_from=None, plan_draft_out=None):
    """Build from a plan or migrate the source. Relative image paths use the plan's directory."""
    template, output = Path(template), Path(output)
    content_map = Path(content_map) if content_map else output.with_name("content_map.json")
    draft = Path(plan_draft_out or output.with_name("slide_plan_draft.json"))
    paths = [template, output, content_map]
    if migrate_from:
        paths.extend([Path(migrate_from), draft])
    elif not isinstance(plan, dict):
        paths.append(Path(plan))
    if len({p.resolve() for p in paths}) != len(paths) or output.suffix.lower() != ".pptx":
        raise ValueError("use distinct input and output paths with a .pptx deck")
    deck = Presentation(str(template))
    recommendations = src.recommended_layouts([
        dict(index=i, layouts=[src.describe_layout(layout, j) for j, layout in enumerate(m.slide_layouts)])
        for i, m in enumerate(deck.slide_masters)])
    if not recommendations:
        raise ValueError("template has no usable layouts")
    if migrate_from:
        plan = migration_plan(migrate_from, draft, recommendations)
        base = draft.parent
    elif not isinstance(plan, dict):
        base = base or Path(plan).parent
        plan = src.read_json(plan)
    rules = template_footers(deck)
    warnings = src.detach_samples(deck)
    report = dict(template=str(template.resolve()), template_sha256=src.digest(template.read_bytes()),
                  plan_sha256=src.digest(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()),
                  python_pptx=pptx.__version__, sources=plan.get("sources", []),
                  changes=plan.get("changes", []), slides=[], warnings=warnings)
    if migrate_from:
        report.update(plan_draft=str(draft), source_sha256=plan["source_sha256"])
    for n, raw in enumerate(plan.get("slides") or [], 1):
        page = build_page(deck, normalize_page(raw), plan, base or ".", n, rules, recommendations)
        report["slides"].append(page)
        warnings.extend(dict(w, page=n) for w in page["warnings"] + page["exceptions"])
    if not migrate_from and not any(p["objects"] or p["notes"] for p in report["slides"]):
        raise ValueError("plan has no writable content")
    output.parent.mkdir(parents=True, exist_ok=True)
    deck.save(str(output))
    report["deck_sha256"] = src.digest(output.read_bytes())
    src.write_json(content_map, report)
    return report


def build_result(case, deck, content_map, output, template=None, verification=None, extra=None):
    """Use the case as authority. Only link previews verified for this deck."""
    case = src.read_json(case) if not isinstance(case, dict) else case
    root, deck = Path(output).resolve().parent, Path(deck).resolve()
    content_map = Path(content_map).resolve()
    mapping = src.read_json(content_map)
    fields = audit.contract_fields(case["output_contract"])
    if not fields or not audit.present(case.get("case_id")):
        raise ValueError("case_id and output_contract are required")
    template = template or mapping["template"]
    structure = audit.verify_deck(template, deck, mapping)
    warnings = mapping.get("warnings", []) + structure["warnings"]
    errors, limits = list(structure["errors"]), list(structure["limitations"])
    verification = Path(verification or root/"verification.json")
    render = {}
    if verification.is_file():
        checked = src.read_json(verification)
        if checked.get("deck_sha256") == src.digest(deck.read_bytes()):
            render = checked.get("render", {})
            errors.extend(render.get("errors", []))
            warnings.extend(render.get("warnings", []))
            limits.extend(render.get("limitations", []))
        else:
            limits.append("Ignored verification for an earlier deck.")
    if not render:
        limits.append("No render verification for this deck.")

    def artifact(key):
        if not render.get(key):
            return None
        path = Path(render[key]).resolve()
        if path.is_relative_to(root) and path.is_file() and src.digest(path.read_bytes()) == render.get(key+"_sha256"):
            return str(path)
        errors.append(dict(code="unverified_artifact", field=key))
        return None

    pdf, sheet = artifact("pdf"), artifact("contact_sheet")
    if not pdf or not sheet:
        limits.append("PDF or contact sheet unavailable. Run verify after export.")
    pages = mapping["slides"]
    inherited = not any(e["code"] in {"invalid_input", "master_count", "master_or_theme_changed",
                        "layout_count", "layout_changed", "layout_mismatch", "layout_inheritance",
                        "template_hash", "canvas_size", "page_error", "page_mapping"} for e in structure["errors"])
    evidence = dict(verified=inherited, template_sha256=mapping["template_sha256"],
                    layouts=[{k: p[k] for k in ("page", "master_index", "layout_index", "layout_name")}
                             for p in pages])
    per_page = [{k: p.get(k) for k in ("page", "source_page", "claim", "evidence", "notes",
                "master_index", "layout_index", "layout_name", "changes", "warnings", "exceptions")}
                for p in pages]
    count = len(Presentation(str(deck)).slides)
    preview_state = render.get("render_status", "unavailable")
    checks = dict(structure=structure["status"], master_inheritance=evidence,
                  render_status=preview_state, errors=errors)
    result = dict(extra or {})
    result.update(case_id=case["case_id"], status="failed" if errors else "partial" if limits else "passed",
                  editable_source=str(deck), pptx_path=str(deck), pdf_path=pdf, contact_sheet_path=sheet,
                  export_artifact=pdf, slide_count=count, master_inheritance=evidence,
                  content_map=per_page, compliance_checks=checks, render_status=preview_state,
                  warnings=warnings, limitations=limits, errors=errors,
                  exceptions=[dict(issue, page=p["page"]) for p in pages for issue in p["exceptions"]] + limits)
    aliases = dict(pptx=str(deck), presentation=str(deck), presentation_path=str(deck),
                   pdf=pdf, contact_sheet=sheet, slide_contact_sheet=sheet, slide_contact_sheet_path=sheet,
                   page_count=count, num_slides=count, content_map_path=str(content_map),
                   template_inheritance=evidence, changes=mapping.get("changes", []),
                   sources=mapping.get("sources", []),
                   artifacts=dict(pptx=str(deck), pdf=pdf, contact_sheet=sheet))
    contract = case["output_contract"]
    schema = contract.get("properties", contract.get("fields", contract)) if isinstance(contract, dict) else contract
    if isinstance(schema, list):
        schema = {f.get("name", f.get("field")): f for f in schema if isinstance(f, dict)}
    for field in fields:
        if field in aliases:
            result[field] = aliases[field]
        spec = schema.get(field)
        kind = spec.get("type") if isinstance(spec, dict) else spec
        if field == "content_map" and kind in ("path", "file", "string"):
            result[field] = str(content_map)
        elif field == "content_map" and kind == "object":
            result[field] = dict(slides=per_page)
        elif field == "export_artifact" and kind in ("array", "list"):
            result[field] = [p for p in (pdf, sheet) if p]
        elif field == "export_artifact" and kind == "object":
            result[field] = dict(pdf=pdf, contact_sheet=sheet)
    if isinstance(contract, dict) and contract.get("additionalProperties") is False:
        allowed = set(schema) | set(fields) | {"case_id"}
        result = {k: v for k, v in result.items() if k in allowed}
    check = audit.validate_result(case, result, root)
    if check["errors"]:
        errors.extend(dict(code="contract", detail=e) for e in check["errors"])
        if "status" in result:
            result["status"] = "failed"
    src.write_json(output, result)
    return dict(status="failed" if errors else result.get("status", check["status"]),
                result=str(output), slide_count=count, render_status=preview_state,
                errors=errors[:10], warning_count=len(warnings))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["result"], nargs="?")
    parser.add_argument("--template")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan")
    mode.add_argument("--migrate-from")
    parser.add_argument("--plan-draft-out", help="default: slide_plan_draft.json next to output")
    parser.add_argument("--out", help="editable .pptx, or result.json for the result command")
    parser.add_argument("--content-map", help="default: content_map.json next to deck")
    parser.add_argument("--case", default="/input/case.json")
    parser.add_argument("--deck", help="existing deck for result command")
    parser.add_argument("--result-out", help="optional result.json path")
    parser.add_argument("--verification", help="default: verification.json next to result")
    parser.add_argument("--fields-json", help="additional case-specific result fields")
    args = parser.parse_args()
    try:
        if not args.action and (not args.template or not args.out or not (args.plan or args.migrate_from)):
            parser.error("provide --template, --out and either --plan or --migrate-from")
        deck = Path(args.deck or "/app/output/presentation.pptx") if args.action else Path(args.out)
        mapping = Path(args.content_map or deck.with_name("content_map.json"))
        result = args.result_out
        if args.action and not result:
            result = args.out or deck.with_name("result.json")
        if result:
            protected = [deck, mapping, args.template, args.case, args.plan, args.migrate_from, args.fields_json,
                         args.verification or Path(result).with_name("verification.json")]
            if args.migrate_from:
                protected.append(args.plan_draft_out or deck.with_name("slide_plan_draft.json"))
            if Path(result).suffix.lower() != ".json" or Path(result).resolve() in {
                    Path(p).resolve() for p in protected if p}:
                raise ValueError("result needs a distinct JSON output path")
        if not args.action:
            report = adapt_deck(args.template, args.plan, deck, mapping,
                                migrate_from=args.migrate_from, plan_draft_out=args.plan_draft_out)
            summary = dict(status="built", deck=str(deck), content_map=str(mapping),
                           plan_draft=report.get("plan_draft"), slide_count=len(report["slides"]),
                           warning_count=len(report["warnings"]), warnings=report["warnings"][:10])
        if result:
            summary = build_result(args.case, deck, mapping, result, args.template, args.verification,
                                   src.read_json(args.fields_json) if args.fields_json else None)
    except Exception as exc:
        summary = dict(status="failed", errors=[str(exc)])
    print(json.dumps(summary, separators=(",", ":")))
    return int(summary["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
