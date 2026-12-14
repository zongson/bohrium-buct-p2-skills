"""Rule-driven, lossless cleaning of published aggregate transcriptions."""
import argparse
import csv
import io
import json
import os
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, localcontext
from pathlib import Path

if __package__:
    from . import inspect_inputs as src
else:
    import inspect_inputs as src

MISSING = {"missing", "not_detected", "below_limit"}
ARTIFACTS = ("cleaned.csv", "change_ledger.jsonl", "quality_summary.json",
             "quality_summary.md", "rules.json", "rerun.py")


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def options(obj, allowed):
    require(isinstance(obj, dict), "expected object")
    extra = obj.keys() - set(allowed.split())
    require(not extra, f"unknown rule options {sorted(extra)}")


def no_population_claims(obj):
    """Block inferred statistic fields in result payloads. Raw labels live in the table."""
    forbidden = {"mean", "median", "mode", "variance", "std", "stddev", "standard_deviation",
                 "population_mean", "population_variance", "population_statistics", "confidence_interval",
                 "总体均值", "总体方差", "置信区间"}
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("by_column", "rule_hits"):
                continue  # dictionary headers can themselves be statistic names
            require(key.casefold() not in forbidden or value is None,
                    f"inferred statistics forbidden in result: {key}")
            no_population_claims(value)
    elif isinstance(obj, list):
        for value in obj:
            no_population_claims(value)


def number(value):
    require(type(value) in (str, int) and src.NUM.fullmatch(str(value)),
            "use an integer or quoted decimal, never a float")
    x = Decimal(value)
    require(abs(x.adjusted()) <= 10000 and abs(x.as_tuple().exponent) <= 10000, "unsafe exponent")
    return x


def validate_field(rule, nested=False):
    options(rule, "type min max codes unit strip hidden mojibake map format " +
            ("" if nested else "metric_by metrics"))
    kind = rule.get("type", "text")
    require(kind in ("decimal", "integer", "date", "text"), "unknown type")
    for option in ("strip", "hidden"):
        require(type(rule.get(option, False)) is bool, option)
    if "mojibake" in rule:
        require(rule["mojibake"] in ("latin1", "cp1252", "gb18030"), "wrong back-codec")
    if "format" in rule:
        require(kind == "date", "format requires date")
    if kind == "date":
        fmt = rule["format"]
        require(all(fmt.count(t) == 1 for t in ("%Y", "%m", "%d")) and fmt.count("%") == 3,
                "date requires year, month and day only")
    codes = rule.get("codes", {})
    options(codes, "missing not_detected below_limit invalid")
    for markers in codes.values():
        require(isinstance(markers, list) and all(isinstance(x, str) for x in markers), "bad codes")
    if "map" in rule:
        require(kind == "text" and isinstance(rule["map"], dict), "map only text labels")
        for a, b in rule["map"].items():
            for value in (a, b):
                require(isinstance(value, str) and not src.state(value, codes) and
                        not src.NUM.fullmatch(src.visible(value).strip()), "unsafe label mapping")
    if "min" in rule or "max" in rule or "unit" in rule:
        require(kind in ("decimal", "integer"), "numeric rules need numeric type")
        if "min" in rule:
            number(rule["min"])
        if "max" in rule:
            number(rule["max"])
        if "min" in rule and "max" in rule:
            require(number(rule["min"]) <= number(rule["max"]), "inverted range")
    if "unit" in rule:
        u = rule["unit"]
        options(u, "column from to factors")
        require(("column" in u) != ("from" in u), "choose column or fixed from")
        if "from" in u:
            require(isinstance(u["from"], str) and not src.state(u["from"]), "invalid source unit")
        require(isinstance(u["to"], str) and not src.state(u["to"]), "invalid target")
        for k, v in u["factors"].items():
            require(not src.state(k) and number(v) > 0 and (k != u["to"] or number(v) == 1),
                    "invalid conversion")
    if "metrics" in rule or "metric_by" in rule:
        require(rule["metrics"] and rule["metric_by"] and not rule.keys() & {"map", "unit"},
                "put unit/map under each metric")
        for item in rule["metrics"].values():
            validate_field(with_metric(rule, item), True)


