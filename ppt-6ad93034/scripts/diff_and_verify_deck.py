"""Audit an existing deck independently, render previews, or validate a case result."""
import argparse
import sys
sys.dont_write_bytecode = True
from collections import Counter
import json
import math
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import tempfile
from urllib.parse import unquote
from zipfile import ZipFile

from lxml import etree as ET
from PIL import Image, ImageChops
from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn

if __package__:
    from . import inspect_workorder_and_deck as src
else:
    import inspect_workorder_and_deck as src


def package_errors(path):
    errors = []
    with ZipFile(path) as z:
        names = set(z.namelist())
        if len(names) != len(z.namelist()) or z.testzip():
            errors.append(dict(code="invalid_zip"))
        slides = set()
        relationship_ids = {}
        for part in names:
            if not part.endswith(".rels"):
                continue
            folder = posixpath.dirname(posixpath.dirname(part))
            owner = posixpath.join(folder, posixpath.basename(part)[:-5])
            known = relationship_ids.setdefault(owner, set())
            for rel in ET.fromstring(z.read(part)):
                rid = rel.get("Id")
                if not rid or rid in known:
                    errors.append(dict(code="invalid_relationship_id", part=part, rid=rid))
                known.add(rid)
                if rel.get("TargetMode") == "External":
                    continue
                target = unquote(rel.get("Target").split("#")[0])
                ref = posixpath.normpath(posixpath.join(folder, target)).lstrip("/")
                if ref not in names:
                    errors.append(dict(code="dangling_relationship", part=part, target=ref))
                if part == "ppt/_rels/presentation.xml.rels" and rel.get("Type") == RT.SLIDE:
                    slides.add((rel.get("Id"), ref))
        for name in names:
            if not name.startswith("ppt/") or not name.endswith(".xml"):
                continue
            xml = ET.fromstring(z.read(name))
            refs_in_xml = xml.xpath("//@r:id | //@r:embed | //@r:link",
                                    namespaces={"r": ET.QName(qn("r:id")).namespace})
            for rid in set(refs_in_xml) - relationship_ids.get(name, set()):
                if rid:
                    errors.append(dict(code="missing_relationship", part=name, rid=rid))
        root = ET.fromstring(z.read("ppt/presentation.xml"))
        ids = root.findall(qn("p:sldIdLst") + "/" + qn("p:sldId"))
        refs = [node.get(qn("r:id")) for node in ids]
        actual = {name for name in names if re.fullmatch(r"ppt/slides/[^/]+\.xml", name)}
        if (Counter(refs) != Counter(r for r, _ in slides) or
                len({node.get("id") for node in ids}) != len(ids) or
                actual != {p for _, p in slides} or len(actual) != len(ids)):
            errors.append(dict(code="orphan_or_duplicate_slide"))
    return errors


def signature(part):
    # Compare content and referenced assets, independent of presentation file name.
    xml = ET.tostring(ET.fromstring(part.blob), method="c14n")
    rels = []
    for rel in part.rels.values():
        content = None
        if not rel.is_external and rel.reltype not in (RT.SLIDE_MASTER, RT.SLIDE_LAYOUT):
            content = src.digest(rel.target_part.blob)
        rels.append((rel.rId, rel.reltype, rel.target_ref, content))
    return src.digest(xml), sorted(rels)


def present(value):
    if isinstance(value, str):
        return value.strip().lower() not in ("", "todo", "tbd", "unknown", "n/a", "null", "—")
    if isinstance(value, list):
        return bool(value) and all(present(v) for v in value)
    if isinstance(value, dict):
        return any(present(v) for v in value.values())
    return value is not None and not isinstance(value, bool)


def overlap(a, b):
    x, y, w, h = a
    u, v, r, s = b
    area = max(0, min(x+w, u+r)-max(x, u)) * max(0, min(y+h, v+s)-max(y, v))
    return area / max(1, min(w*h, r*s))


def bounding_box(shape):
    x, y, w, h = src.geometry(shape)
    angle = math.radians(shape.rotation or 0)
    cw, sw = abs(math.cos(angle)), abs(math.sin(angle))
    rw, rh = w*cw + h*sw, w*sw + h*cw
    return (x + (w-rw)/2, y + (h-rh)/2, rw, rh)


