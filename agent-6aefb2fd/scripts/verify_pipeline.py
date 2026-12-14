"""Independent on-disk verification. No imports from the runner, toolkit or binder."""
import argparse
import csv
import hashlib
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path



LAYOUT = {
    "ingest": ("ingested.csv", "sources.json"),
    "clean": ("cleaned.csv", "cleaning_log.json"),
    "analyze": ("metrics.json",),
    "visualize": ("figure.png", "figure.svg"),
    "report": ("report_template.txt", "report.md", "number_provenance.json", "result.json"),
}
PRIVATE = {"ingested.csv", "sources.json", "report_template.txt"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False)


def decode(raw):
    def unique(items):
        data = dict(items)
        require(len(data) == len(items), "duplicate JSON key")
        return data

    data = json.loads(raw, object_pairs_hook=unique)
    canonical(data)
    return data


def load(path):
    return decode(Path(path).read_bytes())


def json_argument(text):
    return decode(text) if text.lstrip().startswith("{") else load(text)


def case_settings(case_path, case_id, contract):
    doc = load(case_path) if case_path else {}
    if case_path:
        require("case_id" in doc and "output_contract" in doc, "incomplete case file")
    if contract is not None:
        contract = json_argument(contract)
        require(not doc or canonical(contract) == canonical(doc["output_contract"]),
                "conflicting output_contract")
    else:
        contract = doc.get("output_contract", {})
    if case_id is not None:
        require(not doc or case_id == doc["case_id"], "conflicting case_id")
    else:
        case_id = doc.get("case_id")
    require(isinstance(case_id, str) and case_id.strip(), "provide --case or --case-id")
    require(isinstance(contract, dict), "invalid output_contract")
    return case_id, contract


def hash_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_table(path):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = next(reader)
        require(header and all(header) and len(set(header)) == len(header), "invalid header")
        rows = [dict(zip(header, row, strict=True)) for row in reader]
    return header, rows


def verify_counts(work, output, manifest, metrics):
    header, original = read_table(work / "ingested.csv")
    cleaned_header, rows = read_table(output / "cleaned.csv")
    sources = load(work / "sources.json")
    require([s["path"] for s in sources] == manifest["input_order"], "wrong source order")
    offset = 0
    fields = []
    for source in sources:
        require(source["offset"] == offset and source["count"] >= 0, "source offsets")
        offset += source["count"]
        fields.extend(k for k in source["fields"] if k not in fields)
    require(fields == header == cleaned_header and len(original) == len(rows) == offset,
            "fields or rows lost")
    audit = load(output / "cleaning_log.json")
    value, group = audit["value"], audit["group"]
    settings = manifest["stages"]["clean"]["settings"]["params"]
    require(value in header and value == settings.get("value", value) and
            group == settings.get("group", group) and (not group or group in header),
            "analysis fields disagree")
    require(audit["imputed"] == 0 and audit["rows"] == len(rows), "unexpected imputation")
    restored = [r.copy() for r in rows]
    for change in reversed(audit["changes"]):
        i, k = change["row"], change["field"]
        require(0 <= i < len(rows) and restored[i][k] == change["after"], "bad cleaning log")
        restored[i][k] = change["before"]
    require(restored == original, "unlogged change")
    excluded, values, counts = [], [], {}
    for i, row in enumerate(rows):
        try:
            number = float(row[value])
        except ValueError:
            number = math.nan
        reasons = []
        if not math.isfinite(number):
            reasons.append("invalid_number" if row[value] else "missing_value")
        if group and not row[group]:
            reasons.append("missing_group")
        if reasons:
            excluded.append(dict(row=i, reasons=reasons))
        else:
            values.append(number)
            key = row[group] if group else "All"
            counts[key] = counts.get(key, 0) + 1
    require(excluded == audit["excluded"], "exclusion mismatch")
    if "quarantine_summary" in audit:
        reasons = {}
        for item in excluded:
            for reason in item["reasons"]:
                reasons[reason] = reasons.get(reason, 0) + 1
        require(rows and audit["quarantine_summary"] == dict(
            quarantined_rows=len(excluded), retained_rows=len(values),
            retention_rate=len(values)/len(rows), reasons=reasons), "quarantine mismatch")
    for key, n in {"n": len(values), "n_total": len(rows), "n_excluded": len(excluded)}.items():
        require(type(metrics[key]) is int and metrics[key] == n, f"sample anchor {key}")
    require(values, "no valid observations")
    if "mean" in metrics:
        require(math.isclose(metrics["mean"], math.fsum(values)/len(values),
                             rel_tol=1e-10, abs_tol=1e-12), "mean mismatch")
    if "groups" in metrics:
        require({k: v["n"] for k, v in metrics["groups"].items()} == counts, "group counts")


