"""Bind a UTF-8 Markdown template to one persisted metrics document."""
import argparse
import hashlib
import json
import math
import re
from pathlib import Path

TOKEN = re.compile(r"{{\s*([\w.-]+)(?::([^{}]*))?\s*}}")
FORMAT = re.compile(r"(?:[,+ -]?\d{0,3}(?:\.\d{1,2})?[dfegFG%E]?)")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj

    data = json.loads(Path(path).read_bytes().decode("utf-8-sig"), object_pairs_hook=unique)
    json.dumps(data, allow_nan=False)
    return data


def write_json(path, obj):
    Path(path).write_bytes((json.dumps(obj, ensure_ascii=False, indent=2,
                                      allow_nan=False) + "\n").encode("utf-8"))


def render(template, metrics):
    """Return exact rendered text and one record per substitution, including repeats."""
    chunks, entries = [], []
    cursor = position = 0
    for match in TOKEN.finditer(template):
        key, spec = match[1], (match[2] or "").strip()
        literal = template[cursor:match.start()]
        if "{{" in literal or "}}" in literal or not FORMAT.fullmatch(spec):
            raise ValueError(f"invalid template before or at {key}")
        value = metrics
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                raise ValueError(f"unresolved placeholder {key}")
            value = value[part]
        if type(value) not in (int, float, str) or (type(value) is float and not math.isfinite(value)):
            raise ValueError(f"invalid metric {key}")
        if isinstance(value, str) and spec:
            raise ValueError(f"numeric format on text {key}")
        rendered = format(value, spec)
        position += len(literal)
        entries.append(dict(key=key, format=spec, value=value, rendered=rendered,
                            start=position, end=position + len(rendered)))
        position += len(rendered)
        chunks.extend((literal, rendered))
        cursor = match.end()
    chunks.append(template[cursor:])
    text = "".join(chunks)
    if "{{" in text or "}}" in text:
        raise ValueError("unresolved or malformed placeholder")
    if __package__:
        from .verify_pipeline import check_literals
    else:
        from verify_pipeline import check_literals
    check_literals(template, metrics)
    return text, entries


def bind_report(metrics_path, template_path, report_path, provenance_path):
    metrics = read_json(metrics_path)
    raw = Path(template_path).read_bytes()
    text, entries = render(raw.decode("utf-8-sig"), metrics)
    encoded = text.encode("utf-8")
    provenance = dict(metrics_sha256=digest(Path(metrics_path).read_bytes()),
                      template_sha256=digest(raw), report_sha256=digest(encoded),
                      entries=entries)
    paths = [Path(p).resolve() for p in (metrics_path, template_path, report_path, provenance_path)]
    if len(set(paths)) != 4 or any(p.is_file() and p.stat().st_nlink > 1 for p in paths[2:]):
        raise ValueError("unsafe report destination")
    paths[2].write_bytes(encoded)
    write_json(paths[3], provenance)
    return provenance


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("metrics", "template", "report", "provenance"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    try:
        info = bind_report(args.metrics, args.template, args.report, args.provenance)
        print(json.dumps(dict(bindings=len(info["entries"]), errors=[], warnings=[])))
    except Exception as exc:
        print(json.dumps(dict(errors=[str(exc)], warnings=[])))
        raise SystemExit(1)
