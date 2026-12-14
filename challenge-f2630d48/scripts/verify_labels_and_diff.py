"""Audit G04 output against original pixels, edits, measured layout and case contract.
Run with the same arguments as patch_figure_labels.py. Exit 1 on any failed check.
"""
import math
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

sys.dont_write_bytecode = True
import numpy as np
from PIL import Image, ImageChops, ImageOps, ImageDraw, ImageFont

from inspect_g04_case import fonts, load_png, ocr_backends, ocr_rows, read_json, write_json
from patch_figure_labels import (ACTION, HAN, RECT, SOURCE, TARGET, arguments, artifact_path, box,
                                 first, inputs, load_boxes, output_paths, render, warn)


def pixel_audit(source, output, boxes, buffer=1):
    if source.size != output.size or source.mode != output.mode:
        raise ValueError("Image size or mode mismatch")
    if type(buffer) is not int or not 0 <= buffer <= 3:
        raise ValueError("Pixel buffer must be 0..3")
    keep = np.ones((source.height, source.width), dtype=bool)
    edge = keep.copy()
    for rect in boxes:
        x, y, r, b = box(rect, source.size)
        edge[y:b, x:r] = False
        keep[max(y-buffer, 0):b+buffer, max(x-buffer, 0):r+buffer] = False
    count = int(keep.sum())
    if not count:
        raise ValueError("No non-target pixels to audit")
    diff = np.asarray(ImageChops.difference(source, output))
    mse = float(np.mean(np.square(diff[keep], dtype=np.float64)))
    if diff.ndim == 3:
        diff = diff.max(axis=2)
    outside = diff[keep]
    changed = int(np.count_nonzero(outside))
    return {"buffer_px": buffer, "audited_pixels": count, "changed_pixels": changed,
            "changed_ratio": changed/count, "max_error": int(outside.max()),
            "psnr_db": 10*math.log10(255**2/mse) if mse else "inf",
            "edge_changed_pixels": int(np.count_nonzero(diff[edge & ~keep])),
            "edge_max_error": int(diff[edge & ~keep].max(initial=0))}


def compact(text):
    return "".join(text.split())


def glossary(data):
    if isinstance(data, dict):
        data = first(data, ("terms", "glossary", "entries", "mapping", "translations"), data)
    if isinstance(data, dict):
        data = [{"source": key, **(value if isinstance(value, dict) else {"target": value})}
                for key, value in data.items() if key not in ("case_id", "version", "language")]
    result = {}
    for pair in data:
        src = first(pair, ("source", "en", "english", "original", "term", "src", "source_en"))
        dst = first(pair, ("target", "zh", "chinese", "translation", "preferred", "dst", "target_zh"))
        if not all(isinstance(s, str) and s.strip() for s in (src, dst)):
            raise ValueError("Invalid terms entry")
        if src in result and result[src] != dst:
            raise ValueError(f"Conflicting translations: {src}")
        result[src] = dst
    return result


def contains(text, phrase):
    boundary = r"(?<![A-Za-z0-9])" if re.match("[A-Za-z0-9]", phrase) else ""
    end = r"(?![A-Za-z0-9])" if re.search("[A-Za-z0-9]$", phrase) else ""
    return bool(re.search(boundary + re.escape(phrase) + end, text))