def check_literals(source, metrics):
    """Check literal numeric claims labeled with a metric name, ignoring placeholders."""
    aliases = {"\u5747\u503c": "mean", "\u6837\u672c\u91cf": "n", "p": "p_value"}
    pattern = (r"(?<![\w.])([\w.-]+)(?:\s*(?:[:=\uff1a]|\bis\b)\s*|\s+)"
               r"([+-]?(?:\d[\d,]*\.?\d*|\.\d+)(?:[eE][+-]?\d+)?%?)")
    for label, number in re.findall(pattern, re.sub(r"{{[^{}]*}}", "#", source)):
        value = metrics
        for part in label.split("."):
            if not isinstance(value, dict):
                break
            key = next((k for k in value if k.casefold() == part.casefold()), aliases.get(part))
            value = value.get(key)
        else:
            if type(value) in (float, int):
                stated = float(number.rstrip("%").replace(",", ""))
                expected = value * (100 if number.endswith("%") and abs(value) <= 1 else 1)
                require(math.isclose(stated, expected, rel_tol=1e-14),
                        f"handwritten number drift for {label}, use a placeholder")


def verify_numbers(work, output, metrics, template_path=None):
    template = work / "report_template.txt"
    report = output / "report.md"
    provenance = load(output / "number_provenance.json")
    if template_path:
        require(template.read_bytes() == Path(template_path).read_bytes(), "changed template")
    for key, path in (("metrics", output / "metrics.json"), ("template", template), ("report", report)):
        require(provenance[key + "_sha256"] == hash_file(path), f"{key} provenance hash")
    source = template.read_bytes().decode("utf-8-sig")
    actual = report.read_bytes().decode("utf-8")
    check_literals(source, metrics)
    entries = provenance["entries"]
    cursor = position = count = 0
    for m in re.finditer(r"{{\s*([\w.-]+)(?::([^{}]*))?\s*}}", source):
        literal = source[cursor:m.start()]
        require("{{" not in literal and "}}" not in literal and actual.startswith(literal, position),
                "template literal changed")
        position += len(literal)
        key, spec = m[1], (m[2] or "").strip()
        require(re.fullmatch(r"[,+ -]?\d{0,3}(?:\.\d{1,2})?[dfegFG%E]?", spec),
                "unsafe format")
        value = metrics
        for part in key.split("."):
            value = value[part]
        require(type(value) in (str, int, float) and not (type(value) is str and spec),
                "invalid placeholder value")
        expected = format(value, spec)
        end = position + len(expected)
        record = dict(key=key, format=spec, value=value, rendered=expected, start=position, end=end)
        require(count < len(entries) and canonical(entries[count]) == canonical(record),
                f"incorrect provenance for {key}")
        require(actual[position:end] == expected, f"incorrect report number for {key}")
        position, cursor, count = end, m.end(), count + 1
    require(len(entries) == count and actual[position:] == source[cursor:] and
            "{{" not in actual and "}}" not in actual, "incomplete binding")
    require(any(type(e["value"]) in (int, float) for e in entries), "no bound numbers")


def verify_figure(output):
    from PIL import Image, ImageChops
    with Image.open(output / "figure.png") as img:
        require(img.format == "PNG" and img.width >= 640 and img.height >= 400, "image too small")
        img.verify()
    with Image.open(output / "figure.png") as img:
        canvas = Image.new("RGBA", img.size, "white")
        canvas.alpha_composite(img.convert("RGBA"))
        gray = canvas.convert("L")
        gray.thumbnail((600, 450))
        hist = gray.histogram()
        n = gray.width * gray.height
        require(sum(hist[:210]) > n * .002 and sum(hist[241:]) > n * .2, "blank or low contrast")
        box = ImageChops.invert(gray).point(lambda x: 255 if x > 45 else 0).getbbox()
        require(box and box[2]-box[0] > gray.width*.5 and box[3]-box[1] > gray.height*.5,
                "insufficient plot area")
    svg = ET.parse(output / "figure.svg").getroot()
    require(svg.tag.endswith("}svg") and len(svg.findall(".//{*}path")) >= 3 and
            any(t.text for t in svg.findall(".//{*}text")), "unreadable SVG")


