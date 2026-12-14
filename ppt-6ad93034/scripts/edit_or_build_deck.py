"""Execute a page plan against a real target presentation and emit an audit map."""
import argparse
import sys
sys.dont_write_bytecode = True
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import uuid

from zipfile import ZipFile, ZIP_DEFLATED
from pptx.opc.packuri import PackURI
import pptx
from pptx import Presentation
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt
from PIL import Image

if __package__:
    from . import inspect_workorder_and_deck as src
else:
    import inspect_workorder_and_deck as src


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


def normalize(data):
    item = dict(data)
    for names in ("page slide slide_index", "op action type", "match_text old old_text find",
                  "text new new_text replace", "notes speaker_notes", "layout_index layout_idx layout",
                  "bullets points items"):
        key, *aliases = names.split()
        for alias in aliases:
            if alias == "slide" and isinstance(item.get(alias), dict):
                continue
            if key not in item and alias in item:
                item[key] = item[alias]
    if isinstance(item.get("page"), str) and item["page"].isdigit():
        item["page"] = int(item["page"])
    return item


def resolve_layout(deck, page, warnings):
    from difflib import get_close_matches
    i = page.get("master_index", 0)
    if not isinstance(i, int) or not 0 <= i < len(deck.slide_masters):
        warnings.append(dict(code="master_fallback", requested=i, selected=0))
        i = 0
    layouts = deck.slide_masters[i].slide_layouts
    j = page.get("layout_index")
    if str(j).isdigit() and int(j) < len(layouts):
        return i, int(j), layouts[int(j)]
    name = str(page.get("layout_name") or j or "").strip()
    names = {layout.name.casefold(): k for k, layout in enumerate(layouts)}
    match = get_close_matches(name.casefold(), names, n=1, cutoff=.65)
    k = names[match[0]] if match else min(1, len(layouts)-1)
    if name != layouts[k].name:
        warnings.append(dict(code="layout_fallback", requested=name, selected=layouts[k].name))
    return i, k, layouts[k]


def fit_image(pixels, box):
    x, y, w, h = box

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


def requests(page):
    for role in ("title", "subtitle", "body"):
        value = page.get(role, page.get("bullets") if role == "body" else None)
        if value is not None:
            yield role, value if isinstance(value, dict) else {"text": value}
    for idx, value in page.get("placeholders", {}).items():
        item = value if isinstance(value, dict) else {"text": value}
        yield item.get("role", "body"), dict(item, idx=int(idx))
    for key, role in (("texts", "body"), ("images", "picture"), ("tables", "table")):
        for item in page.get(key, []):
            yield role, item


def set_text(shape, item, floor, warnings):
    tf = shape.text_frame
    tf.clear()
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.NONE
    content = item.get("text", item.get("bullets"))
    if isinstance(content, str):
        content = content.split("\n")
    if not isinstance(content, list) or not content:
        warnings.append(dict(code="empty_text"))
        content = [""]
    for k, val in enumerate(content):
        entry = val if isinstance(val, dict) else {"text": val}
        p = tf.paragraphs[0] if not k else tf.add_paragraph()
        p.level = entry.get("level", 0)
        p.text = str(entry["text"])
        pt = entry.get("font_pt", item.get("font_pt"))
        if pt is not None and float(pt) < floor:
            warnings.append(dict(code="font_floor", requested=pt, selected=floor))
            pt = floor
        if pt is not None or src.inherited_pt(shape, p.level) < floor:
            p.font.size = Pt(float(pt or floor))
    return src.estimate(tf, shape.width, shape.height, lambda level: src.inherited_pt(shape, level), floor)


def add_table(slide, item, box, ph, warnings):
    rows = item["rows"]
    if not rows or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
        warnings.append(dict(code="table_padded"))
        width = max([1] + [len(row) for row in rows])
        rows = item["rows"] = [list(row) + [""]*(width-len(row)) for row in rows or [[]]]
    pt = float(item.get("font_pt", 16))
    if pt < 12:
        warnings.append(dict(code="font_floor", requested=pt, selected=12))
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