def with_metric(spec, local):
    combined = {k: v for k, v in spec.items() if k not in ("metrics", "metric_by")}
    combined.update(local)
    codes = {k: list(v) for k, v in spec.get("codes", {}).items()}
    for k, values in local.get("codes", {}).items():
        require(isinstance(values, list), "bad metric codes")
        codes.setdefault(k, []).extend(values)
    combined["codes"] = codes
    return combined


def validate(rules):
    options(rules, "basis reader rename columns dedup draft quarantine")
    require(isinstance(rules.get("basis"), str) and rules["basis"].strip(), "dictionary/workorder basis required")
    if "draft" in rules:
        draft = rules["draft"]
        options(draft, "source_hint confidence review_required suggestions")
        require(isinstance(draft.get("suggestions"), list), "draft suggestions required")
        for item in [draft, *draft["suggestions"]]:
            require(item.get("confidence") in ("low", "medium", "high") and item.get("source_hint")
                    and type(item.get("review_required")) is bool, "invalid draft evidence")
    reader = rules.get("reader", {})
    options(reader, "encoding line_encodings delimiter line_delimiters mixed allow_repeated_header preserve_blank sheet table")
    require(type(rules.get("quarantine", False)) is bool, "quarantine")
    for key in ("preserve_blank", "mixed", "allow_repeated_header"):
        require(type(reader.get(key, False)) is bool, key)
    for rule in rules.get("columns", {}).values():
        validate_field(rule)
    if "dedup" in rules:
        d = rules["dedup"]
        options(d, "keys keep basis pairs")
        require(isinstance(d["keys"], list) and d["keys"] and len(set(d["keys"])) == len(d["keys"])
                and isinstance(d["basis"], str) and d["basis"].strip(), "explicit duplicate keys and basis required")
        require(d.get("keep", "first") in ("first", "last"), "invalid survivor policy")


def schema(header, rules):
    renamed = rules.get("rename", {})
    require(renamed.keys() <= set(header), "unknown rename source")
    names = [renamed.get(k, k) for k in header]
    require(len(set(names)) == len(names) and all(isinstance(n, str) and n.strip() for n in names),
            "empty or duplicate target column")
    specs = rules.get("columns", {})
    require(specs.keys() <= set(names), "unknown column")
    require(set(rules.get("dedup", {}).get("keys", [])) <= set(names), "unknown key")
    owners = {}
    for name, spec in specs.items():
        if "metric_by" in spec:
            require(spec["metric_by"] in names and spec["metric_by"] != name, "unknown metric key")
        for rule in [spec, *spec.get("metrics", {}).values()]:
            ucol = rule.get("unit", {}).get("column")
            if ucol is not None:
                require(ucol in names and not specs.get(ucol) and ucol != name and
                        owners.setdefault(ucol, name) == name, "unit column must have one owner and no separate edits")
    return names


def field_rule(row, spec):
    if "metrics" not in spec:
        return spec, None
    metric = row[spec["metric_by"]]
    local = spec["metrics"].get(metric)
    base = {k: v for k, v in spec.items() if k not in ("metrics", "metric_by")}
    if local is None or src.state(metric):
        return base, "unknown_metric"
    return with_metric(spec, local), None


