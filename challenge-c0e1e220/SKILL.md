---
name: scientific-statistical-analysis-audit
description: Inspect CSV/TSV/XLSX/JSON/SQLite research datasets, run one-shot multi-endpoint statistical analysis suites with assumption checks, effect sizes, seeded Bootstrap CIs, Holm/BH-FDR multiplicity adjustments, OLS+VIF diagnostics, sensitivity comparisons, scientific report drafting, contract-locked result.json assembly, and dual-tier independent recomputation verification.
---

# 科研统计分析与结果解读（V2 · 一键套件批处理 + OLS/VIF + 独立复算双级校验）

本 Skill 面向科研数据分析中的描述统计、假设前提驱动推断、多元回归诊断、敏感性对照与严谨结果解读任务。所有脚本严格离线运行，stdout 输出紧凑 JSON 摘要，并区分 **`errors`（科学红线，退出码非 0）** 与 **`warnings`（非致命格式建议，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| 多指标/多分组综合分析（一键全套产出） | `inspect_data_sources.py --suggest-suite` → `stat_engine.py suite --spec ... --draft-out ...` | `references/statistical-decision-matrix.md` |
| 快速摸底全表描述 + 自动分组对比 + 敏感性 | `stat_engine.py suite <data> --auto-profile --group <col> --draft-out /app/work/report_draft.md` | `references/statistical-decision-matrix.md` |
| 单项检验或多元回归（含 VIF / BP 异方差 / Cook's D） | `stat_engine.py {describe\|two_independent\|two_paired\|multi_group\|correlation\|categorical\|ols}` | `references/statistical-decision-matrix.md` |
| 一键锁定 `case_id` 装配 `/app/output/result.json` | `stat_engine.py result --case /input/case.json --stats ... --report ... --out /app/output/result.json` | — |

## 科学硬红线（绝不可违背）

1. **禁止静默删行与静默填补**：精确汇报每列缺失数、重复行与 IQR/MAD 异常值；主分析与去重/去异常敏感性对照并列展示，绝不悄悄删改原数据。
2. **前提驱动选法 + 效应量 + 置信区间 + 多重校正**：推断前必检正态性（Shapiro-Wilk 等）与方差齐性（median-centered Levene），自动匹配参数/非参数检验、配对效应量（Hedges' g / Cliff's $\delta$ / rank-biserial $r$ / $\eta^2$ / $\omega^2$ / $\epsilon^2$ / Cramér's $V$ / $r$ / $R^2$）、固定种子 CI 及 Holm/BH-FDR 校正。
3. **严禁误导解读措辞**：绝不把 `p < 0.05` 写成「证明有效 / 证实因果」；绝不把均值置信区间误读为「个体取值范围」；严格区分统计显著与实际意义。
4. **数值同源零漂移**：报告与 `result.json` 的每个数字必须与源数据独立复算一致，拒绝 `NaN`/`Infinity`，严格锁定 `/input/case.json` 的 `case_id`。

## 最短 4 步早落盘闭环

### Step 1 — 只读侦测多源数据并生成推荐分析套件草案
```bash
python3 /skills/weekly-skill/scripts/inspect_data_sources.py inspect /input \
  --suggest-suite /app/work/analysis_suite.json
```
统一扫描 CSV/TSV/XLSX/JSON/SQLite（自动编码回退 UTF-8-SIG/GBK/Latin-1），输出表结构、单位线索、缺失/重复/零方差/离群概览，并生成初始 `analysis_suite.json` 供你结合 `/input/task.md` 按需增删裁剪。

### Step 2 — 一键执行批处理统计套件并生成自然科研报告草稿
```bash
python3 /skills/weekly-skill/scripts/stat_engine.py suite /input/<数据源> \
  --table <可选SQLite表名> \
  --spec /app/work/analysis_suite.json \
  --adjust holm --alpha 0.05 --seed 42 --bootstrap 1000 \
  --output /app/output/stats.json \
  --draft-out /app/work/report_draft.md
```
- 无自定义 spec 时可直接加 `--auto-profile --group <分组列>` 一键完成全量描述、质量审计、自动路由组间/事后两两校正、敏感性对照与固定种子 Bootstrap CI；
- `ols` 自动输出系数表（$\beta$/SE/$t$/$p$/95% CI）、$R^2$/adj-$R^2$、**各变量 VIF 多重共线性诊断**、残差正态性、Breusch-Pagan 异方差与杠杆/Cook's D 强影响点；
- 基于 `/app/work/report_draft.md` 结合研究背景润色定稿至 `/app/output/report.md`（保留精确数值与局限说明）。

### Step 3 — 一键装配契约合规的 `/app/output/result.json`
```bash
python3 /skills/weekly-skill/scripts/stat_engine.py result \
  --case /input/case.json \
  --stats /app/output/stats.json \
  --report /app/output/report.md \
  --out /app/output/result.json
```
自动锁定 `case_id`、校验无 `NaN`/`Inf` 并对齐 `/input/case.json` 的 `output_contract`。

### Step 4 — 独立磁盘复算与双级校验
```bash
python3 /skills/weekly-skill/scripts/verify_stats.py verify \
  /input/<数据源> /app/output/stats.json /app/output/report.md /app/output/result.json \
  --case /input/case.json --table <可选SQLite表名>
```
- 独立重开原始数据源复算样本量守恒与关键统计量/效应量/CI，支持多节多表自由 Markdown 报告及 JSON-Pointer 附录；
- 存在 `errors`（数值漂移、漏前提/效应量/校正、误导措辞、`case_id` 或合同错误）时退出码非 0 须立即修复；仅有 `warnings`（次要排版建议）时退出码为 0。

## 边界降级说明

小样本（$n<3$）、组内零方差、常量列、空表或完全共线性矩阵不会崩溃，均优雅返回 `status: "not_applicable"` 与结构化 `warnings`，须在报告与 `result.json` 中如实披露限制。