def build_page(deck, page, plan, base, n, rules):
    page = normalize(page)
    warns = []
    i, j, layout = resolve_layout(deck, page, warns)
    slide = deck.slides.add_slide(layout)
    if "_new_id" in page:
        deck.slides._sldIdLst[-1].set("id", str(page["_new_id"]))
        slide.part.partname = PackURI("/ppt/slides/slide%d.xml" % page["_part_number"])
    used, exceptions, objects = set(), [], []
    w, h = deck.slide_width, deck.slide_height
    for role, item in requests(page):
        item = normalize(item)
        idx = item.get("idx")
        box = item.get("box", item.get("box_in"))
        ph = choose(slide, used, role, idx) if box is None or idx is not None else None
        if idx is not None and ph is None:
            warns.append(dict(code="placeholder_fallback", idx=idx))
            ph = choose(slide, used, role, None)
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
            warns.append(dict(code="invalid_box", requested=box))
            continue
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
            if item.get("alt"):
                shape.element.xpath("./*/p:cNvPr")[0].set("descr", item["alt"])
        elif role == "table":
            shape = add_table(slide, item, box, ph, warns)
            obj.update(rows=[[str(v) for v in row] for row in item["rows"]], reference=item.get("reference"))
        else:
            shape = ph if ph is not None else slide.shapes.add_textbox(*box)
            if not shape.has_text_frame:
                warns.append(dict(code="textbox_fallback", idx=idx))
                shape = slide.shapes.add_textbox(*box)
            if ph is None and role == "title":
                shape.name = "Slide title"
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
    footers = add_footers(slide, plan, n, number, rules, exceptions)
    notes = page.get("notes", "")
    if notes:
        slide.notes_slide.notes_text_frame.text = notes
    for key in ("notes", "evidence"):
        if not page.get(key):
            warns.append(dict(code="missing_" + key))
    return dict(page=n, master_index=i, layout_index=j, layout_name=layout.name,
                claim=page.get("claim", next((o["text"] for o in objects if o["role"] == "title"), "")),
                evidence=page.get("evidence"), notes=notes, objects=objects, footers=footers,
                changes=page.get("changes", []), uncertainty=page.get("uncertainty"),
                warnings=warns, exceptions=exceptions)



def paragraphs(frame, text):
    """Keep paragraph and run properties, including hyperlink and language metadata."""
    from difflib import SequenceMatcher
    values = text if isinstance(text, list) else str(text).replace("\r\n", "\n").split("\n")
    if not values:
        values = [""]
    old = list(frame.paragraphs)
    for _ in range(len(values) - len(old)):
        old[-1]._p.addnext(deepcopy(old[-1]._p))
    for p in old[len(values):]:
        p._p.getparent().remove(p._p)
    for p, value in zip(frame.paragraphs, values):
        value = str(value)
        if p.text == value:
            continue
        if p._p.xpath("./a:fld"):
            return "dynamic fields require an explicit run_index"
        runs = list(p.runs)
        if not runs:
            p.text = value
            continue
        # A soft break belongs to the paragraph, not to an a:t element.
        if p._p.xpath("./a:br") or "\v" in value:
            groups = [[]]
            for node in p._p:
                if node.tag == qn("a:br"):
                    groups.append([])
                if node.tag == qn("a:r"):
                    groups[-1].append(node)
            pieces = value.split("\v")
            if len(pieces) != len(groups):
                return "preserve soft breaks or use an explicit run_index"
            for nodes, piece in zip(groups, pieces):
                if not nodes and piece:
                    return "empty soft-break line has no run"
                if nodes:
                    distribute(nodes, piece, SequenceMatcher)
        else:
            distribute([r._r for r in runs], value, SequenceMatcher)


def distribute(nodes, value, matcher):
    before = "".join(node.text for node in nodes)
    owners = [idx for idx, node in enumerate(nodes) for _ in node.text]
    owners.append(owners[-1] if owners else 0)
    chunks = [""] * len(nodes)
    for tag, a, b, c, d in matcher(None, before, value, autojunk=False).get_opcodes():
        if tag == "delete":
            continue
        for offset, ch in enumerate(value[c:d]):
            index = a + offset * (b-a) // (d-c)
            chunks[owners[index]] += ch
    for node, new in zip(nodes, chunks):
        if node.text != new:
            node.text = new


def descendants(shapes):
    for shape in shapes:
        yield shape
        if hasattr(shape, "shapes"):
            yield from descendants(shape.shapes)