def plan_cell(row, col, spec):
    """Pure local policy. Changes are staged until the entire measurement passes."""
    rule, unknown = field_rule(row, spec)
    raw = row[col]
    codes = rule.get("codes")
    def flag(reason):
        return [(col, raw, "flag", {"reason": reason})]

    reason = src.state(raw, codes)
    if reason or unknown:
        return flag(reason or unknown)
    value = raw
    steps = []

    def step(new, action, detail=None):
        nonlocal value
        if new != value:
            steps.append((col, new, action, detail or {}))
            value = new

    if rule.get("mojibake") and not value.isascii():
        try:
            fixed = value.encode(rule["mojibake"]).decode("utf-8")
            if fixed.encode("utf-8").decode(rule["mojibake"]) == value:
                step(fixed, "mojibake", {"codec": rule["mojibake"]})
        except UnicodeError:
            if src.SUSPECT.search(value):
                return flag("unresolved_encoding")
    if rule.get("strip"):
        step(value.strip(), "strip")
    if rule.get("hidden"):
        if any(c in value.strip() for c in "\r\n\t") and rule.get("type") in ("integer", "decimal"):
            return flag("invalid")
        step(src.visible(value), "hidden")
    if rule.get("strip"):
        step(value.strip(), "strip")
    if src.state(value, codes):
        return flag(src.state(value, codes))
    kind = rule.get("type", "text")
    if kind == "text":
        if value in rule.get("map", {}):
            step(rule["map"][value], "map")
        if src.SUSPECT.search(value):
            return flag("unresolved_encoding")
        return steps
    if kind == "date":
        try:
            step(datetime.strptime(value, rule["format"]).date().isoformat(), "date")
        except ValueError:
            return flag("invalid")
        return steps
    try:
        x = number(value)
    except (ValueError, ArithmeticError):
        return flag("invalid")
    if kind == "integer" and x != x.to_integral_value():
        return flag("invalid")
    step(format(x.to_integral_value() if kind == "integer" else x, "f"), kind)
    if "unit" in rule:
        unit = rule["unit"]
        label = row[unit["column"]] if "column" in unit else unit["from"]
        if src.state(label):
            return flag("unknown_unit")
        if label != unit["to"]:
            if label not in unit["factors"]:
                return flag("unknown_unit")
            factor = number(unit["factors"][label])
            with localcontext() as ctx:
                ctx.prec = len(x.as_tuple().digits) + len(factor.as_tuple().digits) + 2
                x *= factor
            detail = {"from": label, "to": unit["to"], "factor": str(factor), "metric_col": col}
            steps.append((col, format(x, "f"), "convert", detail))
            if "column" in unit:
                steps.append((unit["column"], unit["to"], "unit_label", detail))
    if ("min" in rule and x < number(rule["min"])) or ("max" in rule and x > number(rule["max"])):
        return flag("out_of_range")
    return steps


def event(rid, col, old, new, rule, action, **details):
    return dict(row_id=rid, col=col, raw_value=old, cleaned_value=new, rule_id=rule,
                action=action, reversible=True, **details)


def structure(records, meta, names, rules):
    yield event(0, "@source", meta["sha256"], src.digest(dump(rules).encode()),
                "reader", "snapshot", basis=rules["basis"], reader=meta)
    if meta.get("bom"):
        yield event(0, "@bom", meta["bom"], "", "reader", "bom")
    for line, codec in meta.get("line_encodings", {}).items():
        yield event(0, "@line:"+line, codec, "utf-8", "reader", "decode_line")
    if meta.get("codec", "utf-8") != "utf-8":
        yield event(0, "@codec", meta["codec"], "utf-8", "reader", "decode")
    for i, (row, line, separators) in enumerate(records):
        if separators and set(separators) != {","}:
            yield event(i, "@separators", separators, "," * len(separators), "reader", "delimiter", line=line)
    for old, new in zip(records[0][0], names):
        if old != new:
            yield event(0, old, old, new, "rename", "rename")


