"""Audit disk artifacts without invoking the cleaning pipeline or trusting its counts."""
import argparse
import csv
import re
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path, PureWindowsPath

if __package__:
    from . import clean_table as policy
    from . import inspect_inputs as src
else:
    import clean_table as policy
    import inspect_inputs as src

require = policy.require
dump = policy.dump


def equal(actual, expected, where):
    # JSON equality with exact types (True != 1 and 1 != 1.0).
    require(dump(actual) == dump(expected), f"mismatch: {where}")


def artifact(root, name):
    require(isinstance(name, str) and name.strip() and "\x00" not in name, "invalid file reference")
    root = Path(root).resolve()
    normalized = name.replace("\\", "/")
    if normalized.startswith("/app/output/"):
        normalized = normalized[len("/app/output/"):]
    path = Path(normalized)
    require(".." not in path.parts and not (PureWindowsPath(normalized).drive and not path.is_absolute()),
            f"unsafe output path {name}")
    path = root / path
    require(root in path.parents and root in path.resolve().parents and
            not any(p.is_symlink() for p in (path, *path.parents) if p != root and root in p.parents),
            f"outside output or symlink: {name}")
    require(path.is_file() and path.stat().st_size, f"missing or empty artifact {name}")
    return path


def read_output(folder):
    paths = {name: artifact(folder, name) for name in policy.ARTIFACTS}
    with paths["cleaned.csv"].open(encoding="utf-8", newline="") as stream:
        table = list(csv.reader(stream, strict=True))
    with paths["change_ledger.jsonl"].open(encoding="utf-8") as stream:
        entries = [src.loads(line) for line in stream]
    require(table and entries, "empty table or ledger")
    return table, entries, paths


def trace(records, meta, names, rules, entries):
    """Check individual transitions and derive source identities for the output rows."""
    structural = list(policy.structure(records, meta, names, rules))
    equal(entries[:len(structural)], structural, "source/rules fingerprint, encoding, delimiters or header")
    rows = {i: dict(zip(names, record[0])) for i, record in enumerate(records[1:], 1)}
    original = {i: row.copy() for i, row in rows.items()}
    flags, changes = {}, Counter()
    expected = defaultdict(list)
    for i, row in original.items():
        for col in names:
            spec = rules.get("columns", {}).get(col, {})
            for target, new, action, details in policy.plan_cell(row, col, spec):
                expected[i, target].append((col, new, action, details))
    special = []
    for e in entries[len(structural):]:
        i, col, action = e["row_id"], e["col"], e["action"]
        require(type(i) is int and i in rows and e["reversible"] is True, "bad row or irreversible event")
        if action in ("drop", "conflict"):
            special.append(e)
            continue
        key = (i, col)
        require(not special and expected.get(key), f"unauthorized event {key}")
        owner, new, op, extra = expected[key].pop(0)
        old = rows[i][col]
        if action == "convert":
            require(Fraction(old) * Fraction(e["factor"]) == Fraction(e["cleaned_value"]),
                    f"inexact conversion {key}")
        equal(e, dict(row_id=i, col=col, raw_value=old, cleaned_value=new, rule_id=f"columns/{owner}/{op}",
                      action=op, reversible=True, **extra), f"illegal transition {key}")
        if op == "flag":
            require(new == original[i][col] == old, f"mutated flagged cell {key}")
            flags[key] = extra["reason"]
        elif new != old:
            changes[col] += 1
        rows[i][col] = new
    require(not any(expected.values()), "missing flag or cell transition")
    for i, row in original.items():
        for col, value in row.items():
            rule, _ = policy.field_rule(row, rules.get("columns", {}).get(col, {}))
            reason = src.state(value, rule.get("codes"))
            if reason:
                require(flags.get((i, col)) == reason and rows[i][col] == value,
                        f"protected source lost at {(i, col)}")
    drops, conflicts = policy.duplicates(rows, flags, rules.get("dedup"))
    expected_special = []
    for i in sorted(conflicts):
        expected_special.append(dict(row_id=i, col="@row", raw_value=i, cleaned_value=i, action="conflict",
                                     rule_id="dedup", reversible=True, reason="duplicate_key"))
    for i, j in sorted(drops.items()):
        for col in names:
            expected_special.append(dict(row_id=i, col=col, raw_value=rows[i][col], cleaned_value=None,
                                         rule_id="dedup", action="drop", reversible=True, kept_row=j,
                                         basis=rules["dedup"]["basis"]))
    equal(special, expected_special, "deduplication and conflict evidence")
    return {i: row for i, row in rows.items() if i not in drops}, flags, changes


