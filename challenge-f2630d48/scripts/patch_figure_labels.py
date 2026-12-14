"""Patch G04 labels in half-open pixel xyxy boxes. Example edits.json:
{"language":"en","edits":[{"action":"replace","expected":"MAPs","target":"MMPs",
"bbox":[10,20,114,50],"font_size":20,"min_font_size":12,"align":"center",
"background":"interpolate","color":"#202020"}],"result":{}}
Use bilingual with target={"zh":"...","en":"..."} and language=bilingual.
Use formula with a MathText expression. Delete has no target.
Optional erase_bbox lies inside bbox and narrows restoration for long replacements.
Use result for case-specific result fields. Measurements stay in the work dir.
"""
import argparse
from difflib import SequenceMatcher
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont
from inspect_g04_case import fonts, load_png, read_json, supports, write_json

HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
TOKEN = re.compile(r"[（《「『【“‘(]*"
                   r"(?:[\u3400-\u9fff\uf900-\ufaff]|[^\s\u3400-\u9fff\uf900-\ufaff"
                   r"（《「『【“‘(，。；：！？、）》」』】”’]+|[^\s])"
                   r"[,.:;!?，。；：！？、）》」』】”’)%]*|[^\S\n]+")
LANG_KEYS = ("target_language", "language_version", "output_language", "language")


def first(data, keys, default=None):
    return next((data[k] for k in keys if k in data), default)


def language(value):
    if not value:
        return None
    code = str(value).strip().lower().replace("_", "-")
    for lang, names in {
        "en": ("en", "en-us", "en-gb", "english", "英文", "英语", "english-only"),
        "zh": ("zh", "zh-cn", "zh-hans", "cn", "chinese", "中文", "简体中文", "chinese-only"),
        "bilingual": ("bilingual", "zh-en", "en-zh", "zh+en", "en+zh", "中英双语", "双语"),
        "preserve": ("preserve", "original", "unchanged", "same", "keep", "source"),
    }.items():
        if code in names:
            return lang
    return None


def case_language(case):
    for obj in (case, case.get("requirements"), case.get("output_contract")):
        if isinstance(obj, dict):
            value = first(obj, LANG_KEYS[:-1])
            if value:
                return language(value)
    return None


SOURCE = ("expected", "expected_text", "expected_original", "source", "expected_original_text",
          "source_text", "old_text", "old", "original_text", "match_text")
TARGET = ("target", "target_text", "new_text", "text", "formula", "latex")
ACTION = ("action", "op", "type")
RECT = ("bbox", "box", "rect")


def warn(warnings, code, **data):
    if warnings is not None:
        warnings.append({"code": code, **data})


def integer(value, default, low, high, warnings, field):
    try:
        n = round(float(value))
        if low <= n <= high:
            return n
        n = min(high, max(low, n))
    except (TypeError, ValueError, OverflowError):
        n = default
    warn(warnings, "adjusted", field=field, value=n)
    return n