def duplicates(rows, flagged, policy):
    """Only explicit work orders can remove a record. Conflicts default to retention."""
    if not policy:
        return {}, set()
    groups = defaultdict(list)
    for i, row in rows.items():
        if not any((i, k) in flagged for k in policy["keys"]):
            groups[tuple(row[k] for k in policy["keys"])].append(i)
    drops, conflicts = {}, set()
    for ids in groups.values():
        if len(ids) < 2:
            continue
        if "pairs" in policy or any(rows[i] != rows[ids[0]] for i in ids):
            conflicts.update(ids)
            continue
        survivor = ids[0 if policy.get("keep", "first") == "first" else -1]
        drops.update({i: survivor for i in ids if i != survivor})
    for i, j in policy.get("pairs", []):
        require(type(i) is int and type(j) is int and i != j and i in conflicts and j in conflicts
                and i not in drops and all(rows[i][k] == rows[j][k] for k in policy["keys"]),
                "invalid workorder duplicate pair")
        require(all(rows[i][k] == rows[j][k] for k in rows[i] if (i, k) in flagged or (j, k) in flagged),
                "cannot merge conflicting QC states")
        drops[i] = j
    require(not drops.keys() & set(drops.values()), "survivor cannot be dropped")
    remaining = set()
    for ids in groups.values():
        kept = set(ids) - drops.keys()
        if len(kept) > 1:
            remaining.update(kept)
    return drops, remaining


def clean(records, meta, rules):
    validate(rules)
    names = schema(records[0][0], rules)
    log = list(structure(records, meta, names, rules))
    rows, flags = {}, set()
    for i, (values, _, _) in enumerate(records[1:], 1):
        original = dict(zip(names, values))
        row = rows[i] = original.copy()
        for col in names:
            for target, new, action, detail in plan_cell(original, col, rules.get("columns", {}).get(col, {})):
                log.append(event(i, target, row[target], new, f"columns/{col}/{action}", action, **detail))
                row[target] = new
                if action == "flag":
                    flags.add((i, target))
    policy = rules.get("dedup")
    drops, conflicts = duplicates(rows, flags, policy)
    for i in sorted(conflicts):
        log.append(event(i, "@row", i, i, "dedup", "conflict", reason="duplicate_key"))
    for i, survivor in sorted(drops.items()):
        for col, value in rows.pop(i).items():
            log.append(event(i, col, value, None, "dedup", "drop", kept_row=survivor, basis=policy["basis"]))
    return names, rows, log


def summary(names, rows, log):
    by_column = {n: {"missing": 0, "anomalies": 0, "changes": 0} for n in names}
    dropped, conflicts = set(), 0
    hits, reasons = Counter(), Counter()
    for entry in log:
        a, i, col = entry["action"], entry["row_id"], entry["col"]
        hits[entry["rule_id"]] += 1
        if a == "drop":
            dropped.add(i)
        elif a == "conflict":
            conflicts += 1
        elif a == "flag" and i in rows:
            reason = entry["reason"]
            reasons[reason] += 1
            by_column[col]["missing" if reason in MISSING else "anomalies"] += 1
        elif i and a not in ("flag", "delimiter") and entry["raw_value"] != entry["cleaned_value"]:
            by_column[col]["changes"] += 1
    return dict(rows=len(rows), columns=len(names), source_rows=len(rows)+len(dropped),
                dropped_rows=len(dropped), duplicate_conflict_rows=conflicts, ledger_entries=len(log),
                rule_hits=dict(hits), flags=dict(reasons), by_column=by_column,
                **{k: sum(c[k] for c in by_column.values()) for k in ("missing", "anomalies", "changes")})


def markdown(report):
    return "# Published table QC / 汇总表质检\n\n" + "\n".join(
        "- " + k + " = " + dump(v) for k, v in sorted(report.items())) + "\n"


def write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    require(not path.is_symlink(), "symlink artifact")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8",
                                         delete=False, newline="") as stream:
            tmp = Path(stream.name)
            stream.write(text)
        os.replace(tmp, path)
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink()


REGISTER = ["row_id", "source_line", "primary_key", "col", "raw_value", "reason_code", "disposition"]