def recount(table, entries, records, rows, flags, changes):
    header = table[0]
    require(len(table)-1 == len(rows), "extra or missing cleaned rows")
    counts = {col: dict(missing=0, anomalies=0, changes=changes[col]) for col in header}
    reasons = Counter()
    for (i, expected), actual in zip(rows.items(), table[1:]):
        require(len(actual) == len(header), f"ragged cleaned row {i}")
        for col, value in zip(header, actual):
            require(value == (expected[col] if expected[col] is not None else ""),
                    f"unlogged edit or imputation at {(i, col)}")
            reason = flags.get((i, col))
            if reason:
                reasons[reason] += 1
                counts[col]["missing" if reason in policy.MISSING else "anomalies"] += 1
            if src.state(value):
                require(reason, f"missing QC flag {(i, col)}")
    missing = sum(reasons[k] for k in ("missing", "not_detected", "below_limit"))
    return dict(rows=len(table)-1, columns=len(header), source_rows=len(records)-1,
                dropped_rows=len(records)-len(table), duplicate_conflict_rows=sum(
                    e["action"] == "conflict" for e in entries), ledger_entries=len(entries),
                rule_hits=dict(Counter(e["rule_id"] for e in entries)), flags=dict(reasons),
                by_column=counts, missing=missing, anomalies=sum(reasons.values())-missing,
                changes=sum(changes.values()))


def audit_register(folder, records, names, rules, rows, entries):
    with artifact(folder, "quarantine.csv").open(encoding="utf-8", newline="") as stream:
        actual = list(csv.reader(stream, strict=True))
    equal(actual[0], policy.REGISTER, "quarantine header")
    keys = rules.get("dedup", {}).get("keys", [])
    expected, reasons, affected, dropped = Counter(), Counter(), set(), set()
    for event in entries:
        action, i = event["action"], event["row_id"]
        if action not in ("flag", "drop", "conflict"):
            continue
        if action == "drop":
            if i in dropped:
                continue
            dropped.add(i)
        affected.add(i)
        reason = event.get("reason", "duplicate_drop")
        reasons[reason] += 1
        raw = dict(zip(names, records[i][0]))
        key = {k: raw[k] for k in keys} if keys else {"row_id": i}
        col = event["col"] if action == "flag" else "@row"
        value = raw[col] if action == "flag" else raw
        expected[str(i), str(records[i][1]), dump(key), col, dump(value), reason,
                 "kept" if i in rows else "dropped"] += 1
    require(Counter(map(tuple, actual[1:])) == expected, "quarantine evidence mismatch")
    total = len(records)-1
    require(dropped == set(range(1, total+1))-rows.keys(), "unbalanced row identities")
    return dict(raw_rows=total, kept_rows=len(rows), dropped_rows=len(dropped),
                retention_rate=len(rows)/total if total else None,
                quarantined_rows=len(affected), reason_counts=dict(reasons))


def audit(source, rules_path, folder, warnings=None, quarantine=False):
    rules = src.read_json(rules_path)
    policy.validate(rules)
    records, meta = src.read_table(source, rules.get("reader"))
    table, entries, paths = read_output(folder)
    require(all(p.resolve() != Path(source).resolve() for p in paths.values()), "source overlaps output")
    equal(src.read_json(paths["rules.json"]), rules, "rules snapshot")
    report = src.read_json(paths["quality_summary.json"])
    quarantine = (quarantine or rules.get("quarantine") or "quarantine_summary" in report
                  or (Path(folder)/"quarantine.csv").exists()
                  or "quarantine=True" in paths["rerun.py"].read_text(encoding="utf-8"))
    if warnings is not None and rules.get("draft", {}).get("review_required"):
        warnings.append("Review draft suggestions against the work order")
    equal(paths["rerun.py"].read_text(encoding="utf-8"), policy.replay(source, quarantine), "replay script")
    names = policy.schema(records[0][0], rules)
    equal(table[0], names, "columns/order")
    rows, flags, changes = trace(records, meta, names, rules, entries)
    measured = recount(table, entries, records, rows, flags, changes)
    require(measured["rows"] + len({e["row_id"] for e in entries if e["action"] == "drop"})
            == len(records)-1, "row imbalance")
    if quarantine:
        measured["quarantine_summary"] = audit_register(folder, records, names, rules, rows, entries)
    equal(report, measured, "quality_summary.json")
    md = paths["quality_summary.md"].read_text(encoding="utf-8")
    expected = policy.markdown(measured)
    if md != expected:
        require([line.rstrip() for line in md.splitlines() if line.strip()] ==
                [line for line in expected.splitlines() if line], "quality_summary.md mismatch or unsupported claims")
        if warnings is not None:
            warnings.append("Minor Markdown whitespace differences")
    return measured