def target_shape(slide, op):
    role = op.get("role")
    needle = str(op.get("match_text", "")).strip()
    explicit = any(k in op for k in ("shape_id", "shape_name", "idx"))
    if not (role or needle or explicit):
        return None
    hits = []
    for shape in descendants(slide.shapes):
        kind = src.kind(shape)
        if ("shape_id" in op and str(shape.shape_id) != str(op["shape_id"]) or
                "shape_name" in op and shape.name != op["shape_name"] or
                "idx" in op and (not kind or str(shape.placeholder_format.idx) != str(op["idx"]))):
            continue
        title = kind in src.TITLES or shape.name.casefold() in {"title", "slide title"}
        roles = {"title": title, "table": shape.has_table or kind == "TABLE",
                 "image": shape.element.tag == qn("p:pic") or kind in {"PICTURE", "BITMAP"},
                 "body": shape.has_text_frame and not title and kind not in src.LATENT}
        if role and not roles.get(role):
            continue
        rank = int(role == "body" and kind not in {"BODY", "OBJECT", "VERTICAL_BODY"})
        if not needle:
            hits.append((rank, shape, None))
            continue
        if shape.has_table:
            cells = (([i, j], c.text) for i, row in enumerate(shape.table.rows)
                     for j, c in enumerate(row.cells))
        else:
            cells = [(None, getattr(shape, "text", ""))]
        for cell, value in cells:
            if needle in value.strip() and ("cell" not in op or list(op["cell"]) == cell):
                hits.append((2 * int(needle != value.strip()) + rank, shape, cell))
    best = min((h[0] for h in hits), default=None)
    matches = [(shape, cell) for rank, shape, cell in hits if rank == best]
    if len(matches) != 1:
        return None
    shape, cell = matches[0]
    if cell is not None:
        op["cell"] = cell
    return shape


def update_text(shape, op):
    if shape.has_table and "cell" not in op and len(shape.table.rows) == len(shape.table.columns) == 1:
        op["cell"] = [0, 0]
    if "cell" in op:
        i, j = op["cell"]
        if min(i, j) < 0:
            return "invalid cell"
        frame = shape.table.cell(i, j).text_frame
    elif shape.has_text_frame:
        frame = shape.text_frame
    else:
        return "target has no editable text"
    value = op.get("text", op.get("bullets"))
    if value is None:
        return "missing replacement text"
    if any(k in op for k in ("old", "old_text", "find")) or op["op"] == "replace_text":
        needle = str(op.get("match_text", "")).strip()
        if needle and isinstance(value, str) and "run_index" not in op and "paragraph_index" not in op:
            value = frame.text.replace(needle, value)
    if "paragraph_index" in op or "run_index" in op:
        i = op.get("paragraph_index", 0)
        if i < 0 or op.get("run_index", 0) < 0:
            return "negative paragraph/run index"
        p = frame.paragraphs[i]
        if "run_index" in op:
            p.runs[op["run_index"]].text = value
        else:
            if "\n" in value or "\v" in value or p._p.xpath("./a:fld|./a:br"):
                return "select individual runs for multiline/field edits"
            if p.runs:
                from difflib import SequenceMatcher
                distribute([r._r for r in p.runs], value, SequenceMatcher)
            else:
                p.add_run().text = value
    else:
        return paragraphs(frame, value)


def update_picture(slide, op, base, current):
    box = op.get("box_in", op.get("box"))
    if box is not None:
        box = [Inches(float(x)) for x in box]
    elif current is not None:
        box = src.geometry(current)
    else:
        return "insertion requires box_in or a placeholder"
    if len(box) != 4 or min(box[2:]) <= 0:
        return "invalid picture dimensions"
    data = (Path(base) / op["path"]).read_bytes()
    with Image.open(BytesIO(data)) as im:
        fitted = fit_image(im.size, box)
    if current is None:
        shape = slide.shapes.add_picture(BytesIO(data), *fitted)
    elif current.element.tag == qn("p:pic"):
        shape = current
        blip = shape.element.xpath("./p:blipFill/a:blip")[0]
        old = blip.get(qn("r:embed"))
        if old is None or blip.get(qn("r:link")) or blip.xpath("./a:extLst//*[@r:embed or @r:link]"):
            return "linked pictures and alternate embedded renditions require explicit conversion"
        _, rid = slide.part.get_or_add_image_part(BytesIO(data))
        blip.set(qn("r:embed"), rid)
        if old != rid and not slide._element.xpath(f".//*[@r:embed='{old}' or @r:link='{old}' or @r:id='{old}']"):
            slide.part.drop_rel(old)
        for rect in shape.element.xpath("./p:blipFill/a:srcRect"):
            rect.getparent().remove(rect)
        shape.left, shape.top, shape.width, shape.height = fitted
    elif current.is_placeholder and current.has_text_frame and not current.text.strip():
        shape = slide.shapes.add_picture(BytesIO(data), *fitted)
        nv = shape.element.xpath("./*/p:cNvPr")[0]
        nv.set("id", str(current.shape_id))
        nv.set("name", current.name)
        current.element.addprevious(shape.element)
        bind_object(shape, current)
    else:
        return "expected picture or empty placeholder"
    if "alt" in op:
        shape.element.xpath("./*/p:cNvPr")[0].set("descr", op["alt"])
    return shape.shape_id