def semantic_checks(record, edit, terms, requirement):
    old, new, action = record["expected"], record["target"], record["action"]
    errors = []
    for key, names in (("action", ACTION), ("bbox", RECT), ("expected", SOURCE)):
        if first(requirement, names, record[key]) != record[key]:
            errors.append(f"case {key} mismatch")
    required = first(requirement, TARGET)
    if isinstance(required, str) and new != required:
        errors.append("case target mismatch")
    if isinstance(required, dict) and any(t not in new for t in required.values()):
        errors.append("case bilingual target mismatch")
    if any(w["code"] == "language_conflict" for w in record["warnings"]):
        errors.append("Conflicting language versions")
    if not old and terms:
        errors.append("missing expected source for glossary")
    if action == "delete":
        if old in terms and not required and first(requirement, ACTION) != "delete":
            errors.append(f"term mismatch: deleted required term {old}")
        return errors, []
    lang = record["language"]
    if lang == "en" and HAN.search(new):
        errors.append("English label would be translated without authorization")
    if action == "bilingual" and (lang != "bilingual" or not HAN.search(new)
                                  or not re.search("[A-Za-z]", new)):
        errors.append("invalid bilingual language")
    if lang == "zh" and action == "replace" and not edit.get("preserve_symbol"):
        if (not HAN.search(new) and re.search("[a-z]{3}", new)) or (
                HAN.search(new) and re.search(r"\b[A-Za-z]*[a-z]{3,}\b", new)
                and new not in terms.values()):
            errors.append("Chinese label required")
    if "".join(record["lines"]) != new.replace("\n", ""):
        errors.append("layout lost target text")
    if record["font_size"] < record["min_font_size"]:
        errors.append("font below minimum")
    a, t, c, d = record["ink_bbox"]
    x, y, r, b = record["bbox"]
    if not (x <= a < c <= r and y <= t < d <= b):
        errors.append("ink out of bounds")
    if old == new:
        errors.append("unchanged source text")
    checked = []
    for src, dst in terms.items():
        if not contains(old, src):
            continue
        if record["language"] == "en" and HAN.search(dst):
            continue
        checked.append(src)
        if action == "bilingual" and HAN.search(dst) and not contains(new, src):
            errors.append(f"missing bilingual term: {src}")
        if (old == src and action == "replace" and new != dst) or not contains(new, dst):
            errors.append(f"term mismatch: {src} -> {dst}")
    for obj in (requirement, edit):
        for key in ("required_phrases", "required_qualifiers", "preserve_terms",
                    "forbidden_terms", "forbidden_text"):
            phrases = obj.get(key, [])
            for phrase in [phrases] if isinstance(phrases, str) else phrases:
                if contains(new, phrase) == key.startswith("forbidden"):
                    errors.append(f"{key}: {phrase}")
    if action == "replace" and record["language"] == "en":
        # Catch dropped modifiers even when they were never copied into the edit plan.
        pattern = (r"\b(?:in vitro|in vivo|ex vivo|putative|predicted|estimated|adjusted|"
                   r"unadjusted|relative|normalized|normalised|approximately|potential|"
                   r"possible|apparent|significant(?:ly)?|non[- ]significant|only|not)\b")
        if required is None:
            for qualifier in re.findall(pattern, old, flags=re.I):
                if not contains(new.lower(), qualifier.lower()):
                    errors.append(f"lost qualifier: {qualifier}")
        if (len(old.split()) == 1 and contains(new, old) and old not in terms
                and not edit.get("retain_source") and required is None):
            errors.append(f"source token remains: {old}")
    return errors, checked


def recognize(crop, text):
    if crop.mode == "RGBA":
        bg = Image.new("RGB", crop.size, "white")
        bg.paste(crop, mask=crop.getchannel("A"))
        crop = bg
    gray = crop.convert("L")
    if np.median(np.asarray(gray)) < 128:
        gray = ImageOps.invert(gray)
    gray = ImageOps.expand(gray.resize((gray.width*2, gray.height*2)), 12, 255)
    name, rows, failures = ocr_rows(gray, backends=ocr_backends(), crop=True,
                                    chinese=bool(HAN.search(text)))
    if not name:
        return {"status": "ocr_unavailable", "warnings": failures}
    return {"backend": name, "text": "\n".join(row["text"] for row in rows),
            "warnings": failures}


def readback(crop, expected, formula=False, language_hint=None, adapter=None):
    if adapter is None:
        item = recognize(crop, language_hint or expected)
    else:
        name, rows, _ = ocr_rows(crop, adapter)
        item = {"backend": name, "text": "\n".join(row["text"] for row in rows)}
    if "text" in item:
        item["status"] = ("formula_manual_review" if formula else
                          "match" if compact(item["text"]) == compact(expected) else "mismatch")
    return item


