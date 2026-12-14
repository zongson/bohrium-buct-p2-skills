"""Run five checkpointed stages. Use --stage analyze=module:function for trusted hooks.

A hook receives a StageContext. Read earlier artifacts via ctx.read(name), call
ctx.default() to extend the built-in step, and write into ctx.path(name). An
analyze hook may instead return a metrics dict. Put all external settings in
--params '{"analyze": {...}}' so they participate in cache invalidation.
"""
import argparse
import copy
import hashlib
import importlib
import inspect
import json
import os
import shutil
import sys
import sqlite3
import tempfile
import time
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

if __package__:
    from . import analysis_toolkit as data, report_binder as binder, verify_pipeline as verifier
else:
    import analysis_toolkit as data
    import report_binder as binder
    import verify_pipeline as verifier

STAGES = ("ingest", "clean", "analyze", "visualize", "report")
FILES = {
    "ingest": ("ingested.csv", "sources.json"),
    "clean": ("cleaned.csv", "cleaning_log.json"),
    "analyze": ("metrics.json",),
    "visualize": ("figure.png", "figure.svg"),
    "report": ("report_template.txt", "report.md", "number_provenance.json", "result.json"),
}
PRIVATE = {"ingested.csv", "sources.json", "report_template.txt"}
MANIFEST = "pipeline_manifest.json"


def diagnostic(exc):
    message = str(exc)
    if isinstance(exc, ZeroDivisionError):
        return "ZERO_DIVISION", "Check denominators and mark undefined ratios explicitly."
    if isinstance(exc, UnicodeError) or message.startswith("unknown encoding"):
        return "ENCODING", "Specify ingest.encoding or export UTF-8 with BOM."
    if isinstance(exc, sqlite3.Error):
        return "SQLITE_ACCESS", "Close writers and supply a readable checkpointed snapshot."
    if "empty table" in message:
        return "EMPTY_TABLE", "Supply a header and at least one observation."
    if isinstance(exc, KeyError) or any(t in message for t in
            ("unknown group", "value field", "missing join column")):
        return "MISSING_COLUMN", "Check field names and ingest aliases."
    return "STAGE_ERROR", "Correct the reported problem and retry with --resume."


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def signature(obj):
    return binder.digest(json.dumps(obj, sort_keys=True, allow_nan=False).encode())


def publish(source, target):
    # A same-directory rename also works when work and output are different mounts.
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        shutil.copyfile(source, tmp_path)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def checkpoint(manifest, work):
    with tempfile.TemporaryDirectory(dir=work) as folder:
        source = Path(folder) / MANIFEST
        binder.write_json(source, manifest)
        os.replace(source, work / MANIFEST)


def default_template(metrics):
    text = ("# Analysis of {{value}}\n\nIncluded {{n}} of {{n_total}} observations "
            "({{n_excluded}} excluded, see cleaning_log.json). "
            "Overall mean {{mean:.3f}}.\n\n")
    if metrics.get("group"):
        text += "Groups by {{group}} in contrast order are A ({{group_a}}) and B ({{group_b}}).\n\n"
    text += "{{method}} assuming independent observations. Estimated {{effect_name}} = {{effect:.3f}}."
    if metrics.get("ci_low") is not None:
        text += (" {{ci_level}}% percentile bootstrap CI [{{ci_low:.3f}}, {{ci_high:.3f}}]"
                 " ({{draws}} draws, seed {{seed}}).")
    else:
        text += " Insufficient replication for a bootstrap interval."
    if metrics.get("p_value") is not None:
        text += " Two-sided p = {{p_value:.4g}}."
    return text + "\n\n![Distribution of included values](figure.png)\n"