FILE_KEY = re.compile(r"(?:^|_)(?:paths?|files?|csv|xlsx|jsonl|pdf|script|artifacts?)$", re.I)
FILE_EXT = re.compile(r"\.(?:csv|tsv|jsonl?|xlsx?|db|sqlite3?|md|txt|py|r|sql|pdf|png|svg|zip|ya?ml|html|log)$", re.I)
TYPES = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
         "array": (list,), "object": (dict,), "null": (type(None),), "file": (str,), "path": (str,)}
FIELDS = {"required", "required_fields", "fields", "required_keys", "result_fields"}
FILES = {"required_files", "output_files", "required_artifacts"}
META = {"type", "properties", "description", "title", "$schema", "additionalProperties", "items",
        "format", "enum", "const", "minItems", "minLength"}


def references(value, root, inputs, key="", source=False):
    source = source or key in ("source", "sources", "input", "inputs", "source_files", "source_path")
    if isinstance(value, dict):
        for k, item in value.items():
            if k != "case_id":
                references(item, root, inputs, k, source)
    elif isinstance(value, list):
        for item in value:
            references(item, root, inputs, key, source)
    elif isinstance(value, str) and (FILE_KEY.search(key) or value.startswith("/app/output/") or
                                     (FILE_EXT.search(value) and "://" not in value and "\n" not in value)):
        if source and not value.startswith("/app/output/"):
            artifact(inputs, value[len("/input/"):] if value.startswith("/input/") else value)
        else:
            artifact(root, value)
    elif FILE_KEY.search(key):
        raise ValueError(f"file path needed for {key}")


def check_files(files, root):
    if isinstance(files, dict):
        files = list(files.values())
    if isinstance(files, str):
        files = [files]
    require(isinstance(files, list), "expected required_files list")
    for item in files:
        if isinstance(item, dict):
            item = item.get("path", item.get("filename", item.get("name")))
        artifact(root, item)


def field_specs(fields):
    if isinstance(fields, dict):
        return fields
    require(isinstance(fields, list), "expected field list or object")
    specs = {}
    for item in fields:
        if isinstance(item, str):
            specs[item] = None
        else:
            name = item.get("name", item.get("field", item.get("key")))
            require(isinstance(name, str) and name, "missing field name")
            specs[name] = {k: v for k, v in item.items() if k not in ("name", "field", "key", "required")}
    return specs


def validate_value(value, spec, root, where):
    if isinstance(spec, str):
        if spec in TYPES:
            spec = {"type": spec}
        elif FILE_EXT.search(spec) and " " not in spec:
            require(artifact(root, spec).resolve() == artifact(root, value).resolve(), f"wrong file: {where}")
            return
        else:
            return  # natural-language descriptor
    if isinstance(spec, list):
        require(isinstance(value, list), f"expected array {where}")
        if len(spec) == 1:
            for v in value:
                validate_value(v, spec[0], root, where+"[]")
        return
    if not isinstance(spec, dict):
        return
    if "type" in spec and isinstance(spec["type"], str) and spec["type"] in TYPES:
        kind = spec["type"]
        require(type(value) in TYPES[kind], f"type mismatch: {where}")
        if kind in ("file", "path"):
            artifact(root, value)
    if spec.get("format") in ("path", "file", "file-path"):
        artifact(root, value)
    if "enum" in spec:
        require(dump(value) in [dump(v) for v in spec["enum"]], f"outside enum {where}")
    if "const" in spec:
        equal(value, spec["const"], where)
    if "items" in spec:
        require(isinstance(value, list), f"expected array {where}")
        for item in value:
            validate_value(item, spec["items"], root, where+"[]")
    for limit in ("minItems", "minLength"):
        if limit in spec:
            require(len(value) >= spec[limit], f"too short {where}")
    fields = {}
    for k, v in spec.items():
        if k in FIELDS and not isinstance(v, bool):
            for name, child in field_specs(v).items():
                if child is not None or name not in fields:
                    fields[name] = child
        elif k in FILES:
            check_files(v, root)
        elif k == "files" and isinstance(v, list) and all(isinstance(x, str) and FILE_EXT.search(x) for x in v):
            check_files(v, root)
        elif k not in META or (where == "result" and not spec.keys() & (FIELDS | FILES | {"properties", "$schema"})
                               and spec.get("type") != "object"):
            fields[k] = v
    fields.update(spec.get("properties", {}))
    if fields or "properties" in spec:
        require(isinstance(value, dict), f"object required {where}")
        if spec.get("additionalProperties") is False:
            require(value.keys() <= fields.keys(), f"unexpected fields {where}")
        for key, child in fields.items():
            require(key in value, f"missing result field {where}.{key}")
            validate_value(value[key], child, root, where+"."+key)


