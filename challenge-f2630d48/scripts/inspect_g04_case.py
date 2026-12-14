"""Read G04 inputs. Use --grid and/or --candidates for work-only overlays.
Coordinates are pixel [left, top, right, bottom), with origin at upper left.
"""
import argparse
import csv
import io
import re
from contextlib import redirect_stdout
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter

sys.dont_write_bytecode = True


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
                    + "\n", encoding="utf-8")


def load_png(path):
    with Image.open(path) as im:
        if im.format != "PNG":
            raise ValueError(f"Expected PNG: {path}")
        im.verify()
    with Image.open(path) as im:
        im.load()
        return im.copy()


def command(args):
    try:
        p = subprocess.run(args, capture_output=True, timeout=8, check=True)
        return p.stdout.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


@lru_cache(maxsize=256)
def supports(path, char):
    font = ImageFont.truetype(path, 24)
    def signature(c):
        mask = font.getmask(c)
        return mask.size, bytes(mask)
    return char.isspace() or (signature(char) != signature("\U0010ffff")
                              and font.getmask(char).getbbox() is not None)


@lru_cache(maxsize=1)
def fonts():
    candidates = []
    if os.name == "nt":
        root = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        candidates.extend(str(root / f) for f in
                          ("arial.ttf", "NotoSansCJK-Regular.ttc", "SourceHanSansSC-Regular.otf",
                           "msyh.ttc", "simhei.ttf", "simsun.ttc", "segoeui.ttf"))
    else:
        if shutil.which("fc-match"):
            for name in ("sans:lang=en", "sans:lang=zh-cn", "Noto Sans CJK SC",
                         "Source Han Sans SC", "WenQuanYi Zen Hei", "SimHei",
                         "Microsoft YaHei", "DejaVu Sans", "Liberation Sans", "Arial"):
                candidates.append(command(["fc-match", "-f", "%{file}", name]))
        candidates.extend(("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                           "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                           "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                           "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
                           "/System/Library/Fonts/PingFang.ttc"))
    mpl = importlib.util.find_spec("matplotlib")
    if mpl and mpl.origin:
        candidates.append(str(Path(mpl.origin).parent / "mpl-data/fonts/ttf/DejaVuSans.ttf"))
    result = {"latin": [], "cjk": []}
    for path in dict.fromkeys(candidates):
        if not Path(path).is_file():
            continue
        try:
            for name, char in (("latin", "A"), ("cjk", "中")):
                if supports(path, char):
                    result[name].append(path)
        except OSError:
            continue
    return result


@lru_cache(maxsize=1)
def ocr_backends():
    exe = shutil.which("tesseract")
    langs = command([exe, "--list-langs"]).splitlines()[1:] if exe else []
    modules = [name for name in ("rapidocr_onnxruntime", "easyocr", "pytesseract")
               if importlib.util.find_spec(name)]
    return {"tesseract": exe, "languages": langs, "modules": modules,
            "rapidocr": [m for m in modules if m.startswith("rapidocr")]}


@lru_cache(maxsize=2)
def reader(name):
    if name == "easyocr":
        import easyocr
        return easyocr.Reader(["ch_sim", "en"], gpu=False, download_enabled=False,
                              verbose=False)
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR()


def tsv_lines(tsv):
    """Combine word boxes into lines, retaining the half-open pixel convention."""
    lines = {}
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        word = (row.get("text") or "").strip()
        if not word:
            continue
        key = tuple(row.get(k) for k in ("page_num", "block_num", "par_num", "line_num"))
        x, y, w, h = (int(row[k]) for k in ("left", "top", "width", "height"))
        lines.setdefault(key, []).append((x, y, x+w, y+h, word, float(row["conf"])))
    for words in lines.values():
        x, y, r, b, strings, scores = zip(*words)
        yield {"bbox": [min(x), min(y), max(r), max(b)], "text": " ".join(strings),
               "confidence": sum(scores) / len(scores) / 100}


def visible_rgb(im):
    if im.mode != "RGBA":
        return im.convert("RGB")
    rgb = Image.new("RGB", im.size, "white")
    rgb.paste(im, mask=im.getchannel("A"))
    return rgb


