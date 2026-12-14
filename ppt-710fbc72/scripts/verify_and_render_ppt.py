"""Audit an existing deck independently, render previews, or validate a case result."""
import argparse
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
from PIL import Image, ImageChops, ImageDraw, ImageFont
from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn

if __package__:
    from . import inspect_ppt_and_sources as src
else:
    import inspect_ppt_and_sources as src


def package_errors(path):
    errors = []
    with ZipFile(path) as z:
        names = set(z.namelist())
        if len(names) != len(z.namelist()) or z.testzip():
            errors.append(dict(code="invalid_zip"))
        slides = set()
        for part in names:
            if not part.endswith(".rels"):
                continue
            folder = posixpath.dirname(posixpath.dirname(part))
            for rel in ET.fromstring(z.read(part)):
                if rel.get("TargetMode") == "External":
                    continue
                target = unquote(rel.get("Target").split("#")[0])
                ref = posixpath.normpath(posixpath.join(folder, target)).lstrip("/")
                if ref not in names:
                    errors.append(dict(code="dangling_relationship", part=part, target=ref))
                if part == "ppt/_rels/presentation.xml.rels" and rel.get("Type") == RT.SLIDE:
                    slides.add((rel.get("Id"), ref))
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
            delta = max(abs(a-b) for a, b in zip(expected["box_emu"], box))
            issue("minor_position" if delta <= 45720 else "geometry_changed")
        idx = shape.placeholder_format.idx if role else None
        if expected.get("idx", idx) != idx:
            issue("placeholder_changed")
        if "text" in expected and getattr(shape, "text", None) != expected["text"]:
            issue("text_changed")
        if "rows" in expected and (not shape.has_table or expected["rows"] != [
                [c.text for c in row.cells] for row in shape.table.rows]):
            issue("table_changed")
        elif "merges" in expected and expected["merges"] != src.table_merges(shape.table):
            issue("table_merge_changed")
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
                width = sum(table.columns[k].width for k in range(j, j+cell.span_width))
                height = sum(table.rows[k].height for k in range(i, i+cell.span_height))
                warning = src.estimate(cell.text_frame, width, height, lambda _: 18)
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


def audit_page(slide, n, item, layouts, canvas, number, floor, issues, limits):
    def flag(code, **details):
        issues.append(dict(page=n, code=code, **details))

    if sum(r.reltype == RT.SLIDE_LAYOUT for r in slide.part.rels.values()) != 1:
        flag("layout_inheritance")
        return
    layout = slide.slide_layout
    key = layouts.get(layout.part)
    if (key is None
            or any(r.reltype == RT.THEME_OVERRIDE for r in slide.part.rels.values())
            or slide._element.xpath("./p:clrMapOvr/a:overrideClrMapping")):
        flag("layout_inheritance")
    if key != (item.get("master_index"), item.get("layout_index")) or item.get("layout_name") != layout.name:
        flag("layout_mismatch")
    if not present(item.get("evidence")):
        flag("missing_evidence")
    if not src.notes(slide).strip():
        flag("missing_notes" if item.get("notes") else "notes_absent")
    elif src.notes(slide) != item.get("notes"):
        flag("notes_mismatch")
    elif len(src.notes(slide).strip()) < 8:
        flag("short_notes")
    expected = {o["shape_id"]: o for o in item.get("objects", [])}
    footers, visible, placeholders = {}, [], set()
    for s in slide.shapes:
        def issue(code, **kw):
            flag(code, shape=s.name, shape_id=s.shape_id, **kw)

        role = src.kind(s)
        if role:
            idx = s.placeholder_format.idx
            base = layout.placeholders.get(idx)
            if base is None or src.kind(base) != role or idx in placeholders:
                issue("invalid_placeholder", idx=idx)
            elif role in src.LATENT | src.TITLES and src.geometry(s) != src.geometry(base):
                issue("footer_offset" if role in src.LATENT else "alignment_changed")
            placeholders.add(idx)
        obj = expected.pop(s.shape_id, {})
        if role in src.LATENT:
            footers[role] = s.text
            if role == "SLIDE_NUMBER" and (s.text != str(number) or not s.element.xpath(
                    ".//a:fld[@type='slidenum']")):
                issue("page_number")
        elif not obj:
            issue("unmapped_shape")
        if None in src.geometry(s):
            issue("missing_geometry")
            continue
        x, y, w, h = box = bounding_box(s)
        excess = max(-x, -y, x+w-canvas[0], y+h-canvas[1])
        if role in src.LATENT and 1 < excess <= 45720 and min(w, h) > 0:
            issue("footer_offset")
        elif excess > 1 or min(w, h) <= 0:
            issue("out_of_bounds")
        if hasattr(s, "shapes"):
            limits.append(f"page {n}: group children require manual layout inspection")
        for other, previous in visible:
            ratio = overlap(box, previous)
            if ratio >= .30:
                issue("severe_overlap", other=other, fraction=round(ratio, 4))
        visible.append((s.name, box))
        check_shape(s, obj, issue, floor)
    if expected:
        flag("missing_shapes", ids=sorted(expected))
    if footers != item.get("footers", {}):
        flag("footer_mismatch", actual=footers)
    if not visible or len(visible) == len(footers):
        flag("empty_slide")
    if not (placeholders - {p.placeholder_format.idx for p in layout.placeholders
                             if src.kind(p) in src.LATENT}):
        if any(src.kind(p) not in src.LATENT for p in layout.placeholders):
            flag("no_content_placeholder")
        else:
            limits.append(f"page {n}: layout lacks content placeholders; inspect fallback")