def contract(case, out):
    original = src.read_json(case)
    result = src.read_json(artifact(out, "result.json"))
    require(isinstance(result, dict) and "case_id" in result and original["case_id"] is not None, "case_id required")
    equal(result["case_id"], original["case_id"], "case_id")
    spec = original["output_contract"]
    if isinstance(spec, list):
        spec = {"fields": spec}
    require(isinstance(spec, dict), "unsupported output_contract")
    validate_value(result, spec, out, "result")
    references(result, out, Path(case).resolve().parent)
    policy.no_population_claims(result)
    return result


def verify(source, rules_path, out, case, table_dir=".", warnings=None, quarantine=False):
    out = Path(out).resolve()
    folder = (out / table_dir).resolve()
    require(folder == out or out in folder.parents, "table_dir outside output")
    counts = audit(source, rules_path, folder, warnings, quarantine)
    result = contract(case, out)
    if folder != out:
        tables = result.get("tables", {})
        result = tables.get(str(table_dir), {}) if isinstance(tables, dict) else {}
    if "quarantine_summary" in counts:
        for key in ("raw_rows", "kept_rows", "retention_rate", "quarantined_rows"):
            if key in result:
                equal(result[key], counts["quarantine_summary"][key], "result."+key)
    bindings = {"quarantine": ["quarantine.csv"], "quarantine_file": ["quarantine.csv"],"quality_summary": ["quality_summary.json", "quality_summary.md"],
                "quality_report": ["quality_summary.json", "quality_summary.md"],
                "cleaned_table": ["cleaned.csv"], "change_ledger": ["change_ledger.jsonl"]}
    for key, value in result.items():
        if key in counts:
            equal(value, counts[key], "result."+key)
        if key in ("quality_summary", "quality_report", "counts") and isinstance(value, dict):
            for k, count in value.items():
                require(k in counts, f"unsupported summary statistic {k}")
                equal(count, counts[k], "result."+key+"."+k)
        elif key in bindings and isinstance(value, str):
            actual = artifact(out, value).read_bytes()
            require(any(actual == (folder / filename).read_bytes() for filename in bindings[key]),
                    f"result points at unaudited {key}")
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="cmd", required=True)
    full = cmd.add_parser("check", help="audit table and case contract")
    full.add_argument("--source", required=True)
    full.add_argument("--rules", required=True, help="trusted external rules JSON")
    full.add_argument("--table-dir", default=".")
    full.add_argument("--quarantine", action="store_true")
    only = cmd.add_parser("contract", help="check only case fields and file references")
    for p in (full, only):
        p.add_argument("--out", default="/app/output")
        p.add_argument("--case", default="/input/case.json")
    args = parser.parse_args()
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    response = {"status": "PASS", "errors": [], "warnings": []}
    try:
        if args.cmd == "check":
            response["measured"] = verify(args.source, args.rules, args.out, args.case, args.table_dir,
                                          response["warnings"], args.quarantine)
        else:
            contract(args.case, args.out)
            response["warnings"].append("Contract only, table not audited")
    except Exception as exc:
        response["status"] = "ERROR"
        response["errors"].append(str(exc) or type(exc).__name__)
        print(dump(response))
        parser.exit(1, "FAIL: verification error\\n")
    print(dump(response))
