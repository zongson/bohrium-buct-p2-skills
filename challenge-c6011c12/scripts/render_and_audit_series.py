"""Audit originals, reusable sources, exported graphics and result.json from disk."""
import sys
sys.dont_write_bytecode = True

import json
import tempfile
from pathlib import Path

from inspect_series import (box, number, SHAPES, TEXT, arguments, cascade, check_links, differences, inside,
                            local, parse_svg, png_info, read_json, svg_info, visible)
from unify_svg_series import (asset_records, normalizer, prompt, render, required_files, style_for,
                              targets, transform, metrics, write_result)


def tree(node):
    # Ignore XML indentation and attribute order, retain all mixed text and geometry.
    return (node.tag, sorted(node.items()), (node.text or "").strip(),
            [(tree(child), (child.tail or "").strip()) for child in node])


def outliers(root, style):
    palette = {style[k] for k in ("node_fill", "accent", "node_stroke", "edge_color", "text_color", "background")}
    palette.update(("none", "transparent"))
    problems = []
    for e, parents, own, effective in cascade(root):
        tag = local(e.tag)
        if tag in SHAPES | TEXT:
            for prop in ("fill", "stroke"):
                val = effective[prop]
                if val not in palette and not val.startswith("url("):
                    problems.append(prop+"="+val)
            if effective["stroke"] != "none" and effective["stroke-width"] not in {
                    style["stroke_width"], style["edge_width"]}:
                problems.append("stroke-width="+effective["stroke-width"])
            if tag in TEXT:
                if effective["font-family"] != style["font_family"]:
                    problems.append("font-family="+effective["font-family"])
                if effective["font-size"] not in {style["title_size"], style["font_size"]}:
                    problems.append("font-size="+effective["font-size"])
        for prop in ("stop-color", "background", "background-color", "color", "flood-color"):
            if prop in own and own[prop] not in palette:
                problems.append(prop+"="+own[prop])
    return sorted(set(problems))


def connections(root):
    result = []
    for row in cascade(root):
        e, parents, _, _ = row
        if visible(row) and local(e.tag) in {"line", "path", "polyline", "polygon"}:
            result.append(([p.get("transform") for p in parents], [
                e.get(k) for k in ("id", "d", "points", "x1", "x2", "y1", "y2",
                                   "transform", "data-from", "data-to")]))
    return result


def contract_errors(contract, result, out):
    errors = []
    for name in required_files(contract):
        path = inside(out, name)
        if not path.is_file() or not path.stat().st_size:
            errors.append("Required file missing: "+name)
        elif path.suffix == ".json":
            read_json(path)
        elif path.suffix == ".png":
            png_info(path)
        elif path.suffix == ".svg":
            check_links(parse_svg(path.read_bytes()))
    if not contract:
        return errors
    if isinstance(contract, list):
        return errors
    if not isinstance(contract, dict):
        return errors+["Unverifiable output_contract"]
    schemas = [contract.get(k) for k in ("result_schema", "result_json_schema", "result.json", "result_json")]
    if "properties" in contract or "$schema" in contract:
        schemas.append(contract)
    for entry in contract.get("required_files", []) or []:
        if isinstance(entry, dict) and str(entry.get("path", "")).endswith("result.json"):
            schemas.append(entry.get("schema", entry))
    for obj in [contract]+[s for s in schemas if isinstance(s, dict)]:
        for name in ("required_fields", "required_keys", "required_result_keys", "required_json_keys",
                     "result_required_fields", "required_result_fields", "result_json_required_fields",
                     "result_json_required_keys", "result_json_required", "required"):
            keys = obj.get(name, [])
            if isinstance(keys, list):
                for k in keys:
                    if isinstance(k, str) and "." not in k and k not in result:
                        errors.append("Missing result key: "+k)
    for schema in schemas:
        if not isinstance(schema, dict) or not any(k in schema for k in ("properties", "type", "$schema", "allOf")):
            continue
        def external_ref(item):
            if isinstance(item, list):
                return any(map(external_ref, item))
            if isinstance(item, dict):
                return any((key in {"$ref", "$dynamicRef"} and not str(val).startswith("#"))
                           or external_ref(val) for key, val in item.items())
            return False
        if external_ref(schema):
            errors.append("External schema references unsupported")
            continue
        try:
            import jsonschema
        except ImportError:
            errors.append("Cannot verify result schema without jsonschema")
            continue
        validator = jsonschema.validators.validator_for(schema)(schema)
        errors.extend("Schema: "+e.message for e in validator.iter_errors(result))
    return errors