class StageContext:
    def __init__(self, runner, name, params, folder):
        self.warnings = []
        self.runner, self.name, self.params, self.folder = runner, name, params, folder

    def read(self, name):
        return self.runner.location(name)

    def path(self, name):
        if name not in FILES[self.name]:
            raise ValueError(f"unexpected {self.name} output {name}")
        return self.folder / name

    def default(self):
        params, runner, dst = self.params, self.runner, self.path
        if self.name == "ingest":
            fields, rows, sources = data.ingest(runner.inputs, **params)
            for source in sources:
                if source.get("encoding") in ("gbk", "latin-1"):
                    self.warnings.append(dict(code="ENCODING_FALLBACK", path=source["path"],
                                              encoding=source["encoding"],
                                              suggestion="Confirm encoding or specify ingest.encoding."))
            data.write_csv(dst("ingested.csv"), fields, rows)
            binder.write_json(dst("sources.json"), sources)
        elif self.name == "clean":
            rows, audit = data.clean(data.read_csv(self.read("ingested.csv")), **params)
            data.write_csv(dst("cleaned.csv"), list(rows[0]), rows)
            binder.write_json(dst("cleaning_log.json"), audit)
        elif self.name in ("analyze", "visualize"):
            rows = data.read_csv(self.read("cleaned.csv"))
            audit = binder.read_json(self.read("cleaning_log.json"))
            if self.name == "analyze":
                metrics = data.analyze(rows, audit, **params)
                binder.write_json(dst("metrics.json"), metrics)
                return metrics
            data.visualize(rows, audit, binder.read_json(self.read("metrics.json")),
                           self.folder, **params)
        else:
            metrics = binder.read_json(self.read("metrics.json"))
            template = dst("report_template.txt")
            if runner.template:
                shutil.copyfile(runner.template, template)
            else:
                template.write_bytes(default_template(metrics).encode())
            binder.bind_report(self.read("metrics.json"), template, dst("report.md"),
                               dst("number_provenance.json"))
            result = verifier.build_result(runner.case_id, runner.contract, metrics)
            binder.write_json(dst("result.json"), result)