RESERVED = {"case_id", "output_contract", "status", "metrics", "report", "figure",
            "provenance", "artifacts"}


def required_keys(contract):
    schema = contract.get("result_schema") or contract
    keys = contract.get("required_keys", [])
    required = schema.get("required", []) if isinstance(schema, dict) else []
    require(isinstance(keys, list) and isinstance(required, list), "invalid required keys")
    return set(keys + required)


def build_result(case_id, contract, metrics, existing=None):
    """Fill known artifact paths and metric fields, never invent a required value."""
    require(isinstance(case_id, str) and case_id.strip(), "invalid case_id")
    require(isinstance(metrics, dict) and isinstance(contract, dict), "expected JSON objects")
    canonical([metrics, contract, existing])
    result = dict(existing or {})
    if existing and existing.get("case_id", case_id) != case_id:
        result.clear()
    result.update(case_id=case_id, output_contract=contract, status="completed",
                  metrics="metrics.json", report="report.md", figure="figure.png",
                  provenance="number_provenance.json",
                  artifacts=sorted({f for files in LAYOUT.values() for f in files} - PRIVATE))
    for key in sorted(required_keys(contract)):
        if key not in RESERVED:
            require(key in metrics, f"missing required metric for key {key}")
            result[key] = metrics[key]
    verify_contract(None, result, case_id, contract, metrics)
    return result