def check_shape(shape, expected, issue, floor):
    box = src.geometry(shape)
    role = src.kind(shape)
    pic = shape.element.tag == qn("p:pic")
    if expected:
        if expected.get("box_emu", box) != box:
            issue("geometry_changed")
        idx = shape.placeholder_format.idx if role else None
        if expected.get("idx", idx) != idx:
            issue("placeholder_changed")
        if "text" in expected and getattr(shape, "text", None) != expected["text"]:
            issue("text_changed")
        if "rows" in expected and (not shape.has_table or expected["rows"] != [
                [c.text for c in row.cells] for row in shape.table.rows]):
            issue("table_changed")
        if "pixels" in expected and not pic:
            issue("missing_picture")
    sizes = [int(x)/100 for x in shape.element.xpath(
        ".//a:rPr/@sz | .//a:defRPr/@sz | .//a:endParaRPr/@sz")]
    if sizes and min(sizes) < floor:
        issue("tiny_font", pt=min(sizes))
    if shape.element.xpath(".//a:normAutofit"):
        issue("auto_shrink_risk")
    if pic:
        try:
            w, h = shape.image.size
            err = abs(shape.width*h/(shape.height*w) - 1)
            if err > 0.02 + 1e-10:
                issue("image_aspect", error=round(err, 6))
            if any((shape.crop_left, shape.crop_right, shape.crop_top, shape.crop_bottom)):
                issue("image_cropped")
            if expected.get("sha256") and expected["sha256"] != src.digest(shape.image.blob):
                issue("picture_changed")
        except Exception as exc:
            issue("unreadable_picture", detail=str(exc))
    elif shape.has_table:
        table = shape.table
        for i, row in enumerate(table.rows):
            for j, cell in enumerate(row.cells):
                if cell.is_spanned or not cell.text.strip():
                    continue
                warning = src.estimate(cell.text_frame, table.columns[j].width, row.height, lambda _: 18)
                if warning:
                    issue(**warning, cell=[i, j])
    elif shape.has_text_frame:
        if shape.is_placeholder and not shape.text.strip():
            issue("empty_placeholder")
        if shape.text.strip():
            def default(level):
                return src.inherited_pt(shape, level)
            for paragraph in shape.text_frame.paragraphs:
                if paragraph.font.size is None and (not paragraph.runs or any(
                        run.font.size is None for run in paragraph.runs)):
                    size = default(paragraph.level)
                    if size < floor:
                        issue("tiny_font", pt=size, inherited=True)
                        break
            warning = src.estimate(shape.text_frame, shape.width, shape.height, default,
                                   floor if role in src.LATENT else max(floor, 12))
            if warning:
                issue(**warning)


def office_binary():
    return (shutil.which("soffice") or shutil.which("libreoffice") or
            next((str(p) for p in (Path("C:/Program Files/LibreOffice/program/soffice.exe"),
                                   Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"))
                  if p.is_file()), None))


def command(args, timeout=120):
    result = subprocess.run(args, timeout=timeout, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} exit {result.returncode}: "
                           + result.stderr.decode(errors="replace")[:500])
    return result.stdout.decode(errors="replace")


def scan_png(path):
    with Image.open(path) as im:
        rgb = im.convert("RGB")
    background = Counter(rgb.getpixel(p) for p in [(0, 0), (0, rgb.height-1),
                         (rgb.width-1, 0), (rgb.width-1, rgb.height-1)]).most_common(1)[0][0]
    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, background))
    mask = diff.convert("L").point(lambda x: 255 if x > 20 else 0)
    ink = mask.getbbox()
    return dict(pixels=list(rgb.size), blank=ink is None,
                edge_contact=bool(ink and (min(ink[:2]) < 2 or ink[2] >= rgb.width-1 or
                                            ink[3] >= rgb.height-1)))


def normalized(text):
    return re.sub(r"\W+", "", text).casefold()