def verify_preview(svg, png, row, errors, limitations):
    name = svg.name
    if not png.exists():
        if row.get("png") or row.get("preview") or row.get("renderer"):
            errors.append(name+": missing preview")
        elif not any("No verified PNG preview" in msg and row.get("source", "") in msg for msg in limitations):
            errors.append(name+": absent preview without limitation")
        return
    info = png_info(png)
    if info.get("blank"):
        errors.append(name+": blank preview")
    if row.get("preview", {}).get("sha256") != info["sha256"]:
        errors.append(name+": PNG digest mismatch")
    with tempfile.TemporaryDirectory() as tmp:
        new = Path(tmp)/"check.png"
        engine, check, notes = render(svg, new)
        if not engine:
            limitations.append(name+": preview could not be independently rendered")
        elif (check["width"], check["height"]) != (info["width"], info["height"]):
            errors.append(name+": PNG dimensions differ from render")
        elif row.get("renderer") in (None, engine) and info["sha256"] != check["sha256"]:
            try:
                from PIL import Image
                with Image.open(new) as a, Image.open(png) as b:
                    if a.convert("RGBA").tobytes() != b.convert("RGBA").tobytes():
                        errors.append(name+": preview pixels differ from SVG")
            except ImportError:
                errors.append(name+": PNG differs from independent render")


def audit(src, out):
    errors, limitations, reports = [], list(src.warnings), {}
    report = {"ok": False, "errors": errors, "warnings": limitations, "limitations": limitations, "figures": reports}
    try:
        out = Path(out).resolve()
        result = read_json(inside(out, "result.json"))
        if not isinstance(result, dict):
            raise ValueError("Missing or invalid result.json")
        for field in ("figures", "files", "metrics", "warnings"):
            if field not in result:
                errors.append("Missing result key: "+field)
        if result.get("warnings") != result.get("limitations"):
            errors.append("Inconsistent warnings")
        if ("case_id" not in result or result["case_id"] != src.case.get("case_id")
                or type(result["case_id"]) is not type(src.case.get("case_id"))):
            errors.append("case_id mismatch")
        if result.get("output_contract") != src.contract:
            errors.append("output_contract mismatch")
        for field in ("unified_style", "reusable_assets_map"):
            if result.get(field) != field+".json":
                errors.append("Invalid configuration reference: "+field)
        if not isinstance(result.get("limitations"), list):
            errors.append("Missing limitations")
        else:
            limitations.extend(result["limitations"])
        errors.extend(contract_errors(src.contract, result, out))
        style = style_for(src)
        records = asset_records(src)
        errors.extend(src.asset_errors)
        limitations.extend(src.warnings)
        if read_json(inside(out, "unified_style.json")) != style:
            errors.append("unified_style.json differs from source policy")
        if read_json(inside(out, "reusable_assets_map.json")) != records:
            errors.append("reusable_assets_map.json differs from source assets")
        figures = result.get("figures", [])
        rows = {r["source"]: r for r in figures}
        plan = targets(src)
        if set(rows) != set(plan) or len(rows) != len(figures) or not src.series:
            errors.append("Series inventory mismatch")
        used = set()
        expected_files = {"unified_style.json", "reusable_assets_map.json"}
        normalize = normalizer(src.terms)
        for p in src.svgs:
            try:
                svg, png = plan[p.name]
                path, preview = inside(out, svg), inside(out, png)
                expected_files.add(svg)
                if preview.exists():
                    expected_files.add(png)
                row = rows.get(p.name, {})
                if row.get("svg") != svg or row.get("png") != (png if preview.exists() else None):
                    errors.append(p.name+": result file reference mismatch")
                original = parse_svg(p.read_bytes())
                actual = parse_svg(path.read_bytes())
                check_links(actual)
                before, after = svg_info(original), svg_info(actual)
                reports[p.name] = after
                for field in ("viewBox", "width", "height", "node_count", "edge_count", "direction"):
                    if before[field] != after[field]:
                        errors.append(p.name+": "+field+" changed")
                if connections(original) != connections(actual):
                    errors.append(p.name+": connector geometry changed")
                if [normalize(t) for t in before["labels"]] != after["labels"]:
                    errors.append(p.name+": scientific text/qualifiers changed")
                deviations = outliers(actual, style)
                if deviations:
                    errors.append(p.name+": style outliers "+str(deviations))
                wanted, icons = transform(p, style, records, src.terms)
                actual_ids = [e.get("data-series-icon") for e in actual.iter() if e.get("data-series-icon")]
                used.update(actual_ids)
                if sorted(icons) != sorted(actual_ids) or icons != row.get("assets"):
                    errors.append(p.name+": asset use mismatch")
                if tree(wanted) != tree(actual):
                    errors.append(p.name+": SVG content differs from source-derived transformation")
                if after != row.get("summary"):
                    errors.append(p.name+": result summary mismatch")
                verify_preview(path, preview, row, errors, limitations)
            except Exception as exc:
                errors.append(p.name+": "+type(exc).__name__+" "+str(exc))
        missing = {r["id"] for r in records["assets"] if r.get("required", True)}-used
        if missing:
            errors.append("Unused assets: "+", ".join(sorted(missing)))
        if sorted(result.get("files", [])) != sorted(expected_files):
            errors.append("Result file list mismatch")
        if result.get("style_lock_prompt") != prompt(style, {k: v["labels"] for k, v in reports.items()}):
            errors.append("Style lock prompt mismatch")
        raster = [p for p in src.series if p.suffix.lower() == ".png"]
        for p in raster:
            original = png_info(p)
            if result.get("raster_inputs", {}).get(p.name, {}).get("sha256") != original["sha256"]:
                errors.append(p.name+": raster input mismatch")
            output = inside(out, p.name)
            if output.is_file():
                image = png_info(output)
                reports[p.name] = image
                if image.get("blank") or any(image[k] != original[k] for k in ("width", "height")):
                    errors.append(p.name+": blank or resized raster")
            else:
                errors.append(p.name+": missing raster output")
        if raster:
            report["manual_review_required"] = True
            limitations.append("Raster topology, labels and style require visual verification")
        report["differences"] = differences(reports)
        report["metrics"] = measured = metrics(src, reports)
        if measured["terms_hits"] != measured["terms_total"]:
            errors.append("terms.csv mismatch")
        if result.get("metrics") != measured:
            errors.append("Result metrics mismatch")
    except Exception as exc:
        errors.append(type(exc).__name__+" "+str(exc))
    limitations[:] = list(dict.fromkeys(limitations))
    report["ok"] = not errors and not report.get("manual_review_required", False)
    return report