def ocr_rows(im, adapter=None, backends=None, *, crop=False, chinese=False):
    """Adapter: callable(PIL image) -> iterable of text/bbox/confidence dicts
    (or a plain string for crop readback). Never download model weights.
    """
    if adapter is not None:
        data = adapter(im)
        if isinstance(data, dict):
            data = data.get("boxes", [data])
        if isinstance(data, str):
            data = [{"text": data, "bbox": [0, 0, *im.size]}]
        return "adapter", list(data), []
    caps = ocr_backends() if backends is None else backends
    warnings = []
    modules = caps.get("modules", caps.get("rapidocr", []))
    rgb = visible_rgb(im)
    available = caps.get("languages", [])
    psm = "6" if crop else "11"
    for name in ("rapidocr_onnxruntime", "easyocr", "pytesseract", "tesseract"):
        if name != "tesseract" and name not in modules:
            continue
        try:
            with redirect_stdout(sys.stderr):
                if name in ("rapidocr_onnxruntime", "easyocr"):
                    model = reader(name)
                    data = (model.readtext(np.asarray(rgb)) if name == "easyocr"
                            else model(np.asarray(rgb)[:, :, ::-1].copy())[0])
                    rows = []
                    for points, word, score in data or []:
                        xy = np.asarray(points)
                        rows.append({"text": word, "confidence": float(score),
                                     "bbox": [*np.floor(xy.min(0)), *np.ceil(xy.max(0))]})
                else:
                    if name == "pytesseract":
                        import pytesseract
                        available = available or pytesseract.get_languages(config="")
                    elif not caps.get("tesseract"):
                        continue
                    langs = [l for l in ("chi_sim", "eng") if l in available]
                    if crop and ("chi_sim" if chinese else "eng") not in langs:
                        continue
                    if not langs:
                        continue
                    lang = "+".join(langs)
                    if name == "pytesseract":
                        tsv = pytesseract.image_to_data(rgb, lang=lang, config="--psm "+psm,
                                                        timeout=30)
                        rows = list(tsv_lines(tsv))
                    else:
                        stream = io.BytesIO()
                        rgb.save(stream, format="PNG")
                        args = [caps[name], "stdin", "stdout", "-l", lang, "--psm", psm]
                        if not crop:
                            args.append("tsv")
                        data = subprocess.run(args, input=stream.getvalue(), capture_output=True,
                                              timeout=30, check=True).stdout.decode("utf-8")
                        rows = [{"text": data.strip()}] if crop else list(tsv_lines(data))
                if rows or crop:
                    return name, rows, warnings
                warnings.append({"code": "empty_ocr", "engine": name})
        except Exception as exc:  # Optional runtimes may fail on import or lack local weights.
            warnings.append({"code": "ocr_failed", "engine": name, "reason": type(exc).__name__})
    return None, [], warnings


def describe_boxes(im, rows):
    rgb = visible_rgb(im)
    boxes = []
    for row in rows:
        try:
            x, y, r, b = map(round, row["bbox"])
            x, y, r, b = max(0, x), max(0, y), min(im.width, r), min(im.height, b)
            score = float(row.get("confidence", row.get("conf", 0)))
            if x >= r or y >= b or not np.isfinite(score):
                continue
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        pixels = np.asarray(rgb.crop((x, y, r, b))).reshape(-1, 3)
        bg = np.median(pixels, axis=0)
        delta = np.linalg.norm(pixels - bg, axis=1)
        # A padded box may have less than 1% ink. Exclude background ties.
        high = delta[delta > 8]
        fg = np.median(pixels[delta >= np.percentile(high, 75)], axis=0) if high.size else bg
        word = str(row.get("text") or "").strip()
        count = max(1, len(word.splitlines()))
        boxes.append({"box_id": f"B{len(boxes)+1:02d}", "text": word, "bbox": [x, y, r, b],
                      "confidence": max(0., min(1., score/100 if score > 1 else score)),
                      "bg_rgb": bg.round().astype(int).tolist(),
                      "fg_rgb": fg.round().astype(int).tolist(),
                      "est_font_px": max(1, round((b-y)/count)), "line_count": count})
    return boxes