def pdf_checks(pdf, folder, deck=None, dpi=120):
    """Scan a real PDF; no claim that an independently supplied PDF came from a PPTX."""
    pdf, folder = Path(pdf).resolve(), Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    pages, issues, limits = [], [], []
    font_inventory = {}
    report = dict(pdf=str(pdf), pdf_sha256=src.digest(pdf.read_bytes()), pages=pages,
                  issues=issues, limitations=limits)
    prs = Presentation(str(deck)) if deck else None
    try:
        lib = src.mupdf()
    except ImportError:
        lib = None
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        if lib:
            with lib.open(str(pdf)) as doc:
                for n, page in enumerate(doc, 1):
                    for xref, ext, _, name, *_ in page.get_fonts(full=True):
                        font_inventory[name] = dict(xref=xref, extension=ext)
                    png = tmp / f"slide-{n}.png"
                    page.get_pixmap(dpi=dpi, alpha=False).save(str(png))
                    info = dict(page=n, **scan_png(png))
                    if prs is not None and n <= len(prs.slides):
                        slide = prs.slides[n-1]
                        text = normalized(page.get_text())
                        pictures = 0
                        for shape in slide.shapes:
                            if shape.element.tag == qn("p:pic"):
                                pictures += 1
                            if shape.has_text_frame and src.kind(shape) not in src.LATENT:
                                for para in shape.text_frame.paragraphs:
                                    expected = normalized(para.text)
                                    if expected and expected not in text:
                                        issues.append(dict(page=n, code="pdf_text_review", shape=shape.name))
                                        break
                        if len(page.get_image_info()) < pictures:
                            issues.append(dict(page=n, code="pdf_image_count"))
                        if abs(page.rect.width / page.rect.height / (prs.slide_width/prs.slide_height)-1) > .005:
                            issues.append(dict(page=n, code="pdf_size"))
                    pages.append((info, png))
        elif shutil.which("pdftoppm"):
            command([shutil.which("pdftoppm"), "-png", "-r", str(dpi), str(pdf), str(tmp/"slide")])
            for png in sorted(tmp.glob("slide-*.png"), key=lambda p: int(p.stem.split("-")[-1])):
                n = int(png.stem.split("-")[-1])
                pages.append((dict(page=n, **scan_png(png)), png))
            limits.append("pdftoppm only; PDF text and picture counts unchecked")
        else:
            limits.append("no PyMuPDF or pdftoppm; no PNG previews")
        for info, png in pages:
            n = info["page"]
            dest = folder / f"slide-{n:03}.png"
            shutil.copyfile(png, src.guard_output(dest, folder))
            info.update(png=str(dest), sha256=src.digest(dest.read_bytes()))
            for field in ("blank",):
                if info[field]:
                    issues.append(dict(page=n, code=field))
        report["pages"] = [info for info, _ in pages]
    if (lib or shutil.which("pdftoppm")) and (not pages or (prs is not None and
            [r["page"] for r in report["pages"]] != list(range(1, len(prs.slides)+1)))):
        issues.append(dict(code="pdf_page_count"))
    report["pdf_font_inventory"] = font_inventory
    fonts = [s.split("+")[-1] for s in font_inventory]
    if shutil.which("pdffonts"):
        try:
            listing = command([shutil.which("pdffonts"), str(pdf)], 30)
            report["pdffonts"] = listing
            for line in listing.splitlines()[2:]:
                fields = line.split()
                if len(fields) >= 7:
                    fonts.append(fields[0].split("+")[-1])
                    if fields[-5] == "no":
                        issues.append(dict(code="unembedded_font", name=fields[0]))
        except Exception as exc:
            limits.append(f"pdffonts failed: {exc}")
    else:
        limits.append("pdffonts unavailable; embedding unchecked")
    if prs is not None:
        expected = set()
        for slide in prs.slides:
            master = slide.slide_layout.slide_master
            scheme = ET.fromstring(src.theme(master)["fontScheme"])
            for s in slide.shapes:
                if not s.has_text_frame:
                    continue
                family = "majorFont" if src.kind(s) in src.TITLES else "minorFont"
                latin = scheme.find(qn("a:"+family)+"/"+qn("a:latin"))
                if re.search("[a-zA-Z]", s.text) and latin is not None and latin.get("typeface"):
                    expected.add(latin.get("typeface"))
                if re.search("[\u4e00-\u9fff]", s.text):
                    for el in scheme.find(qn("a:"+family)):
                        if el.get("script") in ("Hans", "Hant") and el.get("typeface"):
                            expected.add(el.get("typeface"))
                            break
                expected.update(t for t in s.element.xpath(".//a:latin/@typeface | .//a:ea/@typeface")
                                if t and not t.startswith("+"))
        report["missing_font_candidates"] = sorted(f for f in expected if not any(
            normalized(f) in normalized(name) for name in fonts))
        if report["missing_font_candidates"]:
            limits.append("Inspect possible font substitutions: " + ", ".join(report["missing_font_candidates"]))
    report["status"] = "review" if issues else "partial" if limits else "passed"
    return report