def build_result(src, out):
    """Reconstruct the manifest from exports, ignoring any previous identity or metadata."""
    if src.case.get("case_id") in (None, ""):
        raise ValueError("case_id required in input case")
    out = Path(out).resolve()
    if not src.series or src.base.is_relative_to(out):
        raise ValueError("Missing series or invalid output directory")
    style = read_json(inside(out, "unified_style.json"))
    records = read_json(inside(out, "reusable_assets_map.json"))
    if style != style_for(src) or records != asset_records(src):
        raise ValueError("Missing or inconsistent reusable configurations")
    issues, figures, labels = list(dict.fromkeys(src.warnings)), [], {}
    for source, (svg, png) in targets(src).items():
        root = parse_svg(inside(out, svg).read_bytes())
        check_links(root)
        summary = svg_info(root)
        labels[source] = summary["labels"]
        path = inside(out, png)
        preview = png_info(path) if path.is_file() else None
        if not preview:
            issues.append(source+": No verified PNG preview")
        figures.append({"source": source, "svg": svg, "png": png if preview else None,
                        "renderer": None, "preview": preview, "summary": summary,
                        "assets": [e.get("data-series-icon") for e in root.iter() if e.get("data-series-icon")]})
    raster = {p.name: png_info(p) for p in src.series if p.suffix.lower() == ".png"}
    return write_result(src, out, figures, issues, raster, style, labels)


