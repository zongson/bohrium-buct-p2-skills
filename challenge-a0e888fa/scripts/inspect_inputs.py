"""Read-only inventory and strict table readers for published transcriptions."""
import argparse
import codecs
import csv
import hashlib
import io
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from decimal import Decimal
from pathlib import Path

DELIMS = ",\t;|"
BOMS = [(codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be"),
        (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be")]
SUSPECT = re.compile(r"Ã.|Â.|â€|ï»¿|Î[¼±²]|锟斤拷|\ufffd")
NUM = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
TOKENS = {
    "missing": {"", "na", "n/a", "n.a.", "null", "none", "nan", "-", "--", "—", "–",
                ".", "..", "...", "…", "缺失", "无数据", "not available", "not reported", "nr"},
    "not_detected": {"nd", "n.d.", "n.d", "n/d", "未检出", "未检测", "未测", "未测定",
                     "not detected", "non-detect", "nondetect", "not measured"},
    "below_limit": {"blq", "bdl", "bloq", "bql", "低于检出限", "低于检测限", "低于定量限",
                    "below detection limit", "below limit of detection"},
    "invalid": {"invalid", "无效", "error", "#n/a", "#value!", "#div/0!", "inf", "-inf", "+inf"}
}


def unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def reject(value):
    raise ValueError(f"non-finite JSON value {value}")


def loads(text, **kw):
    return json.loads(text, object_pairs_hook=unique, parse_constant=reject, **kw)


def read_json(path):
    return loads(Path(path).read_text(encoding="utf-8-sig"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hidden(c):
    return unicodedata.category(c) in ("Cf", "Cc")


def visible(s):
    return "".join(c for c in s if not hidden(c))


def state(value, extra=None):
    """Classify without changing the source lexeme (also see dictionary codes)."""
    if value is None:
        return "missing"
    token = visible(value).strip().casefold()
    compact = re.sub(r"\s+", "", token)
    for reason, markers in (extra or {}).items():
        if token in {visible(x).strip().casefold() for x in markers}:
            return reason
    for reason, markers in TOKENS.items():
        if token in markers or compact in markers:
            return reason
    if compact.startswith(("<", "≤", "＜", "belowlimit", "belowdetection")):
        return "below_limit"
    if "\ufffd" in value:
        return "invalid"
    return None


def decode(data, spec):
    bom, enc = next(((b, e) for b, e in BOMS if data.startswith(b)), (b"", None))
    selected = codecs.lookup(spec.get("encoding", enc or "utf-8")).name
    if selected == "utf-8-sig":
        selected = "utf-8"
    if enc and selected in ("utf-16", "utf-32") and enc.startswith(selected):
        selected = enc
    if enc and enc != selected:
        raise ValueError("encoding conflicts with BOM")
    payload = data[len(bom):]
    overrides = spec.get("line_encodings", {})
    if overrides:
        if selected not in ("utf-8", "gb18030", "iso8859-1", "cp1252", "gbk"):
            raise ValueError("line overrides require ASCII-compatible encoding")
        lines = re.findall(rb"[^\r\n]*(?:\r\n|\r|\n|$)", payload)[:-1]
        if overrides.keys() - {str(i+1) for i in range(len(lines))}:
            raise ValueError("unknown physical line for encoding")
        text = "".join(line.decode(overrides.get(str(i+1), selected)) for i, line in enumerate(lines))
    else:
        text = payload.decode(selected)
    return text, {"codec": selected, "bom": bom.hex(), "line_encodings": overrides}


def record(lines, start, seps):
    """Parse one RFC-style record. Multiple separators only by explicit line order."""
    if not seps or any(c in '"\r\n' for c in seps):
        raise ValueError("bad delimiter")
    parts, used, field = [], [], []
    quoted = closed = False
    for n in range(start, len(lines)):
        line = lines[n]
        i = 0
        while i < len(line):
            c = line[i]
            i += 1
            if quoted:
                if c != '"':
                    field.append(c)
                elif line[i:i+1] == '"':
                    field.append('"')
                    i += 1
                else:
                    quoted, closed = False, True
            elif c in seps:
                used.append(c)
                parts.append("".join(field))
                field, closed = [], False
            elif c in "\r\n":
                break
            elif c == '"' and not field and not closed:
                quoted = True
            elif closed or c == '"':
                raise ValueError(f"bad quoting at line {n+1}")
            else:
                field.append(c)
        if not quoted:
            return parts + ["".join(field)], n+1, "".join(used)
    raise ValueError(f"unterminated quote at line {start+1}")


def delimited(text, spec, tolerant=False):
    lines = io.StringIO(text, newline="").readlines()
    if not lines:
        raise ValueError("empty source")
    base = spec.get("delimiter")
    if base is None:
        candidates = []
        for sep in DELIMS:
            try:
                if len(record(lines, 0, sep)[0]) > 1:
                    candidates.append(sep)
            except ValueError:
                continue
        if len(candidates) > 1:
            raise ValueError(f"ambiguous header, specify delimiter: {candidates}")
        base = next(iter(candidates), ",")
    if len(base) != 1:
        raise ValueError("delimiter must be one character")
    overrides = dict(spec.get("line_delimiters", {}))
    records = []
    pos = 0
    while pos < len(lines):
        override = overrides.pop(str(pos+1), None)
        choices = [override or base]
        if records and not override and (spec.get("mixed") or tolerant):
            choices += [s for s in DELIMS if s != base]
        valid, parsed = [], []
        for sep in choices:
            try:
                row, end, used = record(lines, pos, sep)
            except ValueError:
                continue
            if records and spec.get("preserve_blank") and not lines[pos].strip():
                row = [row[0]] + [None] * (len(records[0][0])-1)
                valid.append((row, end, used))
                break
            item = (row, end, used)
            parsed.append(item)
            if not records or len(row) == len(records[0][0]):
                valid.append(item)
                if len(row) == 1:
                    break
        if len(valid) != 1 and not (tolerant and parsed):
            raise ValueError(f"line {pos+1}: ambiguous separator, quoting or width; specify line_delimiters")
        row, end, used = (valid or parsed)[0]
        if not tolerant and records and row == records[0][0] and not spec.get("allow_repeated_header"):
            raise ValueError(f"line {pos+1}: repeated header needs review")
        records.append((row, pos+1, used))
        pos = end
    if overrides:
        raise ValueError(f"unused line delimiters: {overrides}")
    return records


def choose(names, name):
    if name is None and len(names) == 1:
        return names[0]
    if name not in names:
        raise ValueError(f"choose table/sheet from {names}")
    return name


def native(path, spec, data):
    """Expose scalar logical cells. Never execute expressions or coerce BLOBs."""
    ext = path.suffix.lower()
    if ext == ".json":
        objects = loads(data.decode("utf-8-sig"), parse_int=str, parse_float=str)
        if "table" in spec:
            objects = objects[spec["table"]]
        if not isinstance(objects, list) or not objects or not isinstance(objects[0], dict):
            raise ValueError("expected nonempty list of records")
        keys = list(objects[0])
        if any(not isinstance(obj, dict) or obj.keys() != objects[0].keys() for obj in objects):
            raise ValueError("heterogeneous JSON records")
        return [keys] + [[obj[k] for k in keys] for obj in objects], []
    if ext == ".xlsx":
        import openpyxl
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False)
        try:
            names = book.sheetnames
            sheet = book[choose(names, spec.get("sheet"))]
            rows = []
            for cells in sheet:
                if any(c.data_type == "f" for c in cells):
                    raise ValueError("formula cells require explicit extraction")
                rows.append([c.value for c in cells])
            return rows, names
        finally:
            book.close()
    if Path(str(path)+"-wal").exists():
        raise ValueError("requires standalone SQLite snapshot")
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)
    try:
        names = [x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        table = choose(names, spec.get("table")).replace('"', '""')
        cur = db.execute(f'SELECT * FROM "{table}"')
        return [[x[0] for x in cur.description]] + list(cur), names
    finally:
        db.close()


def read_table(path, spec=None, tolerant=False):
    path, spec = Path(path), spec or {}
    data = path.read_bytes()
    meta = {"sha256": digest(data), "format": path.suffix.lower()}
    if meta["format"] in (".xlsx", ".json", ".db", ".sqlite", ".sqlite3"):
        rows, meta["tables"] = native(path, spec, data)
        if any(isinstance(v, (bytes, dict, list)) for row in rows for v in row):
            raise ValueError("only scalar cells supported")
        records = [([None if x is None else str(x) for x in row], i+1, "") for i, row in enumerate(rows)]
    else:
        text, codec = decode(data, spec)
        meta.update(codec)
        records = delimited(text, spec, tolerant)
    if not records or not records[0][0] or not all(records[0][0]):
        raise ValueError("missing header")
    if not tolerant and len(set(records[0][0])) != len(records[0][0]):
        raise ValueError("duplicate column names")
    if not tolerant and any(len(r) != len(records[0][0]) for r, _, _ in records):
        raise ValueError("ragged source")
    return records, meta


def probe(path, spec=None):
    path, spec = Path(path), dict(spec or {})
    info = {"path": str(path)}
    try:
        data = path.read_bytes()
        info.update(bytes=len(data), sha256=digest(data))
        ext = path.suffix.lower()
        if ext not in (".xlsx", ".db", ".sqlite", ".sqlite3"):
            info["candidates"] = []
            for name in ("utf-8", "gb18030", "cp1252", "latin1"):
                try:
                    data.decode(name)
                    info["candidates"].append(name)
                except UnicodeError:
                    pass
            if not any(data.startswith(b) for b, _ in BOMS) and not spec.get("line_encodings"):
                spec.setdefault("encoding", info["candidates"][0])
            text, meta = decode(data, spec)
            info.update(meta, mojibake_hits=len(SUSPECT.findall(text)),
                        hidden=dict(Counter(f"U+{ord(c):04X}" for c in text if hidden(c) and c not in "\r\n\t")),
                        newlines=dict(Counter(re.findall(r"\r\n|\r|\n", text))))
            if ext in (".md", ".yaml", ".yml", ".txt"):
                info["preview"] = text[:800]
                if ext != ".txt":
                    return info
            if ext == ".json":
                obj = loads(text)
                if isinstance(obj, dict):
                    info["keys"] = list(obj)
                    if "table" not in spec:
                        return info
        records, meta = read_table(path, spec, True)
        header = records[0][0]
        info.update(meta, header=header, rows=len(records)-1,
                    separators=dict(Counter("".join(used for _, _, used in records))),
                    repeated_headers=[n for r, n, _ in records[1:] if r == header],
                    suspect_lines=[n for r, n, _ in records[1:] if len(r) != len(header)
                                   or re.match(r"^(?:notes?\b|source\b|注[:：]|备注)", r[0] or "", re.I)],
                    columns=[])
        for i, name in enumerate(header):
            values = [r[i] for r, _, _ in records[1:] if len(r) == len(header)]
            types = Counter(state(v) or ("numeric" if NUM.fullmatch(v.strip()) else "text") for v in values)
            info["columns"].append({"name": name, "types": dict(types),
                                    "placeholders": dict(Counter(repr(v) for v in values if state(v)))})
    except Exception as exc:
        info["error"] = str(exc)
    return info


def scan(root):
    root = Path(root)
    if not root.is_dir():
        raise ValueError("input directory required")
    def priority(p):
        return (0 if p.name in ("case.json", "task.md", "resources.yaml") else
                1 if re.search(r"dict|rule|unit|qc|work.?order|字典|规则|工单", p.name, re.I) else 2, str(p))
    return [probe(p) for p in sorted(root.rglob("*"), key=priority) if p.is_file() and not p.is_symlink()]


def guess_reader(data):
    bom, enc = next(((b, e) for b, e in BOMS if data.startswith(b)), (b"", "utf-8"))
    reader = {"encoding": enc}
    if enc == "utf-8":
        overrides = {}
        for n, line in enumerate(re.findall(rb"[^\r\n]*(?:\r\n|\r|\n|$)", data[len(bom):])[:-1], 1):
            for codec in ("utf-8", "gb18030", "cp1252", "latin1"):
                try:
                    line.decode(codec)
                except UnicodeError:
                    continue
                if codec != enc:
                    overrides[str(n)] = codec
                break
        if overrides:
            reader["line_encodings"] = overrides
    return reader


DIRECTIVES = {"missing": r"missing|null|缺失|无效|占位",
              "duplicate_key": r"duplicate|primary.?key|dedup|主键|去重|重复",
              "qc": r"\bqc\b|range|limit|min(?:imum)?\b|max(?:imum)?\b|范围|超限|异常|阈值",
              "unit": r"unit|单位", "date": r"date|日期",
              "strip": r"trim|strip|空白|空格", "hidden": r"zero.width|零宽|不可见"}


def propose(path, reader, documents):
    records, meta = read_table(path, reader)
    header = records[0][0]
    suggestions, columns = [], {}

    def hint(action, confidence="medium", source_hint=None, **details):
        suggestions.append(dict(action=action, confidence=confidence, source_hint=source_hint or path.name,
                                review_required=True, **details))

    limits = []
    for name, lines in documents:
        for n, line in enumerate(lines, 1):
            for action, pattern in DIRECTIVES.items():
                if re.search(pattern, line, re.I):
                    fields = [c for c in header if re.search(r"(?<!\w)"+re.escape(c)+r"(?!\w)", line)]
                    location = f"{name}:{n}"
                    detail = {}
                    if action == "missing":
                        markers = re.findall(r"(?<![\w.-])(?:-\d+|[A-Z][A-Z_./]{1,})(?!\w)", line)
                        detail["candidate_codes"] = sorted(set(markers))
                    if action == "qc":
                        bounds = re.findall(r"(?:min(?:imum)?|max(?:imum)?|下限|上限|[<>]=?)"
                                            r"""["'\s:=]*("""+NUM.pattern+r")", line, re.I)
                        detail["bounds"] = bounds
                        if len(fields) == len(bounds) == 1:
                            if re.search(r"max|上限|<", line, re.I):
                                limits.append((fields[0], "max", bounds[0], location))
                            elif re.search(r"min|下限|>", line, re.I):
                                limits.append((fields[0], "min", bounds[0], location))
                    hint("preserve_missing" if action == "missing" else action, "low",
                         location, columns=fields, **detail)
    if "codec" in meta:
        hint("encoding", "low" if reader.get("line_encodings") else "high",
             codec=meta["codec"], bom=meta["bom"], line_encodings=meta["line_encodings"])
    body = []
    seen = set()
    for row, line, _ in records[1:]:
        if row == header:
            hint("repeated_header", "high", line=line)
        elif not any(visible(x or "").strip() for x in row):
            hint("empty_row", "high", line=line)
        else:
            if tuple(row) in seen:
                hint("duplicate_row", "high", line=line)
            seen.add(tuple(row))
        body.append(row)
    for index, col in enumerate(header):
        values = [row[index] for row in body if row != header]
        texts = {v for v in values if v is not None}
        codes = {}
        for v in sorted(texts):
            reason = state(v) or ("missing" if visible(v).strip() == "-999" else None)
            if reason:
                codes.setdefault(reason, []).append(v)
        if codes or None in values:
            columns[col] = {"codes": codes}
            hint("preserve_missing", "high", column=col, codes=codes, native_null=None in values)
        if any(v != v.strip() for v in texts):
            hint("strip", column=col, proposed={"strip": True})
        if any(visible(v) != v for v in texts):
            hint("hidden", column=col, proposed={"hidden": True})
        if any(SUSPECT.search(v) for v in texts):
            hint("mojibake", "low", column=col)
        clean = [visible(v).strip() for v in values if not state(v, codes)]
        if len(set(clean)) < len(clean) and (index == 0 or re.search(r"id$|key|编号|编码", col, re.I)):
            hint("duplicate_key", column=col)
        dates = {re.sub(r"\d+", lambda m: "Y" if len(m[0]) == 4 else "D", v)
                 for v in clean if re.fullmatch(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}", v)}
        if len(dates) > 1:
            hint("mixed_dates", column=col, patterns=sorted(dates))
        units = {v[m.end():].strip() for v in clean if (m := NUM.match(v))
                 and re.match(r"\s*[a-zA-Zµμ°%℃一-龥]", v[m.end():])}
        if units:
            hint("unit_suffix", column=col, units=sorted(units))
        for field, side, bound, location in limits:
            if field == col:
                for row, line, _ in records[1:]:
                    value = (row[index] or "").strip()
                    if NUM.fullmatch(value) and not state(value, codes):
                        x, limit = Decimal(value), Decimal(bound)
                        if (side == "max" and x > limit) or (side == "min" and x < limit):
                            hint("qc_candidate", "low", location, column=col, line=line, proposed={side: bound})
        if (any(re.search(r"\?|异常|超限|^(?:bad|fail|invalid|error)$", v, re.I) for v in texts)
                or any(NUM.fullmatch(v) for v in clean) and any(not NUM.fullmatch(v) for v in clean)):
            hint("qc_candidate", "low", column=col)
    return dict(basis="Review against " + (", ".join(n for n, _ in documents) or path.name),
                reader=reader, columns=columns, draft=dict(source_hint=str(path), confidence="low",
                review_required=True, suggestions=suggestions))


def table_specs(path, data):
    ext = path.suffix.lower()
    if ext in (".csv", ".tsv"):
        reader = guess_reader(data)
        reader.update(mixed=True, allow_repeated_header=True, preserve_blank=True)
        return [reader]
    if ext == ".json":
        if re.search(r"^(?:case|resources|task|(?:data[_-]?)?dict(?:ionary)?|work.?order|.*工单.*|.*字典.*)$", path.stem, re.I):
            return []
        obj = loads(data.decode("utf-8-sig"))
        if isinstance(obj, list):
            return [{}] if obj and isinstance(obj[0], dict) else []
        if isinstance(obj, dict):
            return [{"table": k} for k, v in obj.items() if isinstance(v, list) and v
                    and isinstance(v[0], dict)]
        return []
    if ext == ".xlsx":
        import openpyxl
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
        try:
            return [{"sheet": name} for name in book.sheetnames]
        finally:
            book.close()
    if ext in (".db", ".sqlite", ".sqlite3"):
        db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)
        try:
            return [{"table": name} for name, in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        finally:
            db.close()
    return []


def draft_rules(root, out, source=None):
    root, out = Path(root), Path(out)
    documents, tables, errors, drafts = [], [], [], []
    for path in sorted(root.rglob("*")):
        ext = path.suffix.lower()
        if (path.is_symlink() or not path.is_file() or path.name.startswith("rules_draft")
                or ext not in ".csv .tsv .json .xlsx .db .sqlite .sqlite3 .md .txt .yaml .yml".split()):
            continue
        try:
            data = path.read_bytes()
            specs = table_specs(path, data)
            if not specs and ext in (".md", ".yaml", ".yml", ".txt", ".json"):
                documents.append((str(path.relative_to(root)), decode(data, guess_reader(data))[0].splitlines()))
            if not source or path.resolve() in (Path(source).resolve(), (root/source).resolve()):
                tables.extend((path, spec) for spec in specs)
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    for path, spec in sorted(tables, key=lambda pair: pair[0].suffix.lower() == ".json"):
        try:
            rules = propose(path, spec, documents)
            dest = out if out.suffix.lower() == ".json" else out/"rules_draft.json"
            if drafts:
                dest = dest.with_name(f"rules_draft_{len(drafts)+1}.json")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("x", encoding="utf-8") as stream:
                json.dump(rules, stream, ensure_ascii=False, indent=2)
            drafts.append(dict(source=str(path), rules=str(dest), suggestions=len(rules["draft"]["suggestions"])))
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    return dict(drafts=drafts, documents=len(documents), errors=errors)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="cmd", required=True)
    cmd.add_parser("scan").add_argument("root", nargs="?", default="/input")
    p = cmd.add_parser("probe")
    p.add_argument("path")
    p.add_argument("--spec", help="reader options as JSON object")
    d = cmd.add_parser("draft-rules", help="create reviewable per-table drafts without overwriting existing files")
    d.add_argument("root", nargs="?", default="/input")
    d.add_argument("--input", "--root", dest="input_root")
    d.add_argument("--source")
    d.add_argument("--out", default="/app/work")
    args = parser.parse_args()
    if args.cmd == "draft-rules":
        result = draft_rules(args.input_root or args.root, args.out, args.source)
        print(json.dumps(result, separators=(",", ":")))
        parser.exit(0 if result["drafts"] else 1)
    print(json.dumps(scan(args.root) if args.cmd == "scan" else
                     probe(args.path, loads(args.spec) if args.spec else {}), indent=2))