def delete_slide(deck, slide):
    root, ids = deck._element, deck.slides._sldIdLst
    node = next(n for n in ids if n.id == slide.slide_id)
    rid, sid = node.rId, node.id
    ids.remove(node)
    for ref in root.xpath(f"./p:custShowLst//p:sld[@r:id='{rid}'] | "
                          f".//*[local-name()='sectionLst']//*[local-name()='sldId'][@id='{sid}']"):
        ref.getparent().remove(ref)
    for show in root.xpath("./p:custShowLst/p:custShow[not(p:sldLst/p:sld)]"):
        show.getparent().remove(show)
    if root.xpath(f".//*[@r:id='{rid}']"):
        raise ValueError("slide still referenced in presentation")
    deck.part.drop_rel(rid)
    if slide.part in set(deck.part.package.iter_parts()):
        raise ValueError("cannot delete slide referenced by a retained slide or master")


def snapshot(starter, folder):
    data = Path(starter).read_bytes()
    dest = src.guard_output(folder / ("baseline-" + src.digest(data) + ".pptx"), folder, [starter])
    if not dest.exists():
        with dest.open("xb") as f:
            f.write(data)
    if dest.read_bytes() != data:
        raise ValueError("baseline snapshot mismatch")
    dest.chmod(0o444)
    return dest


def save_preserved(deck, source, dirty):
    # Use the saved package's reachable part set, but avoid reserializing any
    # untouched part. In particular, retain comments, extensions and namespace prefixes.
    raw, out = BytesIO(), BytesIO()
    deck.save(raw)
    with ZipFile(raw) as new, ZipFile(source) as old, ZipFile(out, "w", ZIP_DEFLATED) as merged:
        names = set(old.namelist())
        if len(set(new.namelist())) != len(new.namelist()):
            raise ValueError("part name collision")
        for name in new.namelist():
            use_old = name in names and name not in dirty
            merged.writestr(name, (old if use_old else new).read(name))
    return out.getvalue()


def mark(dirty, part, rels=True):
    path = Path(str(part.partname).lstrip("/"))
    dirty.add(path.as_posix())
    if rels:
        dirty.add((path.parent / "_rels" / (path.name + ".rels")).as_posix())