def register(records, names, rules, rows, log):
    keys = rules.get("dedup", {}).get("keys", [])
    data = io.StringIO(newline="")
    writer = csv.writer(data)
    writer.writerow(REGISTER)
    seen, dropped = set(), set()
    counts = Counter()
    for e in log:
        i, action = e["row_id"], e["action"]
        if action not in ("flag", "conflict", "drop") or action == "drop" and i in dropped:
            continue
        values, line, _ = records[i]
        raw = dict(zip(names, values))
        key = {k: raw[k] for k in keys} if keys else {"row_id": i}
        col = e["col"] if action == "flag" else "@row"
        reason = "duplicate_drop" if action == "drop" else e["reason"]
        if action == "drop":
            dropped.add(i)
        seen.add(i)
        counts[reason] += 1
        writer.writerow([i, line, dump(key), col, dump(raw[col] if action == "flag" else raw),
                         reason, "kept" if i in rows else "dropped"])
    total = len(records)-1
    require(len(rows)+len(dropped) == total, "row balance")
    return data.getvalue(), dict(raw_rows=total, kept_rows=len(rows), dropped_rows=len(dropped),
                                 retention_rate=len(rows)/total if total else None,
                                 quarantined_rows=len(seen), reason_counts=dict(counts))


def replay(source, quarantine=False):
    option = ", quarantine=True" if quarantine else ""
    return ("from pathlib import Path\nimport sys\n"
            "sys.path.insert(0, str(Path(sys.argv[1]) if len(sys.argv)>1 else "
            "Path('/skills/weekly-skill/scripts')))\nimport clean_table\n"
            "out = Path(__file__).resolve().parent\n"
            f"clean_table.run(Path({str(Path(source).resolve())!r}), out/'rules.json', out{option})\n")


def run(source, rules_path, out, quarantine=False):
    out = Path(out)
    rules = src.read_json(rules_path)
    validate(rules)
    quarantine = quarantine or rules.get("quarantine", False)
    require(quarantine or not (out/"quarantine.csv").exists(),
            "existing register: enable --quarantine or choose a fresh output directory")
    filenames = ARTIFACTS + (("quarantine.csv",) if quarantine else ())
    for filename in filenames + ("result.json",):
        artifact = (out / filename).resolve()
        require(artifact != Path(source).resolve(), "would overwrite source")
        if filename != "rules.json":
            require(artifact != Path(rules_path).resolve(), "would overwrite rules")
    records, meta = src.read_table(source, rules.get("reader"))
    names, rows, log = clean(records, meta, rules)
    report = summary(names, rows, log)
    if quarantine:
        register_csv, report["quarantine_summary"] = register(records, names, rules, rows, log)
    data = io.StringIO(newline="")
    writer = csv.writer(data)
    writer.writerow(names)
    writer.writerows(row.values() for row in rows.values())
    texts = (data.getvalue(), "".join(dump(e)+"\n" for e in log), dump(report)+"\n",
             markdown(report), dump(rules)+"\n", replay(source, quarantine))
    if quarantine:
        texts += (register_csv,)
    for filename, text in zip(filenames, texts):
        if filename != "rules.json" or (out / filename).resolve() != Path(rules_path).resolve():
            write(out / filename, text)
    return report


def result(case, fields, out):
    original = src.read_json(case)
    require(isinstance(fields, dict) and "case_id" not in fields, "case_id comes only from case.json")
    no_population_claims(fields)
    path = Path(out) / "result.json"
    require(path.resolve() != Path(case).resolve(), "would overwrite case")
    write(path, dump(dict(fields, case_id=original["case_id"]))+"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="cmd", required=True)
    run_cmd = cmd.add_parser("run", help="clean one table")
    run_cmd.add_argument("--source", required=True)
    run_cmd.add_argument("--rules", required=True)
    run_cmd.add_argument("--quarantine", action="store_true")
    res_cmd = cmd.add_parser("result", help="merge case_id with agent-authored result fields")
    res_cmd.add_argument("--case", default="/input/case.json")
    res_cmd.add_argument("--fields", required=True, help="path to JSON object without case_id")
    for p in (run_cmd, res_cmd):
        p.add_argument("--out", default="/app/output")
    args = parser.parse_args()
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    if args.cmd == "run":
        print(dump(run(args.source, args.rules, args.out, args.quarantine)))
    else:
        result(args.case, src.read_json(args.fields), args.out)