def render_deck(deck, outdir, dpi=120):
    office = office_binary()
    if not office:
        return dict(status="unavailable", render_status="unavailable", pages=[], limitations=["soffice/libreoffice not found; no export"])
    deck, outdir = Path(deck).resolve(), Path(outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    output = dict(status="failed", renderer=office, pages=[], limitations=[])
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            profile = (tmp / "profile").as_uri()
            output["log"] = command([office, "-env:UserInstallation=" + profile, "--headless",
                                     "--convert-to", "pdf", "--outdir", str(tmp), str(deck)])
            fresh = tmp / (deck.stem + ".pdf")
            with fresh.open("rb") as stream:
                if stream.read(5) != b"%PDF-":
                    output["limitations"].append("invalid PDF export")
                    return output
            pdf = outdir / fresh.name
            shutil.copyfile(fresh, src.guard_output(pdf, outdir))
            output["pdf"] = str(pdf)
            output.update(pdf_checks(pdf, outdir, deck, dpi))
    except Exception as exc:
        output["limitations"].append(f"export/scan failed: {exc}")
    output["render_status"] = output["status"]
    return output


def page_set(value):
    if value is None:
        return set()
    if isinstance(value, int):
        value = [value]
    pages = set()
    for chunk in ([value] if isinstance(value, str) else value):
        for token in re.split(r"[\s,]+", str(chunk).strip()):
            if not token.strip():
                continue
            if not re.fullmatch(r"[1-9]\d*(?:-[1-9]\d*)?", token):
                raise ValueError(f"invalid allowed page: {token}")
            a, *b = map(int, token.split("-"))
            last = b[0] if b else a
            if not a <= last <= 100000:
                raise ValueError("invalid page range")
            pages.update(range(a, last+1))
    return pages


def diff_slides(before, after, allowed_pages):
    """Match by p:sldId. Permission for additions is based on final position;
    modifications/deletions use original pages. Protected pages retain relative order.
    """
    allowed = page_set(allowed_pages)
    prior = {r["slide_id"]: r for r in before}
    final = {r["slide_id"]: r for r in after}
    protected = [sid for sid, r in prior.items() if r["page"] not in allowed and sid in final]
    protected_ids = set(protected)
    actual = [sid for sid in final if sid in protected_ids]
    reordered = {a for a, b in zip(protected, actual) if a != b}
    issues, changes = [], []
    for sid in dict.fromkeys([*prior, *final]):
        a, b = prior.get(sid), final.get(sid)
        fields = ["title", "texts", "tables", "images", "notes", "layout", "shapes", "dependencies"]
        diff = [k for k in fields if not a or not b or a[k] != b[k]]
        status = ("added" if not a else "deleted" if not b else "modified" if diff else
                  "moved" if a["page"] != b["page"] else "unchanged")
        if sid in reordered:
            diff.append("order")
        page = (a or b)["page"]
        if before and page not in allowed and diff:
            issues.append(dict(code="non_target_changed", page=page, slide_id=sid, fields=diff))
        changes.append(dict(slide_id=sid, before=a, after=b, status=status, changed_fields=diff))
    return dict(status="FAIL" if issues else "PASS", slides=changes, issues=issues,
                allowed_pages=sorted(allowed), before_count=len(before), after_count=len(after))


def workorder_counts(workorder):
    if not workorder:
        return []
    order = workorder if isinstance(workorder, dict) else src.read_json(workorder)
    counts = []
    def visit(obj):
        if not isinstance(obj, dict):
            return
        for key, value in obj.items():
            if key in {"slide_count", "page_count", "total_slides", "total_pages", "target_slide_count",
                       "target_page_count", "required_slide_count", "expected_slide_count",
                       "expected_pages", "expected_page_count", "required_page_count", "target_pages",
                       "expected_slides", "final_page_count", "final_slide_count", "num_slides", "target_slides"}:
                if isinstance(value, dict):
                    for tag in ("exact", "target", "min", "max"):
                        if tag in value:
                            counts.append((tag, int(value[tag])))
                elif isinstance(value, (str, int)):
                    counts.append(("exact", int(value)))
            elif key in ("min_slides", "max_slides", "min_pages", "max_pages"):
                counts.append((key[:3], int(value)))
            elif isinstance(value, dict) and key not in {"input", "source", "baseline"}:
                visit(value)
    visit(order)
    if not counts and isinstance(order.get("slides"), list) and order["slides"]:
        counts.append(("exact", len(order["slides"])))
    return counts


def check_masters(reference, deck, actual, issues):
    target = src.open_deck(reference)
    if (target.slide_width, target.slide_height) != (actual.slide_width, actual.slide_height):
        issues.append(dict(code="canvas_size"))
    with ZipFile(reference) as old, ZipFile(deck) as new:
        for name in old.namelist():
            if name.startswith(("ppt/slideMasters/", "ppt/slideLayouts/", "ppt/theme/", "ppt/notesMasters/")):
                if name not in new.namelist() or old.read(name) != new.read(name):
                    issues.append(dict(code="master_or_theme_changed", part=name))
    if len(target.slide_masters) != len(actual.slide_masters):
        issues.append(dict(code="master_count"))
    for i, (a, b) in enumerate(zip(target.slide_masters, actual.slide_masters)):
        if signature(a.part) != signature(b.part):
            issues.append(dict(code="master_or_theme_changed", master=i))
        if len(a.slide_layouts) != len(b.slide_layouts):
            issues.append(dict(code="layout_count", master=i))
        for j, (la, lb) in enumerate(zip(a.slide_layouts, b.slide_layouts)):
            if signature(la.part) != signature(lb.part) or lb.slide_master.part is not b.part:
                issues.append(dict(code="layout_changed", master=i, layout=j))


def audit_slide(slide, n, canvas, floor, issues, limits):
    if sum(rel.reltype == RT.SLIDE_LAYOUT for rel in slide.part.rels.values()) != 1:
        issues.append(dict(code="layout_inheritance", page=n))
    if len(src.notes(slide).strip()) < 12:
        limits.append(dict(code="short_notes", page=n))
    def audit(shapes, scale=(1., 1.), translate=(0., 0.)):
        visible = []
        for shape in shapes:
            def issue(code, **details):
                row = dict(code=code, page=n, shape_id=shape.shape_id, shape=shape.name, **details)
                if code in {"text_overflow", "auto_shrink_risk", "empty_placeholder"}:
                    limits.append(row)
                else:
                    issues.append(row)
            if None in src.geometry(shape):
                issue("missing_geometry")
                continue
            x, y, w, h = bounding_box(shape)
            sx, sy = scale
            tx, ty = translate
            x, y, w, h = box = x*sx+tx, y*sy+ty, w*sx, h*sy
            if min(x, y) < -1 or x+w > canvas[0]+1 or y+h > canvas[1]+1 or min(w, h) < 0:
                excess = max(-x, -y, x+w-canvas[0], y+h-canvas[1])
                if min(w, h) < 0 or excess > .01 * min(canvas):
                    issue("out_of_bounds")
                else:
                    limits.append(dict(code="minor_bleed", page=n, shape=shape.name))
            if hasattr(shape, "shapes"):
                transform = shape.element.xpath("./p:grpSpPr/a:xfrm")
                if transform and transform[0].chExt is not None:
                    t = transform[0]
                    if t.chExt.cx and t.chExt.cy:
                        ax, ay = sx*shape.width/t.chExt.cx, sy*shape.height/t.chExt.cy
                        audit(shape.shapes, (ax, ay), (x-ax*t.chOff.x, y-ay*t.chOff.y))
                        if shape.rotation:
                            limits.append(f"page {n}: review rotated group bounds")
                else:
                    audit(shape.shapes, scale, translate)
            else:
                check_shape(shape, {}, issue, floor)
            if shape.is_placeholder and shape.has_text_frame and not shape.text.strip():
                continue
            if min(w, h) <= 0 and shape.element.tag != qn("p:cxnSp"):
                issue("invalid_size")
            for other, previous in visible:
                ratio = overlap(box, previous)
                if ratio >= .30:
                    issue("severe_overlap", other=other, fraction=round(ratio, 4))
            visible.append((shape.name, box))
    audit(slide.shapes)


def verify_deck(deck, template=None, starter=None, allowed_pages=None, workorder=None,
                content_map=None, min_pt=10, expected_pages=None, outdir=None):
    issues, limits = [], []
    diff = dict(status="FAIL", slides=[], issues=[])
    try:
        issues.extend(package_errors(deck))
        before = src.inspect_ppt(starter)["slides"] if starter else []
        after = src.inspect_ppt(deck)["slides"]
        if starter and not before:
            issues.append(dict(code="empty_baseline"))
        diff = diff_slides(before, after, allowed_pages)
        issues.extend(diff["issues"])
        if not after:
            issues.append(dict(code="empty_deck"))
        actual = src.open_deck(deck)
        if not (starter or template):
            limits.append(dict(code="master_unverified"))
        for reference in dict.fromkeys(filter(None, (starter, template))):
            check_masters(reference, deck, actual, issues)
        counts = workorder_counts(workorder)
        if expected_pages is not None:
            counts.append(("exact", int(expected_pages)))
        for kind, value in counts:
            if not (len(after) >= value if kind == "min" else len(after) <= value if kind == "max"
                    else len(after) == value):
                issues.append(dict(code="slide_count", constraint=kind, expected=value, actual=len(after)))
        if content_map is not None:
            mapping = content_map if isinstance(content_map, dict) else src.read_json(content_map)
            if mapping.get("deck_sha256") != src.digest(Path(deck).read_bytes()):
                issues.append(dict(code="deck_hash"))
            if (starter or template) and mapping.get("source_sha256") != src.digest(Path(starter or template).read_bytes()):
                issues.append(dict(code="source_hash"))
            if [(s["page"], s["fingerprint"]) for s in mapping["slides"]] != [
                    (s["page"], s["fingerprint"]) for s in after]:
                issues.append(dict(code="page_mapping"))
        for n, slide in enumerate(actual.slides, 1):
            audit_slide(slide, n, (actual.slide_width, actual.slide_height), max(10, min_pt), issues, limits)
    except Exception as exc:
        issues.append(dict(code="invalid_input", detail=str(exc)))
        diff["status"] = "FAIL"
    if outdir:
        src.write_json(Path(outdir) / "slide_diff.json", diff)
    return levels(dict(issues=issues, limitations=limits, slide_diff=diff))


def levels(report):
    errors = report["errors"] = report["issues"]
    report["warnings"] = [v if isinstance(v, dict) else dict(code="limitation", detail=v)
                          for v in report["limitations"]]
    report["status"] = "FAIL" if errors else "PASS"
    return report


def diff_contact_sheet(before_pngs, after_pngs, outdir, pages=None):
    from PIL import ImageDraw
    pages = list(pages if pages is not None else range(1, len(before_pngs)+1))
    if not pages or len(pages) != len(before_pngs) or len(pages) != len(after_pngs):
        raise ValueError("provide one before/after pair per modified page")
    dest = src.guard_output(Path(outdir) / "diff_contact_sheet.png", outdir,
                            [*before_pngs, *after_pngs])
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet = Image.new("RGB", (824, 280*len(pages)), "#edf1f6")
    draw = ImageDraw.Draw(sheet)
    for row, (page, left, right) in enumerate(zip(pages, before_pngs, after_pngs)):
        top = 280*row
        draw.text((8, top+4), f"Slide {page} (Modified)", fill="#122540")
        for col, path in enumerate((left, right)):
            x = 8+408*col
            draw.text((x, top+21), ("Before", "After")[col], fill="#234365")
            with Image.open(path) as im:
                thumb = im.convert("RGB")
                thumb.thumbnail((400, 236), Image.Resampling.LANCZOS)
                sheet.paste(thumb, (x+(400-thumb.width)//2, top+36+(236-thumb.height)//2))
    sheet.save(dest)
    return str(dest)


def verify_and_render(deck, outdir, dpi=120, before_pngs=None, after_pngs=None, **kwargs):
    for name in ("slide_diff.json", "verification.json"):
        src.guard_output(Path(outdir) / name, outdir, [deck] + [
            kwargs[k] for k in ("content_map", "workorder", "starter", "template")
            if isinstance(kwargs.get(k), (str, Path))])
    report = verify_deck(deck, outdir=outdir, **kwargs)
    diff = report.pop("slide_diff")
    modified = [r for r in diff["slides"] if r["status"] == "modified"]
    report.update(slide_diff="slide_diff.json", render_status="unavailable")
    limits = report["limitations"]
    if report["errors"]:
        limits.append("Rendering skipped after verification failure")
    else:
        try:
            with tempfile.TemporaryDirectory() as tmp:
                if before_pngs is not None or after_pngs is not None:
                    report["render_status"] = "supplied"
                    if modified and len(before_pngs) == diff["before_count"] and len(after_pngs) == diff["after_count"]:
                        before_pngs = [before_pngs[r["before"]["page"]-1] for r in modified]
                        after_pngs = [after_pngs[r["after"]["page"]-1] for r in modified]
                else:
                    render = report["render"] = render_deck(deck, outdir, dpi)
                    report["render_status"] = render["status"]
                    limits.extend(render["limitations"])
                    for item in render.get("issues", []):
                        (limits if item["code"] in {"pdf_text_review", "unembedded_font"}
                         else report["issues"]).append(item)
                    if modified and render["pages"]:
                        baseline = render_deck(kwargs["starter"], tmp, dpi)
                        before = {p["page"]: p["png"] for p in baseline["pages"]}
                        after = {p["page"]: p["png"] for p in render["pages"]}
                        before_pngs = [before[r["before"]["page"]] for r in modified]
                        after_pngs = [after[r["after"]["page"]] for r in modified]
                if before_pngs is not None or after_pngs is not None:
                    pages = [r["after"]["page"] for r in modified] or None
                    report["diff_contact_sheet"] = diff_contact_sheet(before_pngs, after_pngs, outdir, pages)
        except Exception as exc:
            limits.append(dict(code="preview_unavailable", detail=str(exc)))
            report["render_status"] = "unavailable"
    levels(report)
    if not report["errors"] and limits:
        report["status"] = "PARTIAL"
    src.write_json(Path(outdir) / "verification.json", report)
    return report


ROOT_FIELDS = ("case_id", "status", "editable_source", "export_artifact", "content_map",
               "compliance_checks", "exceptions")


def contract_schema(contract):
    """Expand simple field lists/maps, or retain full JSON Schema constraints."""
    if isinstance(contract, list):
        contract = {"fields": contract}
    if not isinstance(contract, dict):
        raise ValueError("unrecognized output_contract")
    schema = dict(contract)
    required = list(schema.pop("required", [])) + list(schema.pop("required_fields", []))
    if "fields" in schema:
        fields = schema.pop("fields")
    elif "properties" in schema:
        fields = schema.pop("properties")
    else:
        fields = {k: schema.pop(k) for k in list(schema) if k not in {
            "$schema", "$defs", "definitions", "title", "description", "type", "additionalProperties",
            "allOf", "if", "then", "else", "oneOf", "anyOf", "not", "minProperties", "maxProperties"}}
    if isinstance(fields, list):
        named = {}
        for item in fields:
            if isinstance(item, str):
                named[item] = {}
            else:
                item = dict(item)
                name = item.pop("name", None) or item.pop("field", None)
                named[name] = item
        fields = named
    properties = {}
    types = {"number", "integer", "string", "array", "object", "boolean", "null"}
    for key, spec in fields.items():
        spec = dict(spec) if isinstance(spec, dict) else ({"type": spec} if isinstance(spec, str)
                                                         and spec in types else {})
        optional = spec.get("required") is False
        if isinstance(spec.get("required"), bool):
            spec.pop("required")
        if isinstance(spec.get("type"), str) and spec["type"] not in types:
            spec["type"] = {"list": "array", "dict": "object", "int": "integer",
                            "bool": "boolean"}.get(spec["type"], "string")
        properties[key] = spec
        if not optional and ("properties" not in contract or not any(
                k in contract for k in ("required", "required_fields"))):
            required.append(key)
    names = [entry if isinstance(entry, str) else entry.get("name", entry.get("field")) for entry in required]
    for entry, name in zip(required, names):
        if isinstance(entry, dict):
            properties.setdefault(name, {}).update({k: v for k, v in entry.items()
                                                    if k not in ("name", "field", "required")})
    for key in list(ROOT_FIELDS) + names:
        properties.setdefault(key, {})
    if any(not isinstance(key, str) or not key.strip() for key in properties):
        raise ValueError("invalid output_contract field name")
    schema.update(type="object", required=list(dict.fromkeys([*ROOT_FIELDS, *names])), properties=properties)
    return schema


def validate_schema(result, schema):
    try:
        import jsonschema
    except ImportError:
        types = {"number": (int, float), "integer": int, "boolean": bool, "array": list,
                 "string": str, "object": dict, "null": type(None)}
        errors = [f"missing field: {k}" for k in schema["required"] if k not in result]
        for k, spec in schema["properties"].items():
            if k not in result:
                continue
            v, kind = result[k], spec.get("type")
            if kind and (not isinstance(v, types[kind]) or
                         kind in {"number", "integer"} and isinstance(v, bool)):
                errors.append(f"wrong type: {k}")
            if v != spec.get("const", v) or v not in spec.get("enum", [v]):
                errors.append(f"invalid value: {k}")
        return errors
    def external(node):
        if isinstance(node, dict):
            return any((key in {"$ref", "$dynamicRef"} and not child.startswith("#"))
                       or external(child) for key, child in node.items())
        return isinstance(node, list) and any(map(external, node))
    if external(schema):
        return ["output_contract requires a local schema reference"]
    validator = jsonschema.validators.validator_for(schema)
    validator.check_schema(schema)
    return [f"{e.json_path}: {e.message}" for e in validator(schema).iter_errors(result)]


def check_file(path, errors):
    if not path.is_file() or path.stat().st_size == 0:
        return errors.append(f"missing or empty artifact: {path}")
    ext = path.suffix.lower()
    if ext == ".pptx":
        if package_errors(path) or not src.inspect_ppt(path)["slides"]:
            return errors.append(f"invalid PPTX: {path}")
    elif ext == ".pdf":
        if not path.read_bytes().startswith(b"%PDF-"):
            return errors.append(f"invalid PDF: {path}")
        try:
            lib = src.mupdf()
        except ImportError:
            if not shutil.which("pdfinfo"):
                return errors.append("PDF validation requires PyMuPDF or pdfinfo")
            info = command([shutil.which("pdfinfo"), str(path)])
            match = re.search(r"Pages:\s*(\d+)", info)
            if not match or not int(match[1]):
                return errors.append("invalid PDF page count")
            return int(match[1])
        with lib.open(str(path)) as doc:
            if not doc.is_pdf or doc.needs_pass or not len(doc) or doc.is_repaired:
                return errors.append(f"invalid or encrypted PDF: {path}")
            for page in doc:
                page.get_pixmap(matrix=lib.Matrix(.1, .1))
            return len(doc)
    elif ext in {".png", ".jpg", ".jpeg"}:
        with Image.open(path) as im:
            if im.format != ("PNG" if ext == ".png" else "JPEG"):
                return errors.append(f"incorrect image type: {path}")
            im.verify()
        with Image.open(path) as im:
            im.load()
    elif ext == ".json":
        return src.read_json(path)
    elif ext in {".txt", ".csv", ".md"} and not path.read_text(encoding="utf-8-sig").strip():
        return errors.append(f"empty document: {path}")


def validate_result(case, result, root=None):
    errors, limitations = [], []
    try:
        case = case if isinstance(case, dict) else src.read_json(case)
        if not isinstance(result, dict):
            root = root or Path(result).resolve().parent
            result = src.read_json(result)
        root = Path(root or "/app/output").resolve()
        schema = contract_schema(case.get("output_contract", {}))
        errors.extend(validate_schema(result, schema))
        for name in schema["required"]:
            if name in result and (result[name] is None or
                                   isinstance(result[name], str) and not present(result[name])):
                errors.append(f"empty required field: {name}")
        if not present(case.get("case_id")) or result.get("case_id") != case["case_id"]:
            errors.append("case_id mismatch")
        if not isinstance(result.get("exceptions"), list):
            errors.append("exceptions must be an array")
        if not isinstance(result.get("compliance_checks"), (dict, list)) or not result.get("compliance_checks"):
            errors.append("missing compliance checks")
        status = str(result.get("status", "")).lower()
        if status in {"partial", "failed", "error", "incomplete", "blocked", "fail"}:
            if not present(result.get("exceptions")):
                errors.append("incomplete result needs an explanation")
            limitations.append(status)
        elif status not in {"success", "succeeded", "completed", "complete", "passed", "pass", "ok", "done"}:
            if "enum" not in schema["properties"]["status"] and "const" not in schema["properties"]["status"]:
                errors.append("unknown result status")
        verified = {}
        def artifact(value, key, required_ext=None):
            if isinstance(value, dict):
                if required_ext and not any(k in value for k in ("path", "file", "file_path", "artifact_path",
                                                               "filename", "pptx", "pdf", "png")):
                    return errors.append(f"{key} needs a file path")
                for name, child in value.items():
                    ext = required_ext if name in ("path", "file", "file_path", "artifact_path", "filename",
                                                   "pptx", "pdf", "png") else None
                    artifact(child, name, ext)
            elif isinstance(value, list):
                if required_ext and not value:
                    return errors.append(f"{key} is empty")
                for child in value:
                    artifact(child, key, required_ext)
            elif required_ext or key.endswith(("_path", "_file", "_paths", "_files")) or key in {
                    "path", "file", "filename", "pptx", "pdf", "png", "files"} or (
                    isinstance(value, str) and re.fullmatch(r"[^\n]+\.(pptx|pdf|png|json|csv|txt|md)", value, re.I)):
                if not isinstance(value, str) or not value.strip():
                    return errors.append(f"{key} needs a file path")
                path = (root / value).resolve()
                if not path.is_relative_to(root):
                    return errors.append(f"{key} outside output directory")
                if required_ext and path.suffix.lower() not in required_ext:
                    return errors.append(f"{key} requires {required_ext}")
                if path not in verified:
                    verified[path] = check_file(path, errors)
        if isinstance(result.get("editable_source"), list):
            errors.append("editable_source must identify one presentation")
        artifact(result.get("editable_source"), "editable_source", (".pptx",))
        artifact(result.get("export_artifact"), "export_artifact", (".pdf", ".png"))
        content = result.get("content_map")
        if isinstance(content, str) or isinstance(content, dict) and "path" in content:
            location = content if isinstance(content, str) else content["path"]
            artifact(location, "content_map", (".json",))
            content = verified.get((root / location).resolve())
        if not isinstance(content, (dict, list)) or not content:
            errors.append("invalid content_map")
        for key, value in result.items():
            if key not in ROOT_FIELDS or key == "compliance_checks":
                artifact(value, key)
        sources = [p for p in verified if p.suffix.lower() == ".pptx"]
        if len(sources) == 1 and not errors:
            count = len(src.open_deck(sources[0]).slides)
            if isinstance(content, dict):
                if "deck_sha256" in content and content["deck_sha256"] != src.digest(sources[0].read_bytes()):
                    errors.append("content_map deck hash mismatch")
                if "slides" in content:
                    rows = content["slides"]
                    if not isinstance(rows, list) or len(rows) != count:
                        errors.append("content_map page count mismatch")
                    elif all(isinstance(row, dict) and "page" in row for row in rows):
                        if [row["page"] for row in rows] != list(range(1, count+1)):
                            errors.append("content_map page numbering mismatch")
                        if any("fingerprint" in row for row in rows):
                            actual = src.inspect_ppt(sources[0])["slides"]
                            if any(row.get("fingerprint") != slide["fingerprint"]
                                   for row, slide in zip(rows, actual)):
                                errors.append("content_map fingerprints mismatch")
            if any(v != count for p, v in verified.items() if p.suffix.lower() == ".pdf"):
                errors.append("PDF page count mismatch")
    except Exception as exc:
        errors.append(str(exc))
    return dict(status="FAIL" if errors else "PARTIAL" if limitations else "PASS",
                errors=errors, limitations=limitations, warnings=limitations)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="action", required=True)
    audit = cmds.add_parser("verify")
    audit.add_argument("--input-dir", default="/input")
    audit.add_argument("--template")
    audit.add_argument("--starter", "--starting-deck", "--baseline")
    audit.add_argument("--deck", default="/app/output/presentation.pptx")
    audit.add_argument("--allowed-pages", nargs="*", help="Original pages for edits, final positions for additions")
    audit.add_argument("--workorder", "--work-order")
    audit.add_argument("--expected-pages", type=int)
    audit.add_argument("--content-map")
    audit.add_argument("--outdir")
    audit.add_argument("--before-pngs", nargs="+")
    audit.add_argument("--after-pngs", nargs="+")
    audit.add_argument("--min-pt", type=float, default=10)
    audit.add_argument("--dpi", type=int, default=120)
    contract = cmds.add_parser("validate-result")
    contract.add_argument("--case", default="/input/case.json")
    contract.add_argument("--result", default="/app/output/result.json")
    contract.add_argument("--root")
    argv = sys.argv[1:]
    if argv and argv[0].startswith("--") and argv[0] != "--help":
        argv.insert(0, "verify")
    args = parser.parse_args(argv)
    if args.action == "verify":
        def optional(name):
            path = src.runtime_path(args.input_dir, name)
            return path if path.is_file() else None
        report = verify_and_render(args.deck, args.outdir or Path(args.deck).parent, args.dpi,
                                   template=args.template or optional("target-template.pptx"),
                                   starter=args.starter or optional("starting-deck.pptx"),
                                   workorder=args.workorder or optional("artifacts/slide-workorder.json"),
                                   allowed_pages=args.allowed_pages, content_map=args.content_map,
                                   min_pt=args.min_pt, expected_pages=args.expected_pages,
                                   before_pngs=args.before_pngs, after_pngs=args.after_pngs)
    else:
        report = validate_result(args.case, args.result, args.root)
    print(json.dumps({k: report[k] for k in ("status", "errors", "warnings", "render_status", "diff_contact_sheet") if k in report}, separators=(",", ":")))
    return {"PASS": 0, "PARTIAL": 0, "FAIL": 1}[report["status"]]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps(dict(status="FAIL", errors=[dict(code="invalid_input", detail=str(exc))], warnings=[])))
        sys.exit(1)