def geometry_preview(root):
    """Approximate basic primitives only. Never publish this as a rendered figure."""
    from PIL import Image, ImageDraw
    x, y, w, h = box(root)
    scale = 320/(h or 320)
    image = Image.new("RGB", (max(1, min(4096, round((w or 320)*scale))), 320), "white")
    draw = ImageDraw.Draw(image)
    for row in cascade(root):
        e, _, _, st = row
        if not visible(row):
            continue
        tag = local(e.tag)
        def val(k):
            return number(e.get(k))
        fill = None if st["fill"] in ("transparent", "none") else st["fill"]
        stroke = None if st["stroke"] == "none" else st["stroke"]
        try:
            if tag == "line":
                draw.line([(scale*(val("x"+i)-x), scale*(val("y"+i)-y)) for i in ("1","2")], stroke, 2)
            elif tag == "rect":
                l, t = scale*(val("x")-x), scale*(val("y")-y)
                draw.rectangle((l,t,l+scale*val("width"),t+scale*val("height")), fill, stroke)
            elif tag in ("ellipse", "circle"):
                cx, cy = val("cx")-x, val("cy")-y
                rx, ry = val("rx") or val("r"), val("ry") or val("r")
                draw.ellipse(tuple(scale*v for v in (cx-rx,cy-ry,cx+rx,cy+ry)), fill, stroke)
        except ValueError:
            continue
    return image


def comparison_sheet(src, out, target, previews=None):
    from PIL import Image, ImageDraw
    plan = list(targets(src).values())
    if previews and len(previews) != len(plan):
        raise ValueError("Expected one PNG per SVG in series order")
    panels, notes = [], []
    with tempfile.TemporaryDirectory() as tmp:
        for i, (svg, png) in enumerate(plan):
            path = inside(out, svg)
            root = parse_svg(path.read_bytes())
            check_links(root)
            preview = Path(previews[i]) if previews else inside(out, png)
            if not previews and not preview.is_file():
                preview = Path(tmp)/f"{i}.png"
                _, _, issues = render(path, preview)
                notes.extend(svg+": "+issue for issue in issues)
            if preview.is_file() or previews:
                if png_info(preview).get("blank"):
                    raise ValueError("Blank comparison preview "+svg)
                with Image.open(preview) as im:
                    panel = im.convert("RGBA")
                caption = path.name
            else:
                panel = geometry_preview(root).convert("RGBA")
                caption = path.name+" [geometry only]"
                notes.append(svg+": approximate geometry only; no transforms, paths, text or icons")
            panels.append((caption, panel))
    if not panels:
        raise ValueError("No SVG panels")
    height = 360
    widths = [max(1, round(height*im.width/im.height)) for _,im in panels]
    cells = [max(width, len(name)*8)+24 for (name,_), width in zip(panels,widths)]
    if sum(cells)*(height+48) > 50000000:
        raise ValueError("Oversized comparison sheet")
    sheet = Image.new("RGB", (sum(cells), height+48), "#eff3f7")
    draw = ImageDraw.Draw(sheet)
    x = 0
    for (name,im), width, cell in zip(panels,widths,cells):
        draw.text((x+12,10), name, fill="#192d40", font_size=14)
        im = im.resize((width,height), Image.Resampling.LANCZOS)
        left = x+(cell-width)//2
        draw.rectangle((left,36,left+width-1,35+height), "white")
        sheet.paste(im, (left,36), im)
        x += cell
    target = Path(target)
    if target.suffix.lower() != ".png" or target.resolve().is_relative_to(src.base) and not target.resolve().is_relative_to(out.resolve()):
        raise ValueError("Invalid comparison sheet path")
    protected = {inside(out, png) for _, png in plan}
    protected.update(Path(p).resolve() for p in previews or [])
    if target.resolve() in protected:
        raise ValueError("Comparison sheet would overwrite preview")
    target.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(target)
    return notes


if __name__ == "__main__":
    try:
        build = sys.argv[1:2] == ["build-result"]
        if build:
            sys.argv.pop(1)
        inputs, destination = arguments(__doc__, output=True, audit=True)
        if build:
            build_result(inputs, destination)
        if inputs.sheet:
            target = Path(inputs.sheet)
            if target.parent == Path("."):
                target = destination/target
            notes = comparison_sheet(inputs, destination, target, inputs.previews)
        report = audit(inputs, destination)
        if inputs.sheet:
            report["warnings"].extend(notes)
            report["comparison_sheet"] = str(target)
        report["case_id"] = inputs.case.get("case_id")
    except Exception as exc:
        report = {"ok": False, "errors": [type(exc).__name__+": "+str(exc)], "warnings": []}
    print(json.dumps(report, separators=(",", ":")))
    sys.exit(1 if report["errors"] else 0)