def edit_operations(deck, plan, base, dirty, warnings):
    # Operations address original 1-based pages across the whole batch. New slides
    # are assigned consecutive handles after the original page count.
    live = dict(enumerate(deck.slides, 1))
    original = {s.slide_id: n for n, s in live.items()}
    next_handle = len(live)
    sid = max(original, default=255)
    number = max([int(Path(s.part.partname).stem[5:]) for s in live.values()
                  if Path(s.part.partname).stem[5:].isdigit()] + [0])
    changes, added = [], {}
    ops = plan.get("ops", plan.get("operations"))
    if not isinstance(ops, list):
        warnings.append(dict(code="invalid_ops"))
        ops = []
    if __package__:
        from .diff_and_verify_deck import page_set
    else:
        from diff_and_verify_deck import page_set
    allowed = plan.get("allowed_pages", plan.get("target_pages"))
    if allowed is not None:
        allowed = page_set(allowed)
    locked = page_set(plan.get("locked_pages")) | page_set(plan.get("protected_pages"))
    def protected(h):
        return h in locked or (allowed is not None and h not in allowed)
    for index, raw in enumerate(ops):
        op = normalize(raw)
        action = op.get("op", "update_text")
        if action in ("replace_text", "set_text", "edit_text"):
            action = "update_text"
        if action == "update_text" and (op.get("role") == "notes" or "notes" in op and "text" not in op):
            action = "update_notes"
        if action in ("replace_image", "update_image") or (action == "update_text" and op.get("role") == "image"):
            action = "replace_or_insert_image"
        op.setdefault("op", action)
        handle = op.get("page")
        if action == "update_text" and op.get("role") == "table" and "cell" not in op:
            if "row" in op and ("column" in op or "col" in op):
                op["cell"] = [op["row"], op.get("column", op.get("col"))]
        def skip(reason):
            slide = live.get(handle) if isinstance(handle, int) else None
            warnings.append(dict(code="operation_skipped", index=index, page=handle, op=action,
                                 reason=reason, available=[src.describe_shape(s) for s in descendants(slide.shapes)]
                                 if slide else [], live_pages=list(live)))
        if action == "reorder_slides":
            order = op["order"]
            if (not isinstance(order, list) or not all(type(h) is int for h in order)
                    or len(order) != len(live) or set(order) != set(live)):
                skip("order must permute all live page handles")
                continue
            ids = deck.slides._sldIdLst
            nodes = {node.id: node for node in ids}
            current = {slide.slide_id: h for h, slide in live.items()}
            if ([current[node.id] for node in ids if protected(current[node.id])] !=
                    [h for h in order if protected(h)]):
                raise ValueError("protected slide reorder")
            for h in order:
                ids.append(nodes[live[h].slide_id])
            mark(dirty, deck.part)
            changes.append(dict(op=action, order=order))
            continue
        if action == "add_slide":
            page = op.get("spec", op.get("slide", op))
            if not isinstance(page, dict):
                page = op
            position = op.get("position", op.get("page", len(live)+1))
            if "after_page" in op:
                if op["after_page"] not in live:
                    skip("invalid after_page")
                    continue
                position = deck.slides.index(live[op["after_page"]]) + 2
            if type(position) is not int or not 1 <= position <= len(live)+1:
                skip("invalid insert position")
                continue
            if protected(position):
                raise ValueError("protected slide insertion")
            next_handle += 1
            sid += 1
            number += 1
            spec = dict(page, _new_id=sid, _part_number=number)
            added[sid] = build_page(deck, spec, plan, base, position, {})
            slide = live[next_handle] = deck.slides[-1]
            ids = deck.slides._sldIdLst
            ids.insert(position-1, ids[-1])
            mark(dirty, deck.part)
            changes.append(dict(op=action, handle=next_handle, slide_id=sid, position=position))
            continue
        if type(handle) is not int or handle not in live:
            skip("invalid or deleted page handle")
            continue
        if handle in original.values() and protected(handle):
            raise ValueError(f"protected slide {handle}")
        slide = live[handle]
        change = dict(op=action, handle=handle, slide_id=slide.slide_id)
        if action == "delete_slide":
            if len(live) == 1:
                skip("cannot delete last slide")
                continue
            delete_slide(deck, slide)
            del live[handle]
            mark(dirty, deck.part)
        elif action in ("update_text", "replace_or_insert_image"):
            shape = target_shape(slide, op)
            if shape is None and (action == "update_text" or any(
                    k in op for k in ("role", "match_text", "shape_id", "shape_name", "idx"))):
                skip("missing or ambiguous target; specify shape_id or cell")
                continue
            if action == "update_text":
                backup = deepcopy(shape.element)
                try:
                    reason = update_text(shape, op)
                except (IndexError, ValueError, TypeError, AttributeError) as exc:
                    reason = str(exc)
                if reason:
                    shape.element.getparent().replace(shape.element, backup)
                    skip(reason)
                    continue
                change["shape_id"] = shape.shape_id
                mark(dirty, slide.part, False)
            else:
                result = update_picture(slide, op, base, shape)
                if isinstance(result, str):
                    skip(result)
                    continue
                change["shape_id"] = result
                mark(dirty, slide.part)
        elif action == "update_notes":
            value = op.get("notes", op.get("text"))
            if value is None:
                skip("missing notes")
                continue
            had_notes = slide.has_notes_slide
            notes = slide.notes_slide
            frame = notes.notes_text_frame
            backup = deepcopy(frame._txBody)
            reason = paragraphs(frame, value)
            if reason:
                frame._txBody.getparent().replace(frame._txBody, backup)
                skip(reason)
                continue
            if not had_notes:
                mark(dirty, slide.part)
            mark(dirty, notes.part, False)
        else:
            skip("unsupported operation")
            continue
        changes.append(change)
    return original, changes, added