def crops_sheet(source, output, records, dest):
    """Use a shared scale within each row. Alpha-only changes remain visible."""
    column = 460
    width = column*3
    faces = fonts()["cjk"] or fonts()["latin"]
    font = ImageFont.truetype(faces[0], 18) if faces else ImageFont.load_default()
    rows = []
    for i, record in enumerate(records, 1):
        x, y, r, b = record["bbox"]
        pad = max(6, min(30, (b-y)//4))
        rect = (max(0, x-pad), max(0, y-pad), min(source.width, r+pad), min(source.height, b+pad))
        left, right = source.crop(rect), output.crop(rect)
        diff = ImageChops.difference(left, right)
        if diff.mode == "RGBA":
            alpha = diff.getchannel("A")
            diff = ImageChops.lighter(diff.convert("RGB"), alpha.convert("RGB"))
        scale = min(4, (column-16)/left.width, 440/left.height)
        size = tuple(max(1, round(d*scale)) for d in left.size)
        label = record.get("box_id") or f"#{i:02d}"
        title = label + "   " + (record["target"].replace("\n", " / ") or "[delete]")
        lines = [""]
        for ch in title:
            if font.getlength(lines[-1]+ch) > width-32:
                lines.append("")
            lines[-1] += ch
        header = 42 + len(lines)*26
        row = Image.new("RGB", (width, size[1]+header+10), "#edf1f7")
        draw = ImageDraw.Draw(row)
        draw.multiline_text((12, 5), "\n".join(lines), font=font, fill="#192d48")
        for j, (name, crop) in enumerate(zip(("Original", "Edited", "AbsDiff"), (left, right, diff))):
            start = j*column + (column-size[0])//2
            draw.text((j*column+12, header-29), name, font=font, fill="#25568a")
            if crop.mode == "RGBA":
                bg = Image.new("RGB", crop.size, "white")
                bg.paste(crop, mask=crop.getchannel("A"))
                crop = bg
            row.paste(crop.resize(size, Image.Resampling.NEAREST), (start, header))
        rows.append(row)
    sheet = Image.new("RGB", (width, sum(row.height+3 for row in rows)), "#ffffff")
    top = 0
    for row in rows:
        sheet.paste(row, (0, top))
        top += row.height+3
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, format="PNG")


def file_name(item):
    if isinstance(item, dict):
        return first(item, ("path", "file", "filename", "name"))
    return item


def field_names(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [key for key, desc in value.items()
                if desc is not False and not (isinstance(desc, dict) and desc.get("required") is False)]
    return [file_name(f) for f in value if not isinstance(f, dict) or f.get("required", True)]


def required_keys(desc, prefix=""):
    """Read declared keys, including required children of required JSON objects."""
    if isinstance(desc, list):
        return {prefix + k for k in field_names(desc)}
    if not isinstance(desc, dict):
        return set()
    keys = set()
    for key in ("required_fields", "required_keys", "required", "required_json_fields"):
        if key in desc and not isinstance(desc[key], bool):
            keys.update(field_names(desc[key]))
    result = {prefix + k for k in keys}
    for key, child in desc.get("properties", {}).items():
        if key in keys:
            result.update(required_keys(child, prefix + key + "."))
    if "schema" in desc:
        result.update(required_keys(desc["schema"], prefix))
    return result


def contract_checks(case, out, report):
    """Normalize required files, JSON fields, per-file descriptors and inline schemas."""
    result = read_json(out / "result.json")
    if not isinstance(result, dict):
        raise ValueError("result.json must be an object")
    errors = []
    if result.get("case_id") != case["case_id"]:
        errors.append("result case_id mismatch")
    if report.get("case_id") != case["case_id"]:
        errors.append("labels_check case_id mismatch")
    paths = output_paths(case)
    figure_name, check_name = (artifact_path(out, paths[key]).relative_to(out).as_posix()
                               for key in ("figure", "labels_check"))
    for key, path in paths.items():
        if result.get(key) != path or result.get(key+"_path", path) != path:
            errors.append(f"result {key} path mismatch")
    contract = case.get("output_contract", {})
    if isinstance(contract, list):
        contract = {"required_files": contract}
    files = {figure_name: set(), "result.json": {"case_id", "figure", "labels_check"},
             check_name: {"case_id", "edits", "ok", "diff"}}

    def register(path, desc=None):
        if desc is False or (isinstance(desc, dict) and desc.get("required") is False):
            return
        if not isinstance(path, str) or not path:
            raise ValueError("Missing output filename in contract")
        name = PurePosixPath(path.removeprefix("/app/output/").removeprefix("./"))
        if name.is_absolute() or not (out / name).resolve().is_relative_to(out.resolve()):
            raise ValueError(f"Unsafe contract path: {path}")
        files.setdefault(str(name), set()).update(required_keys(desc))

    for key in ("required_files", "files", "outputs", "artifacts", "required_outputs",
                "required_artifacts", "required"):
        items = contract.get(key, [])
        if isinstance(items, dict):
            for name, item in items.items():
                if isinstance(item, dict):
                    name = file_name(item) or name
                elif isinstance(item, str) and "." in item and "." not in name:
                    name = item
                register(name, item)
        else:
            for item in [items] if isinstance(items, str) else items:
                name = file_name(item)
                if key == "required" and isinstance(name, str) and "." not in name:
                    files["result.json"].add(name)
                else:
                    register(name, item)
    for key, value in contract.items():
        if key.endswith((".png", ".json", ".csv", ".txt", ".pdf")):
            register(key, value)
        if key in ("result", "result_json", "result_schema", "result_json_schema",
                   "labels_check", "labels_check_json", "labels_check_schema"):
            register(check_name if key.startswith("labels") else "result.json", value)
        if key in ("required_fields", "required_json_fields", "required_keys",
                   "result_fields", "result_required_fields", "required_result_fields",
                   "result_json_required_fields", "required_result_keys", "result_required_keys",
                   "result_json_fields", "result_json_required_keys", "labels_check_required_fields",
                   "required_result_json_fields", "required_result_json_keys", "result_json_required"):
            if isinstance(value, dict) and any(k.endswith(".json") for k in value):
                for name, keys in value.items():
                    register(name, {"required_fields": keys})
            else:
                name = check_name if key.startswith("labels") else "result.json"
                register(name, {"required_fields": value})
    # A previous completed check must also satisfy the contract before replacement.
    # This catches a modified or foreign labels_check on a repeat audit.
    previous = out / check_name
    if previous.is_file():
        prior = read_json(previous)
        if prior.get("case_id") != case["case_id"]:
            errors.append("labels_check case_id mismatch")
    else:
        prior = None
    for name, keys in files.items():
        if name == check_name:
            for obj in [report] + ([prior] if prior is not None and prior.get("ok") is not False else []):
                errors.extend(missing_fields(name, obj, keys))
            continue
        dest = out / name
        if not dest.is_file() or dest.stat().st_size == 0:
            errors.append(f"missing required file: {name}")
            continue
        if name.endswith(".json"):
            errors.extend(missing_fields(name, read_json(dest), keys))
    return list(dict.fromkeys(errors))


def missing_fields(name, obj, keys):
    for key in sorted(keys):
        current = obj
        for part in key.split("."):
            if not isinstance(current, dict) or part not in current or current[part] is None:
                yield f"missing field {name}: {key}"
                break
            current = current[part]


def verify(input_dir, edits, output_dir, manifest, original=None, buffer=1,
           ocr_boxes=None, ocr_adapter=None, crops_sheet_out=None):
    out = Path(output_dir)
    check_file = out / "labels_check.json"
    errors, warnings = [], []
    report = {"ok": False, "errors": errors, "warnings": warnings, "edits": [],
              "ocr_status": "not_run", "ocr_loopback": "not_run"}
    try:
        im, case, spec, rules = inputs(input_dir, original, edits)
        report["case_id"] = case["case_id"]
        paths = output_paths(case)
        check_file = artifact_path(out, paths["labels_check"])
        figure = load_png(artifact_path(out, paths["figure"]))
        report["image"] = {"size": figure.size, "mode": figure.mode,
                           "size_match": im.size == figure.size, "mode_match": im.mode == figure.mode}
        boxes = load_boxes(ocr_boxes, edits, im, case, warnings)
        expected, records = render(im, spec, case, rules, boxes, warnings)
        diff = report["diff"] = pixel_audit(im, figure, [r["bbox"] for r in records], buffer)
        if diff["changed_pixels"]:
            errors.append("non-target pixels changed")
        if diff["edge_changed_pixels"]:
            if diff["edge_max_error"] > 3:
                errors.append("large change in buffer")
            else:
                warn(warnings, "edge_perturbation", pixels=diff["edge_changed_pixels"])
        if crops_sheet_out:
            crops_sheet(im, figure, records, crops_sheet_out)
            report["crops_sheet"] = str(crops_sheet_out)
        measured = read_json(manifest)
        if (measured.get("case_id") != case["case_id"]
                or measured.get("edits") != json.loads(json.dumps(records))):
            errors.append("measured manifest mismatch")
        if len(records) != len(spec["edits"]):
            errors.append("missing planned edit")
        terms_path = Path(input_dir) / "terms.json"
        terms = glossary(read_json(terms_path)) if terms_path.exists() else {}
        requirements = first(case, ("required_edits", "edits", "corrections", "required_replacements"), [])
        if isinstance(requirements, dict):
            requirements = [{"source": k, "target": v} for k, v in requirements.items()]
        by_id = {req["id"]: req for req in requirements if isinstance(req, dict) and "id" in req}
        if by_id and set(by_id) != {r["id"] for r in records}:
            errors.append("case edit ids mismatch")
        if requirements and len(requirements) != len(records):
            errors.append("case edit count mismatch")
        statuses, targets = set(), set()
        for record in records:
            i = record["index"]
            edit = spec["edits"][i]
            req = by_id.get(record["id"], requirements[i] if i < len(requirements) else {})
            issues, checked = semantic_checks(record, edit, terms, req)
            rect = record["bbox"]
            actual = figure.crop(rect)
            matches = expected.crop(rect).tobytes() == actual.tobytes()
            if not matches:
                issues.append("target pixels differ from planned render")
            if actual.tobytes() == im.crop(rect).tobytes():
                issues.append("target pixels unchanged")
            formula = record["action"] == "formula"
            old, new = record["expected"], record["target"]
            # The injected loopback adapter sees precisely one edited crop per edit.
            src = (readback(im.crop(record["erase_bbox"]), old, formula)
                   if old and ocr_adapter is None else {"status": "not_run"})
            dst = readback(actual, new, formula, new or old, ocr_adapter)
            targets.add(dst["status"])
            for role, item in (("source", src), ("target", dst)):
                if item["status"] != "not_run":
                    statuses.add(item["status"])
                if item["status"] == "mismatch":
                    issues.append(f"{role} OCR mismatch")
                if item.get("warnings"):
                    warnings.extend({"index": i, **w} for w in item["warnings"])
            if old and not formula and contains(dst.get("text", ""), old) and not contains(new, old):
                issues.append("source text remains in target OCR")
            report["edits"].append({**record, "pixel_match": matches, "checked_terms": checked,
                                    "source_ocr": src, "target_ocr": dst, "errors": issues,
                                    "ok": not issues})
            errors.extend(f"edit {i}: {s}" for s in issues)
        combined = "\n".join(record["target"] for record in records)
        for key in ("required_phrases", "required_qualifiers", "forbidden_terms", "forbidden_text"):
            phrases = case.get(key, [])
            for phrase in [phrases] if isinstance(phrases, str) else phrases:
                if contains(combined, phrase) == key.startswith("forbidden"):
                    errors.append(f"case {key}: {phrase}")
        if "ocr_unavailable" in statuses:
            warn(warnings, "ocr_unavailable", checks=["pixels", "layout", "terms"])
        if "formula_manual_review" in statuses:
            warn(warnings, "formula_manual_review")
        report["ocr_status"] = ("ocr_unavailable" if statuses == {"ocr_unavailable"} else
                                "mismatch" if "mismatch" in statuses else
                                "partial" if statuses != {"match"} else "match")
        report["ocr_loopback"] = ("unavailable" if targets == {"ocr_unavailable"} else
                                  "mismatch" if "mismatch" in targets else
                                  "match" if targets == {"match"} else "partial")
        report["manual_review_required"] = bool(statuses & {"mismatch", "formula_manual_review"})
        report["status"] = "ERROR" if errors else "WARNING" if warnings else "PASS"
        errors.extend(contract_checks(case, out, report))
    except (ValueError, KeyError, TypeError, OSError, SyntaxError, IndexError, AttributeError,
            RuntimeError, ImportError) as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    report["ok"] = not errors
    report["status"] = "ERROR" if errors else "WARNING" if warnings else "PASS"
    write_json(check_file, report)
    return report


if __name__ == "__main__":
    parser = arguments(__doc__)
    parser.add_argument("--buffer", type=int, default=1)
    parser.add_argument("--crops-sheet-out", type=Path)
    audit = verify(**vars(parser.parse_args()))
    print(json.dumps({key: audit.get(key) for key in
                      ("ok", "status", "case_id", "diff", "ocr_loopback", "errors", "warnings")},
                     separators=(",", ":")))
    sys.exit(0 if audit["ok"] else 1)