def numbered_overlay(im, boxes):
    overlay = visible_rgb(im)
    draw = ImageDraw.Draw(overlay)
    size = min(28, max(14, im.width//80))
    font = (ImageFont.truetype(fonts()["latin"][0], size) if fonts()["latin"]
            else ImageFont.load_default())
    for item in boxes:
        x, y, r, b = item["bbox"]
        draw.rectangle((x, y, r-1, b-1), outline="#ff0019", width=max(2, size//7))
        label = item["box_id"]
        a, t, c, d = draw.textbbox((0, 0), label, font=font)
        w, h = c-a+8, d-t+6
        left = max(0, min(x, im.width-w))
        top = y-h if y >= h else min(b, max(0, im.height-h))
        draw.rectangle((left, top, left+w, top+h), fill="#cf0016")
        draw.text((left+4-a, top+3-t), label, font=font, fill="white")
    return overlay


def background(im):
    thumb = im.convert("RGBA")
    thumb.thumbnail((512, 512), Image.Resampling.NEAREST)
    return max(thumb.getcolors(512 ** 2))[1]


def candidate_boxes(im):
    """Connect nearby contrast edges horizontally, then union adjacent row runs."""
    scale = max(1, max(im.size) / 2400)
    gray = visible_rgb(im).convert("L").resize(tuple(max(1, round(d / scale)) for d in im.size))
    hi = np.asarray(gray.filter(ImageFilter.MaxFilter(3)))
    lo = np.asarray(gray.filter(ImageFilter.MinFilter(3)))
    binary = Image.fromarray(((hi - lo) > 32).astype("uint8"))
    mask = np.asarray(binary.filter(ImageFilter.MaxFilter(7)))
    parents, boxes = [], []

    def root(k):
        while parents[k] != k:
            parents[k] = parents[parents[k]]
            k = parents[k]
        return k

    previous = []
    for y, row in enumerate(mask):
        current = []
        start = 0
        for left, right in np.flatnonzero(np.diff(row, prepend=0, append=0)).reshape(-1, 2):
            l, r = int(left), int(right)
            while start < len(previous) and previous[start][1] < l:
                start += 1
            i = start
            links = set()
            while i < len(previous) and previous[i][0] <= r:
                links.add(root(previous[i][2]))
                i += 1
            if links:
                k = min(links)
                x0, y0 = l, y
                x1 = r
                for j in links:
                    parents[j] = k
                    a, b, c, _ = boxes[j]
                    x0, y0, x1 = min(a, x0), min(b, y0), max(c, x1)
                boxes[k] = (x0, y0, x1, y + 1)
            else:
                k = len(boxes)
                parents.append(k)
                boxes.append((l, y, r, y + 1))
            current.append((l, r, k))
        previous = current
    return [[max(0, round(a * scale)), max(0, round(b * scale)),
             min(im.width, round(c * scale)), min(im.height, round(d * scale))]
            for i, (a, b, c, d) in enumerate(boxes)
            if parents[i] == i and 9 <= d - b <= 150 and c - a >= 10]


def resource_endpoints(raw):
    """Read common resource maps and lists without evaluating YAML tags or aliases.
    Expose only interface metadata, never headers, query strings or userinfo.
    """
    entries = []
    stack = [(-1, "", {})]
    entries.append(([], stack[0][2]))
    fields = {"name", "id", "model", "type", "kind", "method", "protocol", "description",
              "capabilities", "capability", "endpoint", "base_url", "url", "path", "inputs",
              "outputs", "input_schema", "output_schema", "model_id", "route", "api_url"}
    def expand(line):
        # Normalize simple flow-style maps inside a block list.
        m = re.fullmatch(r"(\s*)(- |[^{}]+:\s*)\{([^{}]*)\}\s*", line)
        if not m:
            yield line
            return
        indent, prefix, body = m.groups()
        parts = re.split(r",\s*(?=[\w-]+\s*:)", body)
        if prefix == "- ":
            yield indent + "- " + parts.pop(0)
        else:
            yield indent + prefix
        for part in parts:
            yield indent + "  " + part.strip()

    for line in (item for row in raw.splitlines() for item in expand(row)):
        stripped = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if stripped.startswith("- "):
            if stack[-1][1] in ("capabilities", "inputs", "outputs") and ":" not in stripped:
                key = stack[-1][1]
                parent = stack[-2][2]
                parent[key] = (parent.get(key, "") + " " + stripped[2:]).strip()[:240]
                continue
            node = {}
            entries.append(([k for _, k, _ in stack], node))
            stack.append((indent, "", node))
            stripped = stripped[2:].strip()
            indent += 2
        key, sep, value = stripped.partition(":")
        if not sep:
            continue
        key = key.strip(" '\"")
        value = value.strip(" '\"")
        if not value:
            if key in ("interface", "api", "endpoint", "request", "http"):
                stack.append((indent, key, stack[-1][2]))
                continue
            node = {}
            entries.append(([k for _, k, _ in stack] + [key], node))
            stack.append((indent, key, node))
        elif key in fields and stack:
            if key in ("url", "endpoint", "base_url", "path", "api_url", "route"):
                value = re.sub(r"(?<=//)[^/]*@", "", re.split(r"[?#]", value)[0])
            stack[-1][2][key] = value[:240]
        elif re.match(r"https?://|/", value) and re.search(r"image|vision|ocr|图像|生图|视觉", key, re.I):
            entries.append(([key], {"url": re.sub(r"(?<=//)[^/]*@", "", re.split(r"[?#]", value)[0])}))
    result = []
    for path, obj in entries:
        if not obj:
            continue
        name = obj.get("name") or obj.get("id") or next((p for p in reversed(path) if p), "")
        hint = " ".join(path + list(obj.values()))
        if re.search(r"image|vision|visual|ocr|grounding|inpaint|图像|生图|图编|视觉|定位", hint, re.I):
            result.append({"name": name, **obj})
    return result


def inspect_case(input_dir, work_dir="/app/work", grid=0, candidates=False, ocr_adapter=None):
    base = Path(input_dir)
    im = load_png(base / "original.png")
    task = base / "task.md"
    report = {"image": {"size": im.size, "mode": im.mode, "dominant_rgba": background(im)},
              "fonts": fonts(), "ocr": ocr_backends(),
              "task": task.read_text(encoding="utf-8-sig") if task.is_file() else ""}
    for name in ("case", "font_rules", "capability_scope", "terms"):
        path = base / (name + ".json")
        if name == "case" or path.is_file():
            report[name] = read_json(path)
    resources = base / "environment/resources.yaml"
    if not resources.is_file():
        resources = base.parent / "environment/resources.yaml"
    if resources.is_file():
        report["resources_yaml"] = resources.read_text(encoding="utf-8-sig")
    work = Path(work_dir)
    if work.resolve().is_relative_to(base.resolve()):
        raise ValueError("Work directory must be outside input")
    work.mkdir(parents=True, exist_ok=True)
    endpoints = resource_endpoints(report.get("resources_yaml", ""))
    write_json(work / "resources.json", {"endpoints": endpoints})
    engine, rows, warnings = ocr_rows(im, ocr_adapter, report["ocr"])
    boxes = describe_boxes(im, rows)
    if not boxes:
        engine = "connected_components_fallback"
        boxes = describe_boxes(im, [{"bbox": rect} for rect in candidate_boxes(im)])
        warnings.append({"code": "ocr_unavailable", "detail": "Candidates only, no recognized text"})
    payload = {"case_id": report["case"].get("case_id"), "image_size": im.size,
               "ocr_engine": engine, "boxes": boxes, "warnings": warnings}
    report.update(payload, endpoints=endpoints)
    write_json(work / "ocr_boxes.json", payload)
    numbered_overlay(im, boxes).save(work / "ocr_overlay.png")
    if grid or candidates:
        overlay = visible_rgb(im)
        draw = ImageDraw.Draw(overlay, "RGBA")
        if candidates:
            boxes = report["candidates_xyxy"] = candidate_boxes(im)
            write_json(work / "candidates.json", boxes)
            for i, (a, b, c, d) in enumerate(boxes):
                draw.rectangle((a, b, c - 1, d - 1), outline="#e41454")
                draw.text((a, max(0, b - 12)), str(i), fill="#e41454")
        if grid:
            if grid < 10:
                raise ValueError("Grid spacing must be >=10 px")
            for x in range(0, im.width, grid):
                draw.line((x, 0, x, im.height), fill=(0, 100, 220, 100))
                draw.text((x + 1, 1), str(x), fill="#0065cc", stroke_width=1, stroke_fill="white")
            for y in range(grid, im.height, grid):
                draw.line((0, y, im.width, y), fill=(0, 100, 220, 100))
                draw.text((1, y), str(y), fill="#0065cc", stroke_width=1, stroke_fill="white")
        overlay.save(work / "reference.png")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", type=Path, default=Path("/input"))
    parser.add_argument("--work-dir", type=Path, default=Path("/app/work"))
    parser.add_argument("--grid", nargs="?", const=50, default=0, type=int)
    parser.add_argument("--candidates", action="store_true")
    args = parser.parse_args()
    info = inspect_case(**vars(args))
    print(json.dumps({"case_id": info["case_id"], "image": info["image"],
                      "ocr_engine": info["ocr_engine"], "box_count": len(info["boxes"]),
                      "work_dir": str(args.work_dir), "endpoints": info["endpoints"],
                      "fonts": {k: paths[:1] for k, paths in info["fonts"].items()},
                      "warnings": info["warnings"]}, separators=(",", ":")))
