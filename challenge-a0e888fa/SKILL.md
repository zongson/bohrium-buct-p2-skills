---
name: scientific-table-cleaning-audit
description: Inspect published scientific aggregate table transcriptions, auto-draft reviewable cleaning rules from workorders and data dictionaries without imputing missing values or inferring population statistics, execute reversible cell-ledger cleaning with optional quarantine register and retention auditing, and independently verify on-disk fidelity with dual-tier error/warning checks.
---

# 科研数据清洗与处理（V2 · 工单草案生成 + 隔离表留存审计 + `revision2` 铁律）

本 Skill 面向「含存储/编码故障的已发表汇总表转录稿 + 数据字典 + 单位/QC 规则 + 显式清洗工单」的无损、可逆、单元格级可审计清洗任务。严格遵守 `revision2` 红线，并区分 **`errors`（硬红线，退出码非 0）** 与 **`warnings`（复核/排版提示，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| 扫描输入故障 + 自动生成工单规则草案 | `inspect_inputs.py scan /input` → `inspect_inputs.py draft-rules /input --out /app/work/rules_draft.json` | `references/revision2-guardrails.md` |
| 执行可逆单元格账本清洗 + 隔离表与留存率审计 | `clean_table.py run --source ... --rules ... --quarantine --out /app/output` | `references/revision2-guardrails.md` |
| 锁定 `case_id` 构建 `/app/output/result.json` | `clean_table.py result --case /input/case.json --fields /app/work/result_fields.json --out /app/output` | `references/revision2-guardrails.md` |
| 物理独立磁盘核验（含隔离表与留存率账目平衡） | `verify_cleaning.py check --source ... --rules ... --case /input/case.json --quarantine --out /app/output` | — |

## `revision2` 硬性红线（绝不可违背）

1. **绝不填补缺失/无效源值**：对空值、`NA`/`N/A`/`ND`/`<LOD`/`BLQ`/`-999`/`无效`/超限 QC 值等，**严禁均值/中位数/众数/0/插值填补**；原字面值必须保留并打标。
2. **绝不推断总体统计量**：输入为已发表汇总表转录稿，仅报告直接从磁盘文件复算的确定性计数（行数、列数、缺失数、异常数、去重与冲突行数、留存率），绝不推算总体均值、方差或置信区间。
3. **非目标单元格零静默篡改**：每处修改均须在 `change_ledger.jsonl` 中有明确 `rule_id` 与可逆记录；主键冲突默认保留并打标，仅在工单明确授权 `dedup.pairs` 时才合并剔除。

## 最短 4 步可逆清洗闭环

### Step 1 — 字节级故障侦测 + 一键生成可审核规则草案
```bash
python3 /skills/weekly-skill/scripts/inspect_inputs.py scan /input
python3 /skills/weekly-skill/scripts/inspect_inputs.py draft-rules /input \
  --source /input/<源表文件> \
  --out /app/work/rules_draft.json
```
- 自动检测 BOM/混合编码/mojibake/隐藏控制字符/混合分隔符/重复表头/缺失编码（`NA`/`N/A`/`ND`/`<LOD`/`-999` 等，自动标注为 `preserve_missing` 严禁填补），并带置信度与 `review_required` 提示；
- 对照 `/input/` 中的数据字典、单位/QC 规则与显式清洗工单审校补充 `rules_draft.json` 后保存为 `/app/work/rules.json`（保留 `basis` 规则出处）。

### Step 2 — 执行可逆清洗、账本落盘与异常隔离表（Quarantine）
```bash
python3 /skills/weekly-skill/scripts/clean_table.py run \
  --source /input/<源表文件> \
  --rules /app/work/rules.json \
  --quarantine \
  --out /app/output
```
原子化产出 `cleaned.csv`、`change_ledger.jsonl`、`quarantine.csv`（含异常/超限 QC/剔除行明细与留存率 `retention_rate = kept_rows / raw_rows`）、`quality_summary.json`、`quality_summary.md`、`rules.json` 与 `rerun.py`。多表案例可为每表指定独立子目录并用 `--table-dir` 逐表核验。

### Step 3 — 锁定 `case_id` 构建 `/app/output/result.json`
```bash
python3 /skills/weekly-skill/scripts/clean_table.py result \
  --case /input/case.json \
  --fields /app/work/result_fields.json \
  --out /app/output
```
自动从 `/input/case.json` 原样锁定 `case_id` 并拦截任何推断总体统计量字段。

### Step 4 — 物理独立复算与双级校验
```bash
python3 /skills/weekly-skill/scripts/verify_cleaning.py check \
  --source /input/<源表文件> \
  --rules /app/work/rules.json \
  --case /input/case.json \
  --quarantine \
  --out /app/output
```
- 独立从磁盘用有理数复核单位换算，核验零静默填补、零未记录改动、`kept_rows + dropped_rows == raw_rows` 留存率账目平衡、报告与清洗表 100% 同源及 `output_contract` 完整；
- `errors` 非空则退出码非 0 须立即修复；仅含 `warnings` 时退出码为 0。