ADVISORY = {
    "short_notes", "notes_absent", "text_overflow", "footer_offset", "minor_position",
    "no_content_placeholder", "possible_font_substitution", "unembedded_font",
    "edge_contact", "pdf_text_review", "pdf_image_count", "deck_hash",
}


def classify(issues):
    warnings = [i for i in issues if i["code"] in ADVISORY]
    errors = [i for i in issues if i["code"] not in ADVISORY]
    return dict(errors=errors, warnings=warnings)


def verify_deck(template, deck, content_map, min_pt=10):
    issues, limits = [], []
    try:
        issues.extend(package_errors(deck))
        target, actual = Presentation(str(template)), Presentation(str(deck))
        # Compare against exactly the allowed deletion of sample navigation.
        src.detach_samples(target)
        mapping = content_map if isinstance(content_map, dict) else src.read_json(content_map)
        if mapping.get("template_sha256") != src.digest(Path(template).read_bytes()):
            issues.append(dict(code="template_hash"))
        if mapping.get("deck_sha256") != src.digest(Path(deck).read_bytes()):
            issues.append(dict(code="deck_hash"))
        canvas = (target.slide_width, target.slide_height)
        if canvas != (actual.slide_width, actual.slide_height):
            issues.append(dict(code="canvas_size"))
        first = int(target._element.get("firstSlideNum", "1"))
        if int(actual._element.get("firstSlideNum", "1")) != first:
            issues.append(dict(code="numbering_origin"))
        layouts = {}
        if len(target.slide_masters) != len(actual.slide_masters):
            issues.append(dict(code="master_count"))
        for i, (a, b) in enumerate(zip(target.slide_masters, actual.slide_masters)):
            if signature(a.part) != signature(b.part):
                issues.append(dict(code="master_or_theme_changed", master=i))
            if len(a.slide_layouts) != len(b.slide_layouts):
                issues.append(dict(code="layout_count", master=i))
            for j, (la, lb) in enumerate(zip(a.slide_layouts, b.slide_layouts)):
                if (signature(la.part) != signature(lb.part) or lb.slide_master.part is not b.part
                        or sum(r.reltype == RT.SLIDE_MASTER for r in lb.part.rels.values()) != 1):
                    issues.append(dict(code="layout_changed", master=i, layout=j))
                else:
                    layouts[lb.part] = (i, j)
        pages = mapping["slides"]
        if not len(actual.slides) or [p.get("page") for p in pages] != list(range(1, len(actual.slides)+1)):
            issues.append(dict(code="page_mapping"))
        for n, slide in enumerate(actual.slides, 1):
            try:
                audit_page(slide, n, pages[n-1] if n <= len(pages) else {}, layouts, canvas,
                           first+n-1, max(min_pt, 10), issues, limits)
            except Exception as exc:
                issues.append(dict(page=n, code="page_error", detail=str(exc)))
    except Exception as exc:
        issues.append(dict(code="invalid_input", detail=str(exc)))
    levels = classify(issues)
    return dict(status="failed" if levels["errors"] else "partial" if limits else "passed",
                issues=issues, limitations=limits, **levels)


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