def verify_contract(output, result, case_id, contract, metrics, *, pending_manifest=False):
    require(result["case_id"] == case_id and result["status"] == "completed", "result case/status")
    require(canonical(result["output_contract"]) == canonical(contract), "result output_contract")
    public = {file for names in LAYOUT.values() for file in names} - PRIVATE
    require(sorted(result["artifacts"]) == sorted(public), "artifact list")
    for key, file in dict(metrics="metrics.json", report="report.md", figure="figure.png",
                          provenance="number_provenance.json").items():
        require(result[key] == file, f"wrong {key} path")
    for key in ("required_files", "required_metrics", "required_keys"):
        items = contract.get(key, [])
        require(isinstance(items, list) and all(isinstance(k, str) for k in items), f"invalid {key}")
        for item in items:
            if key == "required_files":
                file = item.removeprefix("/app/output/")
                if output is None:
                    continue
                if pending_manifest and file == "pipeline_manifest.json":
                    continue
                require(file in public | {"pipeline_manifest.json"} and
                        (output / file).is_file(), f"required file {item}")
            elif key == "required_metrics":
                require(item in metrics and metrics[item] is not None, f"required metric {item}")
            else:
                require(item in result, f"required key {item}")

    schema = contract.get("result_schema")
    if schema is None and ("properties" in contract or "required" in contract):
        schema = contract
    if schema is not None:
        import jsonschema
        def local_only(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in ("$ref", "$dynamicRef", "$recursiveRef"):
                        require(value.startswith("#"), "external schema reference disabled")
                    local_only(value)
            elif isinstance(node, list):
                for child in node:
                    local_only(child)
        local_only(schema)
        jsonschema.validate(result, schema)
    for key in required_keys(contract):
        if key in metrics and key not in RESERVED:
            require(canonical(result[key]) == canonical(metrics[key]), "result metric mismatch")


def verify_pipeline(work="/app/work", output="/app/output", case_id=None,
                    output_contract=None, inputs=None):
    work, output = Path(work).resolve(), Path(output).resolve()
    first, final = work / "pipeline_manifest.json", output / "pipeline_manifest.json"
    require(not first.is_symlink() and not final.is_symlink() and
            first.read_bytes() == final.read_bytes(), "manifest copies differ")
    manifest = load(first)
    require(manifest["version"] == 1 and manifest["status"] == "completed", "incomplete run")
    require(case_id and case_id == manifest["case_id"], "case_id mismatch")
    contract = {} if output_contract is None else output_contract
    require(canonical(manifest["output_contract"]) == canonical(contract), "output_contract mismatch")
    order = manifest["input_order"]
    require(order and len(order) == len(set(order)) and set(order) == set(manifest["inputs"]),
            "invalid raw inventory")
    if inputs is not None:
        if isinstance(inputs, (str, Path)):
            inputs = [inputs]
        require(order == [str(Path(p).resolve()) for p in inputs], "unexpected input paths")
    hashes = {p: hash_file(p) for p in order}
    require(hashes == manifest["inputs"], "raw input modified")
    require(list(manifest["stages"]) == list(LAYOUT), "incomplete stage chain")
    upstream = hashlib.sha256(canonical(hashes).encode()).hexdigest()
    tiers = {}
    broken = []
    for name, files in LAYOUT.items():
        step = manifest["stages"][name]
        require(step["status"] == "completed" and step["elapsed_s"] >= 0 and
                step["attempt"] >= 1 and type(step["skipped"]) is bool, f"{name} status")
        require(step["inputs"] == hashes, f"{name} lineage")
        settings = step["settings"]
        require(hashlib.sha256(canonical(settings).encode()).hexdigest() == step["params_sha256"],
                f"{name} parameter digest")
        if name == "ingest":
            require(settings["order"] == order, "input order changed")
        if name == "report":
            require(settings["case_id"] == case_id and
                    canonical(settings["output_contract"]) == canonical(contract), "report settings")
            template = manifest["template"]
            require(settings["template_sha256"] == (hash_file(template) if template else None),
                    "template input hash")
        actual = {}
        for file in files:
            path = (work if file in PRIVATE else output) / file
            require(not path.is_symlink() and path.is_file() and path.stat().st_size, f"invalid {file}")
            actual[file] = hash_file(path)
        require(step["outputs"] == actual, f"{name} output hashes")
        if "tier_hashes" in manifest or "tier" in settings:
            tier = "presentation" if name in ("visualize", "report") else "core"
            if settings.get("tier") != tier or settings.get("upstream_sha256") != upstream:
                broken.append(name)
            upstream = hashlib.sha256(canonical([step["params_sha256"], actual]).encode()).hexdigest()
            tiers[tier] = upstream
        hashes.update(actual)
    metrics = load(output / "metrics.json")
    verify_counts(work, output, manifest, metrics)
    verify_numbers(work, output, metrics, manifest["template"])
    verify_figure(output)
    verify_contract(output, load(output / "result.json"), case_id, contract, metrics)
    require(not broken and manifest.get("tier_hashes", {}) == tiers, f"tier lineage {broken}")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path)
    parser.add_argument("--case-id")
    parser.add_argument("--output-contract")
    parser.add_argument("--input", "--inputs", nargs="+", action="extend")
    parser.add_argument("--work", "--work-dir", default="/app/work")
    parser.add_argument("--output", "--output-dir", default="/app/output")
    parser.add_argument("--json", action="store_true", help="JSON even on clean V1 success")
    parser.add_argument("--build-result", action="store_true")
    args = parser.parse_args()
    warnings = []
    try:
        if args.build_result and not args.case:
            args.case = Path("/input/case.json")
        case_id, contract = case_settings(args.case, args.case_id, args.output_contract)
        output = Path(args.output)
        if args.build_result:
            path = output / "result.json"
            protected = [args.case, *(args.input or [])]
            require(not path.is_symlink() and (not path.exists() or path.stat().st_nlink == 1)
                    and all(path.resolve() != Path(p).resolve() for p in protected),
                    "unsafe result destination")
            result = build_result(case_id, contract, load(output / "metrics.json"),
                                  load(path) if path.exists() else None)
            raw = (json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
            if not path.exists() or path.read_bytes() != raw:
                import tempfile
                with tempfile.TemporaryDirectory(dir=output) as tmp:
                    staged = Path(tmp) / path.name
                    staged.write_bytes(raw)
                    staged.replace(path)
        else:
            verify_pipeline(args.work, output, case_id, contract, args.input)
            warnings.extend(load(output / "pipeline_manifest.json").get("warnings", []))
            if not re.search(r"^#\s+", (output / "report.md").read_text(encoding="utf8"), re.M):
                warnings.append("Consider adding a Markdown title.")
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        print(json.dumps(dict(status="ERROR", errors=[str(exc)], warnings=warnings)))
        return 1
    if args.json or warnings or args.build_result:
        print(json.dumps(dict(status="WARNING" if warnings else "PASS", errors=[], warnings=warnings)))
    else:
        print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