def edit_or_build_deck(mode, template=None, starter=None, plan=None, ops=None,
                       output="/app/output/presentation.pptx", content_map=None, base=None):
    specification = ops if mode == "edit" else plan
    output = Path(output)
    mapping = Path(content_map) if content_map else output.with_name("content_map.json")
    inputs = [p for p in (template, starter, specification) if isinstance(p, (str, Path))]
    src.guard_output(output, inputs=inputs)
    src.guard_output(mapping, output.parent, inputs)
    if (output.resolve() == mapping.resolve() or output.suffix.lower() != ".pptx"
            or mapping.suffix.lower() != ".json" or
            any(Path(p).resolve() in (output.resolve(), mapping.resolve()) for p in inputs)):
        raise ValueError("use distinct input and output paths with correct extensions")
    if isinstance(specification, (str, Path)):
        base = base or Path(specification).parent
        specification = src.read_json(specification)
    if isinstance(specification, list):
        specification = {"ops" if mode == "edit" else "slides": specification}
    if mode not in ("generate", "edit") or not isinstance(specification, dict):
        raise ValueError("specify ops for edit or plan for generate")
    base = base or "."
    output.parent.mkdir(parents=True, exist_ok=True)
    source = snapshot(starter, output.parent) if mode == "edit" else Path(template)
    src.guard_output(output, inputs=[source])
    deck = src.open_deck(source)
    originals = set(deck.part.package.iter_parts())
    dirty = {"[Content_Types].xml"}
    plan = specification
    report = dict(mode=mode, warnings=[], source_sha256=src.digest(source.read_bytes()),
                  plan_sha256=src.fingerprint(plan), python_pptx=pptx.__version__,
                  sources=plan.get("sources", []), slides=[])
    if mode == "edit":
        report["baseline"] = str(source.resolve())
        old, changes, added = edit_operations(deck, plan, base, dirty, report["warnings"])
        report["changes"] = changes
        report["allowed_pages"] = plan.get("allowed_pages", plan.get("target_pages"))
    else:
        if not plan.get("slides"):
            raise ValueError("empty slides")
        old, added = {}, {}
        rules = template_footers(deck)
        clear_examples(deck)
        mark(dirty, deck.part)
        for n, spec in enumerate(plan["slides"], 1):
            if "_new_id" in spec:
                spec = {k: v for k, v in spec.items() if not k.startswith("_")}
            info = build_page(deck, spec, plan, base, n, rules)
            added[deck.slides[-1].slide_id] = info
    for part in deck.part.package.iter_parts():
        if part not in originals:
            mark(dirty, part)
            if part.content_type.endswith("notesMaster+xml"):
                mark(dirty, deck.part)
    data = save_preserved(deck, source, dirty)
    checked = src.open_deck(BytesIO(data))
    if len(checked.slides) != len(deck.slides):
        raise ValueError("slide count changed during save")
    # Re-open and inspect before publishing, so a failed edit leaves prior output intact.
    pages = src.inspect_ppt(BytesIO(data))["slides"]
    if mode == "edit":
        touched = {op["slide_id"] for op in changes if "slide_id" in op}
        previous = {row["slide_id"]: row["fingerprint"] for row in src.inspect_ppt(source)["slides"]}
        current = {row["slide_id"]: row["fingerprint"] for row in pages}
        for sid in previous.keys() - touched:
            if current.get(sid) != previous[sid]:
                raise ValueError(f"unexpected change to protected slide {sid}")
    if mode == "edit" and not changes and report["warnings"] and output.exists():
        report.update(published=False, deck_sha256=src.digest(output.read_bytes()))
        return report
    output.write_bytes(data)
    for row in pages:
        sid = row["slide_id"]
        item = added.get(sid, {})
        item.update({k: row[k] for k in ("page", "slide_id", "title", "notes", "master_index",
                                         "layout_index", "layout_name", "fingerprint")})
        item["original_page"] = old.get(sid)
        item["shapes"] = row["shapes"]
        report["slides"].append(item)
        report["warnings"].extend(dict(w, page=row["page"]) for w in item.get("warnings", []))
    report["deck_sha256"] = src.digest(data)
    src.write_json(mapping, report)
    return report