def contact_sheet(pngs, output, columns=None):
    """Assemble supplied pages in caller order. Labels sit outside the thumbnails."""
    paths = list(map(Path, pngs))
    count = len(paths)
    if not count:
        raise ValueError("contact sheet needs at least one PNG")
    cols = min(count, columns or min(5, math.ceil(math.sqrt(count))))
    rows = math.ceil(count / cols)
    width = 360
    with Image.open(paths[0]) as first:
        height = max(90, min(480, round(width * first.height / first.width)))
    header, pad = 32, 12
    sheet = Image.new("RGB", ((width+pad)*cols+pad, (height+header+pad)*rows+pad), "#e8ecf2")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.load_default(size=18)
    except TypeError:
        font = ImageFont.load_default()
    for k, path in enumerate(paths):
        x, y = pad + (k % cols)*(width+pad), pad + (k // cols)*(height+header+pad)
        draw.rectangle((x, y, x+width-1, y+header-1), fill="#17344d")
        draw.text((x+10, y+5), f"Slide {k+1}", fill="white", font=font)
        with Image.open(path) as im:
            thumb = im.convert("RGB")
            thumb.thumbnail((width, height), Image.Resampling.LANCZOS)
            sheet.paste(thumb, (x+(width-thumb.width)//2, y+header+(height-thumb.height)//2))
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(output, "PNG")
    return dict(contact_sheet=str(output), grid=dict(rows=rows, columns=cols, count=count),
                contact_sheet_sha256=src.digest(output.read_bytes()))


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
            shutil.copyfile(png, dest)
            info.update(png=str(dest), sha256=src.digest(dest.read_bytes()))
            for field in ("blank", "edge_contact"):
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
            issues.append(dict(code="possible_font_substitution", fonts=report["missing_font_candidates"]))
    report["status"] = "review" if issues else "partial" if limits else "passed"
    report.update(classify(issues))
    if report["pages"]:
        report.update(contact_sheet([p["png"] for p in report["pages"]], folder/"slide_contact_sheet.png"))
        report["render_status"] = "failed" if report["errors"] else "rendered"
    else:
        report["render_status"] = "unavailable" if not report["errors"] else "failed"
    return report


def render_deck(deck, outdir, dpi=120):
    office = office_binary()
    if not office:
        return dict(status="unavailable", render_status="unavailable", pages=[],
                    limitations=["soffice/libreoffice not found; no export"])
    deck, outdir = Path(deck).resolve(), Path(outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    output = dict(status="failed", render_status="failed", renderer=office, pages=[], limitations=[])
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            profile = (tmp / "profile").as_uri()
            output["log"] = command([office, "-env:UserInstallation=" + profile, "--headless",
                                     "--convert-to", "pdf", "--outdir", str(tmp), str(deck)])
            fresh = tmp / (deck.stem + ".pdf")
            with fresh.open("rb") as stream:
                if stream.read(5) != b"%PDF-":
                    raise ValueError("invalid PDF export")
            pdf = outdir / "presentation.pdf"
            shutil.copyfile(fresh, pdf)
            output["pdf"] = str(pdf)
            output.update(pdf_checks(pdf, outdir, deck, dpi))
    except Exception as exc:
        output["errors"] = [dict(code="export_failed", detail=str(exc))]
        output["limitations"].append(f"export/scan failed: {exc}")
    return output


def verify_and_render(template, deck, content_map, outdir, min_pt=10, dpi=120, pngs=None):
    structural = verify_deck(template, deck, content_map, min_pt)
    if pngs:
        preview = dict(status="partial", render_status="supplied", pages=[],
                       limitations=["Supplied PNGs only. Their correspondence to the deck is unverified."])
        try:
            preview.update(contact_sheet(pngs, Path(outdir)/"slide_contact_sheet.png"))
            preview["pages"] = [dict(page=n, png=str(Path(p).resolve())) for n, p in enumerate(pngs, 1)]
            if len(pngs) != len(Presentation(str(deck)).slides):
                preview["errors"] = [dict(code="png_page_count")]
        except Exception as exc:
            preview["errors"] = [dict(code="invalid_png", detail=str(exc))]
    else:
        preview = render_deck(deck, outdir, dpi)
    errors = structural["errors"] + preview.get("errors", [])
    warnings = structural["warnings"] + preview.get("warnings", [])
    state = "failed" if errors else (
        "passed" if structural["status"] == preview["status"] == "passed" else "partial")
    return dict(status=state, structure=structural, render=preview,
                errors=errors, warnings=warnings, render_status=preview["render_status"],
                deck_sha256=src.digest(Path(deck).read_bytes()) if Path(deck).is_file() else None,
                limitations=structural["limitations"] + preview["limitations"],
                scope="Technical checks only. Inspect previews, source fidelity, font fallback and evidence manually.")


def contract_fields(contract):
    if isinstance(contract, list):
        names = [entry if isinstance(entry, str) else entry.get("name", entry.get("field"))
                 for entry in contract]
    elif isinstance(contract, dict):
        explicit = contract.get("required", contract.get("required_fields"))
        if isinstance(explicit, list):
            names = contract_fields(explicit)
        elif isinstance(contract.get("properties"), dict):
            names = list(contract["properties"])
        elif isinstance(contract.get("fields"), (list, dict)):
            names = contract_fields(contract["fields"])
        else:
            names = list(contract)
    else:
        raise ValueError("unrecognized output_contract")
    if any(not isinstance(n, str) or not n.strip() for n in names):
        raise ValueError("invalid field name")
    return list(dict.fromkeys(names))


def validate_result(case, result, root=None):
    """Check dynamic field coverage and artifact references, without inventing fields."""
    errors, limitations, partial = [], [], False
    try:
        case = case if isinstance(case, dict) else src.read_json(case)
        if not isinstance(result, dict):
            root = root or Path(result).resolve().parent
            result = src.read_json(result)
        root = Path(root or "/app/output").resolve()
        fields = contract_fields(case["output_contract"])
        if not fields:
            errors.append("empty output_contract")
        if not present(case.get("case_id")) or result.get("case_id") != case["case_id"]:
            errors.append("case_id mismatch")
        partial = str(result.get("status", "")).lower() in {"partial", "failed", "incomplete", "error"}
        if partial and not any(present(result.get(k)) for k in ("limitations", "exceptions", "errors", "uncertainty")):
            errors.append("partial status needs an explanation")

        def artifact(value, key):
            if isinstance(value, dict):
                for name, v in value.items():
                    artifact(v, name)
            elif isinstance(value, list):
                for v in value:
                    artifact(v, key)
            elif isinstance(value, str) and (key.endswith(("_path", "_file")) or
                    key in {"editable_source", "export_artifact", "pptx", "pdf", "png", "path", "content_map",
                            "contact_sheet", "slide_contact_sheet"}
                    or re.fullmatch(r"[^\n]+\.(pptx|pdf|png|json|csv|md|txt)", value, re.I)):
                if not value.strip() or value.startswith("/input/"):
                    if key.endswith(("_path", "_file")) or key in {
                            "editable_source", "export_artifact", "pptx", "pdf", "png", "content_map",
                            "contact_sheet", "slide_contact_sheet"}:
                        errors.append(f"{key}: not an output artifact")
                    return
                path = (root / value).resolve()
                if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size == 0:
                    errors.append(f"{key}: missing or outside output: {value}")
                    return
                suffix = path.suffix.lower()
                if key == "editable_source" and suffix != ".pptx":
                    errors.append("editable_source must be a PPTX")
                if suffix == ".pptx":
                    if not len(Presentation(str(path)).slides) or package_errors(path):
                        errors.append(f"{value}: invalid presentation")
                elif suffix == ".pdf":
                    with path.open("rb") as f:
                        if f.read(5) != b"%PDF-":
                            errors.append(f"{value}: invalid PDF")
                elif suffix == ".png":
                    with Image.open(path) as im:
                        im.verify()
                elif suffix == ".json":
                    src.read_json(path)

        for key in fields:
            if key not in result:
                errors.append(f"missing field: {key}")
                continue
            value = result[key]
            if value is None or (isinstance(value, str) and not value.strip()):
                (limitations if partial else errors).append(f"empty field: {key}")
            elif key in ("editable_source", "export_artifact", "content_map") and not value:
                (limitations if partial else errors).append(f"empty artifact: {key}")
            elif key == "content_map" and isinstance(value, (list, dict)):
                # Sources inside inline page evidence are inputs, not exported artifacts.
                if isinstance(value, list) and not all(isinstance(p, dict) for p in value):
                    errors.append("invalid content_map")
            elif key not in ("sources", "evidence", "exceptions", "limitations", "uncertainty", "changes",
                             "warnings", "errors", "compliance_checks", "master_inheritance", "case_id"):
                artifact(value, key)
    except Exception as exc:
        errors.append(str(exc))
    return dict(status="failed" if errors else "partial" if partial or limitations else "passed",
                errors=errors, warnings=[], limitations=limitations)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="action", required=True)
    audit = cmds.add_parser("verify", help="reopen, audit, export and scan")
    audit.add_argument("--template", required=True)
    audit.add_argument("--deck", required=True)
    audit.add_argument("--content-map", required=True)
    audit.add_argument("--outdir", "--out-dir", default="/app/output")
    audit.add_argument("--pngs", nargs="+", help="already rendered PNGs in page order")
    audit.add_argument("--case", help="also check a result against this contract")
    audit.add_argument("--result")
    audit.add_argument("--min-pt", type=float, default=10)
    audit.add_argument("--dpi", type=int, default=120)
    contract = cmds.add_parser("validate-result", help="check case_id, contract fields and files")
    contract.add_argument("--case", default="/input/case.json")
    contract.add_argument("--result", default="/app/output/result.json")
    sheet = cmds.add_parser("contact-sheet", help="assemble supplied images without claiming export")
    sheet.add_argument("--pngs", nargs="+", required=True)
    sheet.add_argument("--out-dir", "--outdir", default="/app/output")
    args = parser.parse_args()
    if args.action == "verify":
        report = verify_and_render(args.template, args.deck, args.content_map, args.outdir,
                                   args.min_pt, args.dpi, args.pngs)
        if args.case or args.result:
            contract_report = validate_result(args.case or "/input/case.json",
                                              args.result or Path(args.outdir)/"result.json")
            report["contract"] = contract_report
            report["errors"].extend(dict(code="contract", detail=e) for e in contract_report["errors"])
            if report["errors"]:
                report["status"] = "failed"
        src.write_json(Path(args.outdir)/"verification.json", report)
        report = dict(status=report["status"], render_status=report["render_status"],
                      structure=dict(status=report["structure"]["status"]),
                      render={k: report["render"][k] for k in ("status", "pdf", "contact_sheet", "grid")
                              if k in report["render"]},
                      page_count=len(report["render"]["pages"]),
                      errors=report["errors"][:10], warnings=report["warnings"][:10],
                      error_count=len(report["errors"]), warning_count=len(report["warnings"]),
                      limitations=report["limitations"][:5], verification=str(Path(args.outdir)/"verification.json"))
        if not report["page_count"]:
            report["render"]["pages"] = []
    elif args.action == "contact-sheet":
        try:
            report = dict(status="passed", render_status="supplied",
                          **contact_sheet(args.pngs, Path(args.out_dir)/"slide_contact_sheet.png"))
        except Exception as exc:
            report = dict(status="failed", errors=[str(exc)])
    else:
        report = validate_result(args.case, args.result)
    print(json.dumps(report, separators=(",", ":")))
    return int(report["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