class PipelineRunner:
    def __init__(self, inputs, case_id, output_contract=None, work="/app/work",
                 output="/app/output", params=None, template=None, stages=None):
        self.work, self.output = Path(work).resolve(), Path(output).resolve()
        if self.work == self.output:
            raise ValueError("use distinct work and output directories")
        if isinstance(inputs, (str, Path)):
            inputs = [inputs]
        self.inputs = [Path(p).resolve(strict=True) for p in inputs]
        self.template = Path(template).resolve(strict=True) if template else None
        self.case_id = case_id
        self.contract = {} if output_contract is None else output_contract
        self.params = params or {}
        self.stages = {}
        if not isinstance(case_id, str) or not case_id.strip() or not isinstance(self.contract, dict):
            raise ValueError("expected nonempty case_id and object output_contract")
        if not self.inputs or len(set(self.inputs)) != len(self.inputs):
            raise ValueError("provide distinct input files")
        if set(self.params).difference(STAGES) or not all(isinstance(p, dict) for p in self.params.values()):
            raise ValueError("params must map stage names to objects")
        for name, func in (stages or {}).items():
            self.register_stage(name, func)
        self._guard()

    def location(self, name):
        if not any(name in names for names in FILES.values()):
            raise ValueError(f"unknown artifact {name}")
        return (self.work if name in PRIVATE else self.output) / name

    def _guard(self):
        targets = [self.location(k) for names in FILES.values() for k in names]
        targets += [self.work / MANIFEST, self.output / MANIFEST]
        for path in targets:
            if path in self.inputs or path == self.template or path.is_symlink() or (
                    path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
                raise ValueError(f"unsafe destination {path}")

    def register_stage(self, name, func=None):
        if name not in STAGES:
            raise ValueError(f"unknown stage {name}")
        if func is None:
            return lambda fn: self.register_stage(name, fn)
        if not callable(func):
            raise TypeError("expected a callable")
        self.stages[name] = func
        return func

    def _implementation(self, name):
        # Hash only the toolkit routines used by this stage.
        routines = {
            "ingest": (data._snapshot, data._read, data._text, data.ingest, data.write_csv),
            "clean": (data.read_csv, data.clean, data._number, data.write_csv),
            "analyze": (data.read_csv, data.samples, data._rank_effect, data.analyze),
            "visualize": (data.read_csv, data.samples, data.visualize),
            "report": (default_template, verifier.build_result, verifier.check_literals),
        }
        identity = [inspect.getsource(StageContext.default), inspect.getsource(binder.read_json),
                    inspect.getsource(binder.write_json)]
        identity.extend(inspect.getsource(f) for f in routines[name])
        if name == "report":
            identity.append(sha256(binder.__file__))
        func = self.stages.get(name)
        if func is not None:
            source = inspect.getsourcefile(func)
            identity.extend([func.__module__, func.__qualname__,
                             sha256(source) if source and Path(source).is_file()
                             else repr(func)])
        return signature(identity)

    def _hashes(self, name):
        hashes = {}
        for file in FILES[name]:
            path = self.location(file)
            if path.is_symlink() or not path.is_file() or not path.stat().st_size:
                raise ValueError(f"missing or empty {file}")
            hashes[file] = sha256(path)
        return hashes

    def _commit(self, ctx, manifest):
        """Restore the previous stage files on write or validation failures."""
        name = ctx.name
        backup = ctx.folder / "previous"
        backup.mkdir()
        committed = []
        try:
            for file in FILES[name]:
                target = self.location(file)
                if target.exists():
                    shutil.copy2(target, backup / file)
                publish(ctx.path(file), target)
                committed.append(file)
            if name == "analyze":
                verifier.verify_counts(self.work, self.output, manifest,
                                       binder.read_json(self.location("metrics.json")))
            elif name == "visualize":
                verifier.verify_figure(self.output)
            elif name == "report":
                metrics = binder.read_json(self.location("metrics.json"))
                verifier.verify_numbers(self.work, self.output, metrics, self.template)
                verifier.verify_contract(self.output, binder.read_json(self.location("result.json")),
                                         self.case_id, self.contract, metrics, pending_manifest=True)
            return self._hashes(name)
        except BaseException:
            for file in reversed(committed):
                if (backup / file).exists():
                    publish(backup / file, self.location(file))
                else:
                    self.location(file).unlink(missing_ok=True)
            raise

    def run(self, resume=False):
        self._guard()
        for directory in (self.work, self.output):
            directory.mkdir(parents=True, exist_ok=True)
        previous = {}
        if resume and (self.work / MANIFEST).is_file():
            previous = binder.read_json(self.work / MANIFEST).get("stages", {})
        raw = {str(p): sha256(p) for p in self.inputs}
        manifest = dict(version=1, case_id=self.case_id, output_contract=self.contract,
                        inputs=raw, input_order=list(raw), stages={}, status="running",
                        template=str(self.template) if self.template else None)
        manifest.update(warnings=[], errors=[], tier_hashes={})
        upstream = signature(raw)
        dependencies = raw.copy()
        for name in STAGES:
            old = previous.get(name, {})
            params = copy.deepcopy(self.params.get(name, {}))
            tier = "core" if name in STAGES[:3] else "presentation"
            settings = dict(params=params, tier=tier, upstream_sha256=upstream,
                             implementation=self._implementation(name))
            if name == "ingest":
                settings["order"] = list(raw)
            if name == "report":
                settings.update(case_id=self.case_id, output_contract=self.contract,
                                template_sha256=sha256(self.template) if self.template else None)
            entry = dict(inputs=dependencies.copy(), settings=settings, params_sha256=signature(settings))
            reusable = (old.get("status") == "completed" and
                        all(old.get(k) == v for k, v in entry.items()))
            if reusable:
                try:
                    reusable = self._hashes(name) == old.get("outputs")
                except (OSError, ValueError):
                    reusable = False
            if reusable:
                entry = dict(old, skipped=True)
                manifest["stages"][name] = entry
            else:
                start = time.perf_counter()
                history = old.get("failures", []).copy()
                if old.get("status") in ("running", "failed"):
                    history.append(dict(attempt=old["attempt"], error=old.get("error", "interrupted"),
                                        elapsed_s=old["elapsed_s"], params_sha256=old["params_sha256"]))
                entry.update(status="running", skipped=False, outputs={}, elapsed_s=0,
                             failures=history,
                             attempt=old.get("attempt", 0) + 1)
                manifest["stages"][name] = entry
                checkpoint(manifest, self.work)
                try:
                    with tempfile.TemporaryDirectory(dir=self.work) as temp:
                        ctx = StageContext(self, name, copy.deepcopy(params), Path(temp))
                        entry["warnings"] = ctx.warnings
                        result = self.stages[name](ctx) if name in self.stages else ctx.default()
                        if name == "analyze" and result is not None:
                            binder.write_json(ctx.path("metrics.json"), result)
                        for file in FILES[name]:
                            src = ctx.path(file)
                            if src.is_symlink() or not src.is_file() or not src.stat().st_size:
                                raise ValueError(f"missing or empty {file}")
                        for key, expected in dependencies.items():
                            src = Path(key) if key in raw else self.location(key)
                            if sha256(src) != expected:
                                raise ValueError(f"input changed during {name}: {key}")
                        self._guard()
                        hashes = self._commit(ctx, manifest)
                    entry.update(outputs=hashes, status="completed")
                except BaseException as exc:
                    code, suggestion = diagnostic(exc)
                    entry.update(error_code=code, suggestion=suggestion)
                    manifest["errors"].append(dict(stage=name, code=code, message=str(exc),
                                                   suggestion=suggestion))
                    manifest["status"] = "failed"
                    entry.update(status="failed", error=f"{type(exc).__name__}: {exc}",
                                 resume_from=name)
                    raise
                finally:
                    entry["elapsed_s"] = time.perf_counter() - start
                    checkpoint(manifest, self.work)
                    if entry["status"] == "failed":
                        publish(self.work / MANIFEST, self.output / MANIFEST)
            manifest["warnings"].extend(entry.get("warnings", []))
            upstream = signature([entry["params_sha256"], entry["outputs"]])
            manifest["tier_hashes"][tier] = upstream
            dependencies.update(entry["outputs"])
        manifest["status"] = "completed"
        checkpoint(manifest, self.work)
        publish(self.work / MANIFEST, self.output / MANIFEST)
        try:
            verifier.verify_pipeline(self.work, self.output, self.case_id, self.contract, self.inputs)
        except Exception as exc:
            manifest["errors"].append(dict(stage="verify", code="VERIFICATION", message=str(exc),
                                           suggestion="Check artifact lineage and case contract."))
            manifest.update(status="failed", error=f"verification: {exc}")
            manifest["stages"]["report"].update(status="failed", resume_from="report",
                                                 error=manifest["error"])
            checkpoint(manifest, self.work)
            publish(self.work / MANIFEST, self.output / MANIFEST)
            raise
        return manifest


def run_pipeline(*args, resume=False, **kwargs):
    return PipelineRunner(*args, **kwargs).run(resume=resume)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", "--inputs", nargs="+", action="extend", required=True)
    parser.add_argument("--work", "--work-dir", default="/app/work")
    parser.add_argument("--output", "--output-dir", default="/app/output")
    parser.add_argument("--case", type=Path, help="JSON with case_id and output_contract")
    parser.add_argument("--case-id")
    parser.add_argument("--output-contract", help="JSON object or file")
    parser.add_argument("--params", default="{}", help="per-stage JSON object or file")
    parser.add_argument("--template", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--stage", action="append", default=[], metavar="NAME=MODULE:FUNCTION")
    for option in ("value", "group", "table", "sheet"):
        parser.add_argument("--" + option)
    parser.add_argument("--seed", type=int)
    args = parser.parse_args()
    case, contract = verifier.case_settings(args.case, args.case_id, args.output_contract)
    params = verifier.json_argument(args.params)
    for name, options in (("ingest", ("table", "sheet")), ("clean", ("value", "group")),
                          ("analyze", ("seed",))):
        for option in options:
            if getattr(args, option) is not None:
                params.setdefault(name, {})[option] = getattr(args, option)
    runner = PipelineRunner(args.input, case, contract, args.work, args.output, params, args.template)
    for spec in args.stage:
        name, ref = spec.split("=", 1)
        module, func = ref.rsplit(":", 1)
        runner.register_stage(name, getattr(importlib.import_module(module), func))
    manifest = runner.run(args.resume)
    print(json.dumps({k: "skipped" if v["skipped"] else v["status"]
                      for k, v in manifest["stages"].items()}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        code, suggestion = diagnostic(exc)
        print(json.dumps(dict(errors=[dict(code=code, message=str(exc), suggestion=suggestion)],
                              warnings=[])))
        sys.exit(1)