def build_result(case="/input/case.json", outdir="/app/output", deck=None, content_map=None,
                 export=None, starter=None, template=None, allowed_pages=None, extra=None, output=None,
                 diff=None):
    if __package__:
        from . import diff_and_verify_deck as audit
    else:
        import diff_and_verify_deck as audit
    root = Path(outdir).resolve()
    case_path = None if isinstance(case, dict) else Path(case)
    if case_path:
        case = src.read_json(case_path)
    def artifact_path(path):
        path = Path(path)
        return path.resolve() if path.is_absolute() or path.exists() else (root / path).resolve()
    if export:
        export = artifact_path(export)
    if not audit.present(case.get("case_id")):
        raise ValueError("missing case_id in input")
    schema = audit.contract_schema(case.get("output_contract", {}))
    deck = artifact_path(deck or root / "presentation.pptx")
    mapping = artifact_path(content_map or root / "content_map.json")
    target = src.guard_output(output or root / "result.json", root,
                              [case_path, deck, mapping, export, starter, template, diff])
    if target.suffix.lower() != ".json" or mapping.suffix.lower() != ".json":
        raise ValueError("result and content map must be JSON paths")
    data = src.read_json(mapping) if mapping.exists() else {}
    if not data:
        info = src.inspect_ppt(deck)
        data = dict(slides=info["slides"], deck_sha256=info["sha256"])
        src.write_json(src.guard_output(mapping, root, [case_path, deck]), data)
    starter = starter or data.get("baseline")
    if case_path:
        for name in ("starting-deck.pptx", "target-template.pptx"):
            path = src.runtime_path(case_path.parent, name)
            if path.exists():
                if name.startswith("starting") and data.get("mode") != "generate":
                    starter = starter or path
                elif name.startswith("target"):
                    template = template or path
    if allowed_pages is None:
        allowed_pages = data.get("allowed_pages")
    diff_path = Path(diff or root / "slide_diff.json")
    saved = src.read_json(diff_path) if diff_path.exists() else {}
    if allowed_pages is None and not starter and not data.get("changes"):
        allowed_pages = saved.get("allowed_pages")
    if allowed_pages is None:
        allowed_pages = [c.get("position", c.get("handle")) for c in data.get("changes", [])
                         if "handle" in c]
    report = audit.verify_deck(deck, starter=starter, template=template, allowed_pages=allowed_pages,
                               content_map=data if "source_sha256" in data else None)
    delta = report["slide_diff"]
    if data.get("deck_sha256") and data["deck_sha256"] != src.digest(deck.read_bytes()):
        if not any(row["code"] == "deck_hash" for row in report["errors"]):
            report["errors"].append(dict(code="deck_hash"))
    if not starter and saved.get("before_count") and delta["status"] == "PASS":
        actual = {r["after"]["slide_id"]: r["after"]["fingerprint"] for r in delta["slides"]}
        prior = {r["after"]["slide_id"]: r["after"]["fingerprint"] for r in saved["slides"] if r["after"]}
        if actual == prior:
            delta = saved
            report["errors"].extend(saved.get("issues", []))
        else:
            report["errors"].append(dict(code="stale_diff"))
    summary = []
    for row in delta["slides"]:
        if row["status"] == "unchanged":
            continue
        item = dict(slide_id=row["slide_id"], status=row["status"], fields=row["changed_fields"])
        for side in ("before", "after"):
            slide = row[side]
            item[side] = ({k: slide[k] for k in ("page", "fingerprint", "title", "texts", "tables", "notes")}
                          if slide else None)
        summary.append(item)
    frozen = (delta["status"] == "PASS" if delta.get("before_count") else None)
    checks = dict(before_count=delta.get("before_count"), after_count=delta.get("after_count"),
                  non_target_frozen=frozen, diff=summary, errors=report["errors"],
                  warnings=report["warnings"] + data.get("warnings", []))
    exceptions = list(report["errors"])
    exceptions.extend(w for w in data.get("warnings", []) if w.get("code") == "operation_skipped")
    if export is None:
        previews = [root / (deck.stem + ".pdf"), *sorted(root.glob("slide-*.png"))]
        export = next((p for p in previews if p.is_file() and p.stat().st_mtime_ns >= deck.stat().st_mtime_ns), None)
    if not export:
        exceptions.append(dict(code="no_export", detail="No rendered PDF or PNG available"))
    if not (starter or template):
        exceptions.append(dict(code="master_unverified"))
    def relative(path):
        return Path(path).resolve().relative_to(root).as_posix()
    def field(name, value):
        kind = schema["properties"][name].get("type")
        if kind == "array":
            return [value] if value is not None else []
        if kind == "object" and isinstance(value, str):
            return {"path": value}
        return value
    result = dict(case_id=case["case_id"], status="failed" if report["errors"] else
                  "partial" if exceptions else "success", editable_source=field("editable_source", relative(deck)),
                  export_artifact=field("export_artifact", relative(export) if export else None),
                  content_map=data["slides"] if schema["properties"]["content_map"].get("type") == "array"
                  else field("content_map", relative(mapping)),
                  compliance_checks=field("compliance_checks", checks), exceptions=exceptions)
    for name in schema["required"]:
        if name in result:
            continue
        spec = schema["properties"][name]
        value = (extra or {}).get(name, spec.get("const", spec.get("default", case.get(name))))
        if name == "review_path" and value is None:
            value = next((p.name for p in [root / "diff_contact_sheet.png", *sorted(root.glob("slide-*.png"))]
                          if p.is_file()), None)
        result[name] = value
    validation = audit.validate_result(case, result, root)
    if validation["errors"]:
        result["exceptions"].append(dict(code="contract", errors=validation["errors"]))
        if result["status"] == "success":
            result["status"] = "partial"
    src.write_json(target, result)
    return result