def locate(edit, boxes, size, warnings):
    explicit = first(edit, RECT)
    if explicit is not None:
        return box(explicit, size), {}
    key = edit.get("box_id")
    query = str(edit.get("match_text") or first(edit, SOURCE, "")).strip()
    if key:
        hits = [item for item in boxes if item.get("box_id") == key]
    elif query:
        def score(item):
            word = str(item.get("text", "")).strip()
            if word == query:
                return 4
            if word.casefold() == query.casefold():
                return 3
            a, b = ("".join(s.casefold().split()) for s in (query, word))
            if a in b:
                return 2
            # Allow minor OCR substitutions inside a longer line.
            if len(a) < 4:
                return 0
            return max((SequenceMatcher(None, a, b[i:i+len(a)]).ratio()
                        for i in range(max(1, len(b)-len(a)+1))), default=0)
        ranked = [(score(row), row) for row in boxes]
        best = max((s for s, _ in ranked), default=0)
        hits = [row for s, row in ranked if s == best and s >= .75]
        if best < 3 and hits:
            warn(warnings, "partial_match", query=query)
    else:
        hits = []
    if len(hits) != 1:
        warn(warnings, "ambiguous_match" if hits else "unresolved", query=key or query)
        return None, {}
    hit = hits[0]
    x, y, r, b = box(hit["bbox"], size)
    pad = integer(edit.get("pad_px", 0), 0, -(min(r-x-1, b-y-1)//2), max(size), warnings, "pad_px")
    return box([max(0, x-pad), max(0, y-pad), min(size[0], r+pad), min(size[1], b+pad)], size), hit


def normalize_edit(edit, spec, case, hit, warnings):
    action = str(first(edit, ACTION, "replace")).lower()
    if action not in ("replace", "delete", "bilingual", "formula"):
        warn(warnings, "unknown_action", value=action)
        return None
    expected = first(edit, SOURCE[:-1]) or hit.get("text") or edit.get("match_text") or ""
    if not isinstance(expected, str) or not expected.strip():
        expected = ""
        warn(warnings, "missing_expected")
    target = first(edit, TARGET, "")
    if action == "delete":
        target = ""
    if action == "bilingual":
        pair = target or edit
        if isinstance(pair, dict):
            zh = first(pair, ("zh", "text_zh", "target_zh"), "")
            en = first(pair, ("en", "text_en", "target_en"), "")
            target = "\n".join((en, zh) if edit.get("order") == "en-zh" else (zh, en))
    if not isinstance(target, str) or (action != "delete" and not target.strip()):
        warn(warnings, "missing_target")
        return None
    requested = case_language(case)
    for obj in (edit, spec):
        if first(obj, LANG_KEYS) and not language(first(obj, LANG_KEYS)):
            warn(warnings, "unknown_language")
    global_lang = language(first(spec, LANG_KEYS))
    local_lang = language(first(edit, LANG_KEYS))
    lang = requested or global_lang or local_lang or (
        "bilingual" if action == "bilingual" else "preserve")
    if lang != "bilingual" and any(v and v != lang for v in (global_lang, local_lang)):
        warn(warnings, "language_conflict")
    if lang == "preserve":
        lang = "zh" if HAN.search(expected or target) else "en"
    return action, expected, target, lang


def box(value, size):
    if (isinstance(value, (tuple, list)) and len(value) == 4
            and all(type(v) is int for v in value)):
        x, y, r, b = value
        if 0 <= x < r <= size[0] and 0 <= y < b <= size[1]:
            return tuple(value)
    raise ValueError(f"Invalid bbox {value}")


def color(value, mode):
    try:
        if isinstance(value, str):
            return ImageColor.getcolor(value, mode)
        if type(value) is int and mode == "L" and 0 <= value <= 255:
            return value
        if isinstance(value, (tuple, list)) and len(value) in (3, 4) and all(
                type(n) is int and 0 <= n <= 255 for n in value):
            return Image.new("RGBA", (1, 1), tuple(value)).convert(mode).getpixel((0, 0))
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def restore(im, rect, edit, warnings=None, info=None):
    """Interpolate opposite strip medians, weighting the nearer axis more heavily.
    On a ramp, Telea repairs the residual after removing the local linear trend.
    """
    x, y, r, b = rect
    w, h = r-x, b-y
    method = first(edit, ("background", "background_mode", "repair", "erase_mode"), "auto")
    if info is None:
        info = {}
    if method in ("solid", "fill"):
        fill = color(edit.get("background_color"), im.mode)
        if fill is not None:
            info["background"] = "solid"
            return Image.new(im.mode, (w, h), fill)
        warn(warnings, "invalid_background_color")
        method = "auto"
    if method not in ("median", "sample", "interpolate", "border_interp", "auto", "inpaint"):
        warn(warnings, "unknown_background")
        method = "auto"
    edges = []
    u = np.arange(1, w+1)[None, :, None]
    v = np.arange(1, h+1)[:, None, None]
    for bounds, axis, distance in (
        ((max(0, x-3), y, x, b), 1, u),
        ((r, y, min(im.width, r+3), b), 1, w+1-u),
        ((x, max(0, y-3), r, y), 0, v),
        ((x, b, r, min(im.height, b+3)), 0, h+1-v),
    ):
        strip = im.crop(bounds)
        if min(strip.size):
            arr = np.asarray(strip).reshape(strip.height, strip.width, -1)
            offset = (arr.shape[axis]-1)/2
            edges.append((np.median(arr, axis=axis, keepdims=True), 1/(distance+offset)))
    if not edges:
        warn(warnings, "no_surrounding_pixels")
        edges = [(np.asarray(im).reshape(h, w, -1), 1)]
        method = "median"
    samples = np.vstack([a.reshape(-1, a.shape[-1]) for a, _ in edges])
    center = np.median(samples, axis=0)
    if method in ("median", "sample") or np.ptp(samples, axis=0).max() <= 1:
        info["background"] = "median"
        out = np.broadcast_to(center, (h, w, len(center)))
    else:
        info["background"] = "interpolate"
        out = sum(a*weight for a, weight in edges) / sum(weight for _, weight in edges)
        out = np.broadcast_to(out, (h, w, len(center)))
        if method in ("auto", "inpaint"):
            try:
                import cv2
                region = (max(0, x-8), max(0, y-8), min(im.width, r+8), min(im.height, b+8))
                a, t = x-region[0], y-region[1]
                data = np.asarray(im.crop(region)).reshape(region[3]-region[1], region[2]-region[0], -1)
                mask = np.zeros(data.shape[:2], np.uint8)
                mask[t:t+h, a:a+w] = 255
                # Detrend smooth backgrounds. Direct Telea flattens long linear ramps.
                yy, xx = np.nonzero(mask == 0)
                basis = np.column_stack((xx, yy, np.ones_like(xx)))
                coeff = np.linalg.lstsq(basis, data[yy, xx], rcond=None)[0]
                residual = data[yy, xx] - basis @ coeff
                smooth = np.max(np.abs(residual)) <= 5
                layers = []
                for i, channel in enumerate(data.transpose(2, 0, 1)):
                    layer = channel.copy()
                    if smooth:
                        layer[yy, xx] = np.rint(128+residual[:, i]).astype(np.uint8)
                    layers.append(cv2.inpaint(layer, mask, 3, cv2.INPAINT_TELEA)[t:t+h, a:a+w])
                repaired = np.stack(layers, axis=2).astype(float)
                if smooth:
                    trend = (u-1+a)*coeff[0] + (v-1+t)*coeff[1] + coeff[2]
                    repaired = trend + (repaired-128)*min(1., float(np.std(residual)))
                out = repaired
                info["background"] = "telea"
            except Exception as exc:
                warn(warnings, "interpolation_fallback", reason=type(exc).__name__)
    out = np.clip(np.rint(out), 0, 255).astype("uint8")
    return Image.fromarray(out[:, :, 0] if im.mode == "L" else out)


@lru_cache(maxsize=128)
def face(path, size):
    return ImageFont.truetype(path, size)


def font_paths(text, style, warnings=None):
    paths = {}
    for c in sorted(set(text) - {"\n"}):
        kind = "cjk" if HAN.search(c) else "latin"
        alt = "latin" if kind == "cjk" else "cjk"
        preferred = first(style, (kind + "_font_path", kind + "_font", "font_path"))
        if preferred and (not isinstance(preferred, str) or not Path(preferred).is_file()):
            if warnings is not None and not any(w["code"] == "font_fallback" for w in warnings):
                warn(warnings, "font_fallback")
            preferred = None
        choices = ([preferred] if preferred else []) + fonts()[kind] + fonts()[alt]
        for path in dict.fromkeys(choices):
            try:
                available = supports(path, c)
            except OSError:
                continue
            if available:
                paths[c] = path
                break
        else:
            raise ValueError(f"No font for U+{ord(c):04X}")
    return paths


def shape(line, paths, size):
    runs = []
    left = top = right = bottom = x = 0
    for ch in line:
        if runs and runs[-1][0] == paths[ch]:
            runs[-1][1] += ch
        else:
            runs.append([paths[ch], ch])
    pieces = []
    for path, word in runs:
        font = face(path, size)
        a, t, r, b = font.getbbox(word, anchor="ls")
        left, top = min(left, x+a), min(top, t)
        right, bottom = max(right, x+r), max(bottom, b)
        pieces.append((x, word, font))
        x += math.ceil(font.getlength(word))
    return right-left, max(1, bottom-top), left, top, pieces


def aligned(space, align):
    return {"left": 0, "center": space // 2, "right": space}[align]


def text_mask(target, width, height, size, paths, align, gap):
    lines = []
    for paragraph in target.split("\n"):
        line = ""
        for token in TOKEN.findall(paragraph):
            if line.strip() and shape((line+token).rstrip(), paths, size)[0] > width:
                lines.append(line)
                line = ""
            line += token
        lines.append(line)
    if "".join(lines) != target.replace("\n", ""):
        return None
    shaped = [shape(s.rstrip(), paths, size) for s in lines]
    w = max(s[0] for s in shaped)
    h = sum(s[1] for s in shaped) + gap * (len(lines)-1)
    if not w or w > width or h > height:
        return None
    mask = Image.new("L", (w, h))
    draw = ImageDraw.Draw(mask)
    y = 0
    for lw, lh, left, top, pieces in shaped:
        offset = aligned(w - lw, align) - left
        for x, word, font in pieces:
            draw.text((offset+x, y-top), word, font=font, anchor="ls", fill=255)
        y += lh + gap
    return mask, lines


@lru_cache(maxsize=1)
def math_parser():
    from matplotlib.mathtext import MathTextParser
    return MathTextParser("agg")


def formula_mask(target, size, style):
    from matplotlib.font_manager import FontProperties
    expr = target if target.startswith("$") and target.endswith("$") else "$" + target + "$"
    prop = FontProperties(size=size, math_fontfamily=style.get("math_fontfamily", "dejavusans"))
    alpha = np.asarray(math_parser().parse(expr, dpi=288, prop=prop).image)
    mask = Image.fromarray(alpha)
    if not mask.getbbox():
        raise ValueError("Empty formula")
    mask = mask.crop(mask.getbbox())
    return mask.resize(tuple(math.ceil(n / 4) for n in mask.size), Image.Resampling.LANCZOS)


def simple_formula(expr):
    """Lossless fallback for simple upright letter runs and numeric scripts only."""
    if expr.startswith("$") and expr.endswith("$"):
        expr = expr[1:-1]
    expr = re.sub(r"\\mathrm\{([a-zA-Z0-9]+)\}", r"\1", expr)
    digits = "0123456789+-"
    maps = {"_": str.maketrans(digits, "₀₁₂₃₄₅₆₇₈₉₊₋"),
            "^": str.maketrans(digits, "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")}

    def script(match):
        return (match[2] or match[3]).translate(maps[match[1]])

    expr = re.sub(r"([_^])(?:\{([0-9+-]+)\}|([0-9+-]))", script, expr)
    return None if re.search(r"[\\{}$^_]", expr) else expr


def contrast_ink(canvas, value, warnings):
    ink = color(value, canvas.mode)
    if ink is None:
        warn(warnings, "invalid_color")
        ink = color("#161616", canvas.mode)
    white = Image.new("RGBA", canvas.size, "white")
    bg = Image.alpha_composite(white, canvas.convert("RGBA")).convert("RGB")
    bg = np.median(np.asarray(bg), axis=(0, 1))
    fg = Image.new(canvas.mode, (1, 1), ink).convert("RGBA").getpixel((0, 0))

    def luminance(rgb):
        v = rgb / 255
        return float(np.where(v <= .04045, v/12.92, ((v+.055)/1.055)**2.4)
                     @ [.2126, .7152, .0722]) + .05

    back = luminance(bg)
    front = luminance(bg + (np.array(fg[:3])-bg)*fg[3]/255)
    if max(back, front) < 3*min(back, front):
        ink = color("black" if back/.05 >= 1.05/back else "white", canvas.mode)
        warn(warnings, "contrast_adjusted")
    return ink


def typeset(canvas, target, action, style, minimum, warnings):
    pad = integer(style.get("padding", 1), 1, 0, (min(canvas.size)-1)//2, warnings, "padding")
    width, height = (d - 2*pad for d in canvas.size)
    align = style.get("align", "center")
    if align not in ("left", "center", "right"):
        warn(warnings, "invalid_align")
        align = "center"
    default = max(minimum, min(36, height))
    size = integer(style.get("font_size", default), default, minimum, 2048, warnings, "font_size")
    gap = (integer(style["line_gap"], 2, 0, height, warnings, "line_gap")
           if "line_gap" in style else None)
    display = target
    if action == "formula":
        try:
            formula_mask(target, minimum, style)
        except Exception as exc:
            warn(warnings, "mathtext_unavailable", reason=type(exc).__name__)
            display = simple_formula(target)
            if not display:
                return None
            action = "replace"
    paths = {} if action == "formula" else font_paths(display, style, warnings)

    def layout(px):
        if action == "formula":
            mask = formula_mask(target, px, style)
            return (mask, [target]) if mask.width <= width and mask.height <= height else None
        return text_mask(display, width, height, px, paths, align,
                         max(2, px//5) if gap is None else gap)

    low, high, best = minimum, size, None
    while low <= high:
        px = (low+high)//2
        fit = layout(px)
        if fit and fit[0].getbbox():
            best = px, fit
            low = px+1
        else:
            high = px-1
    if not best and pad:
        warn(warnings, "padding_reduced")
        return typeset(canvas, target, action, {**style, "padding": 0}, minimum, warnings)
    if not best:
        warn(warnings, "will not fit", minimum=minimum)
        return None
    px, (mask, lines) = best
    if px < size:
        warn(warnings, "font_shrunk", requested=size, actual=px)
    x = pad + aligned(width - mask.width, align)
    y = pad + (height - mask.height) // 2
    a, t, r, b = mask.getbbox()
    ink = contrast_ink(canvas, style.get("color", "#161616"), warnings)
    if canvas.mode == "RGBA":
        layer = Image.new("RGBA", mask.size, ink)
        layer.putalpha(mask.point(lambda v: round(v * ink[3] / 255)))
        canvas.alpha_composite(layer, (x, y))
    else:
        canvas.paste(ink, (x, y, x+mask.width, y+mask.height), mask)
    return {"font_size": px, "min_font_size": minimum, "lines": lines,
            "fonts": sorted(set(paths.values())), "ink_bbox": [x+a, y+t, x+r, y+b],
            "color": ink, "align": align}


def style_for(styles, warnings):
    style = {}
    minima = []
    for obj in styles:
        if not isinstance(obj, dict):
            warn(warnings, "invalid_style")
            continue
        style.update(obj)
        for aliases in (("font_size", "font_size_px", "size", "font_pt"), ("color", "fg_color")):
            value = first(obj, aliases)
            if value is not None:
                style[aliases[0]] = value
        for key in ("min_font_size", "min_font_size_px", "min_size_px", "min_font_px"):
            if key in obj:
                try:
                    minima.append(max(1, min(2048, math.ceil(float(obj[key])))))
                except (TypeError, ValueError, OverflowError):
                    warn(warnings, "invalid_minimum")
    return style, max(minima, default=10)


def prepare_patch(im, rect, record, edit, style, minimum, warnings):
    x, y, r, b = rect
    erase = rect
    if "erase_bbox" in edit:
        try:
            a, t, c, d = box(edit["erase_bbox"], im.size)
            if x <= a and y <= t and r >= c and b >= d:
                erase = (a, t, c, d)
            else:
                warn(warnings, "erase_bbox outside bbox")
        except ValueError:
            warn(warnings, "invalid_erase_bbox")
    record["erase_bbox"] = list(erase)
    source = im.crop(erase)
    if all(lo == hi for lo, hi in source.convert("RGBA").getextrema()) or (
            source.mode == "RGBA" and not source.getchannel("A").getbbox()):
        warn(warnings, "no visible source")
        return None
    canvas = im.crop(rect)
    repaired = restore(im, erase, style, warnings, record)
    canvas.paste(repaired, (erase[0]-x, erase[1]-y))
    if record["action"] != "delete":
        measured = typeset(canvas, record["target"], record["action"], style, minimum, warnings)
        if not measured:
            return None
        record.update(measured)
        if record["action"] == "formula" and measured["lines"] != [record["target"]]:
            record["fallback_glyphs"] = measured["lines"]
            record["lines"] = [record["target"]]
        record["ink_bbox"] = [p+q for p, q in zip(record["ink_bbox"], (x, y, x, y))]
    if canvas.tobytes() == im.crop(rect).tobytes():
        warn(warnings, "no_change")
        return None
    return canvas


def render(im, spec, case, rules, ocr_boxes=None, warnings=None):
    if im.mode not in ("RGB", "RGBA", "L") or "transparency" in im.info:
        raise ValueError(f"Unsupported source mode or color key: {im.mode}")
    result = im.copy()
    records = []
    if warnings is None:
        warnings = []
    edits = spec.get("edits")
    for i, edit in enumerate(edits if isinstance(edits, list) else []):
        notes = []
        try:
            rect, hit = locate(edit, ocr_boxes or [], im.size, notes)
            values = normalize_edit(edit, spec, case, hit, notes)
            if not rect or not values:
                continue
            x, y, r, b = rect
            if any(max(l, x) < min(u, r) and max(t, y) < min(v, b)
                   for l, t, u, v in (prior["bbox"] for prior in records)):
                warn(notes, "Overlapping edit boxes")
                continue
            action, expected, target, lang = values
            record = {"id": edit.get("id", i), "index": i, "action": action, "bbox": list(rect),
                      "expected": expected, "target": target, "language": lang, "lines": [],
                      "ink_bbox": None, "box_id": hit.get("box_id"), "warnings": notes}
            defaults = {"font_size": hit["est_font_px"]} if hit.get("est_font_px") else {}
            if hit.get("fg_rgb"):
                defaults["color"] = hit["fg_rgb"]
            style, minimum = style_for([defaults, rules, spec.get("font_rules", {}),
                                        spec.get("defaults", {}), edit.get("font_rules", {}), edit], notes)
            canvas = prepare_patch(im, rect, record, edit, style, minimum, notes)
            if canvas is None:
                continue
            result.paste(canvas, rect)
            record["patch_sha256"] = hashlib.sha256(canvas.tobytes()).hexdigest()
            records.append(record)
        except (ValueError, KeyError, TypeError, OSError, AttributeError, OverflowError) as exc:
            warn(notes, "invalid_edit", reason=str(exc))
        finally:
            if not records or records[-1]["index"] != i:
                warn(notes, "skipped_edit")
            warnings.extend({"index": i, **note} for note in notes)
    if not records:
        raise ValueError(f"No valid target boxes: {warnings}")
    return result, records


def inputs(input_dir, original, edits):
    base = Path(input_dir)
    case = read_json(base / "case.json")
    spec = read_json(edits)
    if isinstance(spec, list):
        spec = {"edits": spec}
    if spec.get("case_id", case["case_id"]) != case["case_id"]:
        raise ValueError("edits case_id mismatch")
    rules = read_json(base / "font_rules.json") if (base / "font_rules.json").exists() else {}
    return load_png(original or base / "original.png"), case, spec, rules


def load_boxes(path, edits, im, case, warnings):
    source = path if path is not None else Path(edits).with_name("ocr_boxes.json")
    try:
        data = read_json(source) if isinstance(source, (Path, str)) else source
        if isinstance(data, dict):
            if (data.get("case_id", case["case_id"]) != case["case_id"]
                    or tuple(data.get("image_size", im.size)) != im.size):
                warn(warnings, "ocr_input_mismatch")
                return []
            data = data.get("boxes", [])
        return [item for item in data if isinstance(item, dict)]
    except (OSError, ValueError, TypeError) as exc:
        if path is not None:
            warn(warnings, "ocr_input_invalid", reason=type(exc).__name__)
        return []


def output_paths(case):
    """Honor semantic artifact descriptors and conventional filenames."""
    paths = {"figure": "figure.png", "labels_check": "labels_check.json"}
    contract = case.get("output_contract", {})
    if isinstance(contract, list):
        contract = {"required_files": contract}

    def collect(key, item):
        if isinstance(item, dict):
            key = first(item, ("role", "key", "name"), key)
            item = first(item, ("path", "file", "filename", "name"))
        if not isinstance(item, str):
            return
        for role, filename in list(paths.items()):
            if (key in (role, role+"_path") or Path(item).name == Path(filename).name
                    or Path(item).name == role + Path(filename).suffix):
                if item.endswith(Path(filename).suffix):
                    paths[role] = item

    for group in ("required_files", "files", "outputs", "artifacts", "required_outputs",
                  "required_artifacts", "required"):
        items = contract.get(group, [])
        if isinstance(items, dict):
            for key, item in items.items():
                collect(key, item)
        else:
            for item in items if isinstance(items, list) else [items]:
                collect(None, item)
    for key in paths:
        collect(key, contract.get(key, contract.get(key+"_path")))
    return paths


def artifact_path(out, ref):
    base = Path(out)
    relative = ref.removeprefix("/app/output/")
    dest = base / relative
    if (not relative or "\\" in relative or ":" in relative or Path(relative).is_absolute()
            or ".." in Path(relative).parts or not dest.resolve().is_relative_to(base.resolve())
            or dest.resolve() == (base / "result.json").resolve()):
        raise ValueError(f"Unsafe artifact path: {ref}")
    return dest


def build_result(case, spec, records, output_dir):
    changes = [{key: item[key] for key in ("id", "action", "expected", "target", "bbox")}
               for item in records]
    extra = spec.get("result")
    result = dict(extra) if isinstance(extra, dict) else {}
    paths = output_paths(case)
    result.update(case_id=case["case_id"], **paths, changes=changes)
    result.setdefault("summary", f"{len(changes)} label edits")
    contract = case.get("output_contract", {})

    def declares(obj, key):
        if isinstance(obj, dict):
            return key in obj or any(declares(v, key) for v in obj.values())
        if isinstance(obj, list):
            return any(declares(v, key) for v in obj)
        return obj == key

    for key, value in paths.items():
        artifact_path(output_dir, value)
        if declares(contract, key+"_path") or key+"_path" in result:
            result[key+"_path"] = value
    if declares(contract, "change_summary"):
        result.setdefault("change_summary", result["summary"])
    write_json(Path(output_dir) / "result.json", result)
    return result


def patch(input_dir, edits, output_dir, manifest, original=None, ocr_boxes=None):
    im, case, spec, rules = inputs(input_dir, original, edits)
    warnings = []
    boxes = load_boxes(ocr_boxes, edits, im, case, warnings)
    figure, records = render(im, spec, case, rules, boxes, warnings)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    metadata = {k: im.info[k] for k in ("icc_profile", "dpi") if k in im.info}
    paths = output_paths(case)
    dest = artifact_path(out, paths["figure"])
    artifact_path(out, paths["labels_check"])
    dest.parent.mkdir(parents=True, exist_ok=True)
    figure.save(dest, **metadata)
    write_json(manifest, {"case_id": case["case_id"], "edits": records, "warnings": warnings})
    build_result(case, spec, records, out)
    return records


def arguments(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--input-dir", type=Path, default=Path("/input"))
    parser.add_argument("--original", type=Path)
    parser.add_argument("--edits", type=Path, default=Path("/app/work/edits.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("/app/output"))
    parser.add_argument("--manifest", type=Path, default=Path("/app/work/edit_manifest.json"))
    parser.add_argument("--ocr-boxes", type=Path)
    return parser


if __name__ == "__main__":
    parser = arguments(__doc__)
    parser.add_argument("command", nargs="?", choices=("patch", "result"), default="patch")
    args = vars(parser.parse_args())
    try:
        if args.pop("command") == "result":
            case = read_json(args["input_dir"] / "case.json")
            spec = read_json(args["edits"]) if args["edits"].is_file() else {}
            source = args["manifest"]
            if not source.is_file():
                source = artifact_path(args["output_dir"], output_paths(case)["labels_check"])
            data = read_json(source)
            if data.get("case_id") != case["case_id"]:
                raise ValueError("manifest case_id mismatch")
            build_result(case, spec if isinstance(spec, dict) else {}, data["edits"], args["output_dir"])
        else:
            patch(**args)
            data = read_json(args["manifest"])
        print(json.dumps({"case_id": data["case_id"], "count": len(data["edits"]),
                          "warnings": data.get("warnings", [])}, separators=(",", ":")))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]}))
        sys.exit(1)
