# SUBMISSION — 多步骤数据分析 Agent（V2）

## 好任务

多步骤科研数据分析任务需要把多源表格/SQLite 导入、显式清洗、前提驱动统计、发表级可视化与汇报撰写连成一条口径严丝合缝的闭环。基础 Agent 在长链条下常面临四大顽疾：
1. 五段口径相互打架（清洗留存、统计样本量、图表标注与报告数字漂移）；
2. 多表 SQLite 联查发生隐性孤立外键或多对多笛卡尔行数膨胀却毫无察觉；
3. 末尾微调报告模板或图表时触发强耦合哈希失效，被迫全量重跑耗时的清洗与分析；
4. 遇到空表、编码冲突、除零或锁冲突时直接裸崩，且手写 `result.json` 易漏合同字段。

本 Skill 聚焦「分层内容哈希（`core` 1–3 vs `presentation` 4–5）增量复跑 + SQLite 外键与膨胀审计 + 单一真值 `metrics.json` 程序化数字回填 + 物理独立双级验收」端到端闭环。

## 好作品

本作品由四个低耦合、纯离线 Python 脚本与编排指南构成：
- **`SKILL.md` 与 `references/five-stage-orchestration.md`**：精简为任务快速路由表与最短 4 步增量闭环，清晰呈现分层复跑、`--stage` 自定义阶段钩子与 SQLite 外键审计入口；
- **`scripts/pipeline_runner.py`**：将 5 阶段拆分为 `core`（`ingest`/`clean`/`analyze`）与 `presentation`（`visualize`/`report`）两层哈希血缘（`tier_hashes`）；修改报告模板或图表参数后执行 `--resume` 自动跳过核心层 3 阶段（0 次重跑），仅增量刷新下游展示层；对空表、缺列、编码冲突、除零及只读锁冲突提供结构化错误码与降级建议写入 `pipeline_manifest.json`；
- **`scripts/analysis_toolkit.py`**：在多源导入、可逆清洗、前提驱动统计与色盲安全出图基础上，新增 **`audit_sqlite_joins(db_path, join_specs=None)`** 自动审计 SQLite 主外键孤立键计数（`orphan_keys`）、多对多笛卡尔膨胀系数（`expansion_factor`）与 join 留存率，并为清洗补充异常隔离摘要（Quarantine summary）；
- **`scripts/report_binder.py`**：支持模板增量重绑定 `metrics.json` 占位符并刷新 `number_provenance.json`，自动检测未解析占位符与手写指标漂移；
- **`scripts/verify_pipeline.py`**：零内部依赖独立重开磁盘产物校验原文件哈希、两层血缘连贯、样本量复算、报告数字零漂移与图件可读性；新增 **`--build-result`** 自动锁定 `case_id` 并按 `output_contract` 补齐 `result.json`（拒接 `NaN`/`Inf`），以 `errors`（非 0 退出）vs `warnings`（0 退出）双级输出（支持 `--json`）。

## 好效果

本作品已在本地独立运行 **20 项** 覆盖五阶段端到端串联、分层增量复跑、SQLite 外键审计、异常优雅降级与篡改对抗负例的自动化测试（全部 **20/20 PASS**，耗时 15.94 秒）：
- **V1 基线全量回归（15/15 PASS）**：覆盖多源 CSV/TSV/XLSX/SQLite 五阶段流水线、自定义阶段钩子、断点恢复及数字篡改/空白图/路径冲突/合同缺失负例拦截；
- **V2 新增验证（5/5 PASS）**：通过执行计数器实证仅改报告模板仅重跑 Stage 5、改图表配置仅重跑 Stage 4–5（Stage 1–3 均 **0 次重跑**）且两层血缘通过独立验收；实证 `audit_sqlite_joins()` 准确检出孤立外键与多对多行数膨胀（`expansion_factor > 1.0`）；验证空表/GBK 编码/缺列/除零结构化降级、`--build-result` 锁定 `case_id` 并拒绝非有限数，以及 `errors` vs `warnings` 双级退出码；
- **诚实限制说明**：
  - 本地验证基于合成数据集、多表 SQLite 与动态合同用例，未提前接触平台隐藏评测案例，不编造基准分数；
  - 特殊定制化统计建模仍可通过 `--stage` 钩子扩展并在 `--params` 注册参数以纳入分层缓存校验。