def result_cli():
    parser = argparse.ArgumentParser(prog="build-result")
    parser.add_argument("--case", default="/input/case.json")
    parser.add_argument("--outdir")
    parser.add_argument("--out", "--output", "--result")
    parser.add_argument("--deck", "--editable-source")
    parser.add_argument("--export", "--export-artifact")
    parser.add_argument("--content-map")
    parser.add_argument("--starter", "--baseline")
    parser.add_argument("--template")
    parser.add_argument("--allowed-pages", nargs="+")
    parser.add_argument("--diff", "--slide-diff")
    parser.add_argument("--extra")
    args = parser.parse_args(sys.argv[2:])
    root = args.outdir or (Path(args.out or args.deck).parent if args.out or args.deck else "/app/output")
    result = build_result(args.case, root, args.deck, args.content_map, args.export, args.starter,
                          args.template, args.allowed_pages, src.read_json(args.extra) if args.extra else None,
                          args.out, args.diff)
    print(json.dumps(dict(case_id=result["case_id"], status=result["status"], exceptions=result["exceptions"])))
    return int(result["status"] == "failed")


def main():
    if sys.argv[1:2] == ["build-result"]:
        return result_cli()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=["generate", "edit"])
    parser.add_argument("--input-dir", default="/input")
    parser.add_argument("--template")
    parser.add_argument("--starter", "--starting-deck")
    parser.add_argument("--plan")
    parser.add_argument("--ops")
    parser.add_argument("--allowed-pages", nargs="+")
    parser.add_argument("--tolerant", action="store_true", help="Skip unmatched edits (default)")
    parser.add_argument("--out", "--output", default="/app/output/presentation.pptx")
    parser.add_argument("--content-map")
    args = parser.parse_args()
    base = None
    if args.allowed_pages is not None and args.ops:
        ops_path = Path(args.ops)
        base = ops_path.parent
        ops = src.read_json(args.ops)
        args.ops = dict(ops) if isinstance(ops, dict) else {"ops": ops}
        if __package__:
            from .diff_and_verify_deck import page_set
        else:
            from diff_and_verify_deck import page_set
        declared = args.ops.get("allowed_pages", args.ops.get("target_pages"))
        allowed = page_set(args.allowed_pages)
        args.ops["allowed_pages"] = sorted(allowed if declared is None else allowed & page_set(declared))
        src.guard_output(args.content_map or Path(args.out).with_name("content_map.json"), inputs=[ops_path])
    report = edit_or_build_deck(args.mode, args.template or src.runtime_path(args.input_dir, "target-template.pptx"),
                                args.starter or src.runtime_path(args.input_dir, "starting-deck.pptx"),
                                args.plan, args.ops, args.out, args.content_map, base)
    print(json.dumps(dict(mode=args.mode, slides=len(report["slides"]), warnings=report["warnings"], published=report.get("published", True), deck_sha256=report["deck_sha256"])))


if __name__ == "__main__":
    sys.exit(main())
