---
name: multistep-scientific-data-analysis-pipeline
description: Orchestrate end-to-end five-stage scientific data analysis (ingest, auditable clean, assumption-checked statistics, publication visualization, and provenance-bound report generation) with tiered core/presentation SHA-256 caching, incremental resume, SQLite join/foreign-key auditing, zero manual number transcription, contract-locked result.json assembly, and dual-tier independent lineage verification.
---

# 多步骤数据分析 Agent（V2 · 分层哈希增量复跑 + SQLite 外键审计 + 双级验收）

本 Skill 面向「多源表格/SQLite 导入对齐 → 可逆清洗与异常隔离 → 前提驱动统计 → 同源可视化 → 报告数字程序化回填」五阶段流水线任务。采用 **`core`（Stage 1–3）与 `presentation`（Stage 4–5）分层内容哈希**，改报告模板或微调图表无需重跑耗时的数据清洗与分析，并区分 **`errors`（硬红线，退出码非 0）** 与 **`warnings`（非致命建议，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| 端到端五阶段首次运行（自动落盘全套交付物） | `pipeline_runner.py --input ... --case /input/case.json --work /app/work --output /app/output` | `references/five-stage-orchestration.md` |
| 仅改报告模板或微调图表（跳过 Stage 1–3 零重跑） | 保持原 `--work` / `--output`，修改模板或 `--params` 下游段后加 `--resume` | `references/five-stage-orchestration.md` |
| 多表 SQLite 联查、孤立外键与多对多行数膨胀审计 | 在自定义阶段或脚本中调用 `analysis_toolkit.audit_sqlite_joins(db_path, join_specs)` | `references/five-stage-orchestration.md` |
| 独立校验血缘或一键按合同补齐 `/app/output/result.json` | `verify_pipeline.py --case /input/case.json --work /app/work --output /app/output --build-result --json` | — |

## 硬性红线（绝不可违背）

1. **原始输入只读锁定**：绝不修改 `/input/` 原件；`pipeline_runner.py` 锁定原始文件 SHA-256 并在路径冲突时 fail-closed。
2. **禁止静默丢行或手抄数字**：清洗异常记录进入隔离摘要（Quarantine summary）并记入留存率；报告中全部统计数字必须经 `report_binder.py` 从单一真值 `/app/output/metrics.json` 以 `{{key}}` / `{{key:.3f}}` 模板程序化绑定并生成 `number_provenance.json`。
3. **禁止未解析占位符与手写指标漂移**：`report_binder.py` 与 `verify_pipeline.py` 自动拦截未解析 `{{...}}`、绑定数字篡改及手写文本数字与 `metrics.json` 漂移。
4. **严格合同与有限数值**：`result.json` 必须锁定 `/input/case.json` 原 `case_id`、覆盖 `output_contract` 全部必填字段，拒绝任何 `NaN`/`Infinity`。

## 最短 4 步增量闭环

### Step 1 — 勘察输入与多表 SQLite 联查审计（多表库强烈建议）
检查 `/input/case.json`、`task.md` 与数据文件；若输入含多表 SQLite，在 `/app/work/` 中调用：
```python
import sys
sys.path.insert(0, "/skills/weekly-skill/scripts")
import analysis_toolkit
print(analysis_toolkit.audit_sqlite_joins("/input/data.sqlite"))
```
一键获取声明/指定外键的孤立键计数（`orphan_keys`）、多对多笛卡尔膨胀系数（`expansion_factor`）与 join 留存率。

### Step 2 — 运行五阶段分层检查点流水线
```bash
python3 /skills/weekly-skill/scripts/pipeline_runner.py \
  --input /input/<数据文件> \
  --case /input/case.json \
  --work /app/work \
  --output /app/output \
  --params /app/work/params.json \
  --template /app/work/report_template.md
```
- 需要定制某阶段科研逻辑时追加 `--stage <ingest|clean|analyze|visualize|report>=<module:func>`（外置配置放入 `--params` 参与哈希失效判断）；
- 遇到空表、缺列、编码冲突（UTF-8-SIG/GBK/Latin-1）、除零或 SQLite 锁冲突时，结构化错误码与降级建议自动落盘至 `pipeline_manifest.json` 而不破坏前序合格产物。

### Step 3 — 局部精修报告/图表并分层 `--resume` 增量刷新
修改 `/app/work/report_template.md` 或图表配置后，直接加 `--resume` 重跑 Step 2 命令：
- 系统自动校验核心层 `core`（Stage 1–3）哈希未变并 **0 次重跑跳过**，仅增量刷新展示层 `presentation`（Stage 4–5）与 `tier_hashes`！

### Step 4 — 独立全链路血缘验收与 `result.json` 合同补齐
```bash
python3 /skills/weekly-skill/scripts/verify_pipeline.py \
  --case /input/case.json \
  --input /input/<数据文件> \
  --work /app/work \
  --output /app/output \
  --build-result --json
```
- `verify_pipeline.py` 不导入编排器/工具库/绑定器，物理独立核验原始文件哈希、两层血缘连贯、清洗样本量复算、报告回填数字零漂移、图件非空白及合同完整；
- `errors` 非空则退出码非 0 须修复；仅含 `warnings` 时退出码为 0。
