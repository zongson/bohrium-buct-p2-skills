# SUBMISSION — 科研数据清洗与处理（V2）

## 好任务

科研汇总表转录稿常包含 BOM 残留、跨行混合编码、mojibake 乱码、隐藏控制字符、混合分隔符、重复表头、多指标单位混用与超限 QC 值。基础 Agent 在此类场景中常犯四类高危错误：
1. 把已发表汇总表当原始观测去推算不存在的总体均值/方差/置信区间；
2. 擅自填补缺失值、`ND`、`<LOD`、`-999` 或无效源值，破坏科学真实性；
3. 手写冗长清洗规则 JSON 耗时易漏项，或静默丢弃冲突行导致留存率失账；
4. 质量报告与最终清洗表计数漂移，无法独立复跑审计。

本 Skill 在严守 `revision2` 零填补、零总体推算红线基础上，聚焦「字节侦测与工单规则自动起草 → 可逆单元格账本与 Quarantine 异常隔离表清洗 → 物理独立双级复算验收」全闭环。

## 好作品

本作品延续低摩擦高稳定骨架（`clean_table.py` 仅 1 处 `raise` 且提供 `run` + `result` 双子命令），由三个纯离线 Python 脚本与 `revision2` 规范指南构成：
- **`SKILL.md` 与 `references/revision2-guardrails.md`**：精简为任务快速路由表与最短 4 步可逆清洗闭环，明确 `draft-rules` 审校流程与 `revision2` 绝对红线；
- **`scripts/inspect_inputs.py`**：保留字节级 BOM/编码/mojibake/隐藏字符/分隔符/表头侦测，新增 **`draft-rules`** 子命令自动扫描原始表与工单/数据字典，生成带置信度（`high`/`medium`/`low`）、`source_hint` 与 `review_required` 标注的可执行 **`rules_draft.json`**（自动将 `NA`/`N/A`/`ND`/`<LOD`/`-999` 等标记为 `preserve_missing`，严禁生成任何自动填补或统计推算规则），显著降低运行时手写长规则的轮次损耗与漏项风险；
- **`scripts/clean_table.py`**：基于显式规则与 `Decimal` 精确执行可逆清洗并产出 `cleaned.csv`、`change_ledger.jsonl`、`quality_summary.{json,md}` 与 `rerun.py`；新增 **`--quarantine`** 产出结构化异常隔离表 `quarantine.csv` 与留存率摘要（`retention_rate = kept_rows / raw_rows`）；`result` 子命令严格锁定 `/input/case.json` 原 `case_id` 并拦截总体统计字段；
- **`scripts/verify_cleaning.py`**：物理独立从磁盘重开原表、规则、清洗表、账本、隔离表与报告，使用 `Fraction` 精确复核单位换算，新增 Quarantine 隔离账目与行留存率守恒（`kept_rows + dropped_rows == raw_rows`）核验，明确拆分 **`errors`（硬红线，非 0 退出）** 与 **`warnings`（提示，0 退出）**。

## 好效果

本作品已在本地独立运行 **27 项** 覆盖正向清洗流水线、`draft-rules` 自动起草、Quarantine 隔离表留存审计与 `revision2` 负例对抗的自动化测试（全部 **27/27 PASS**，耗时 9.03 秒）：
- **V1 全量回归（23/23 PASS）**：完整覆盖混合编码/混合分隔符、行置换不变性、精确十进制单位换算可逆性、冲突行保留与显式 `pairs` 去重、原生 SQLite/JSON/XLSX 只读解析，以及擅自填补/伪装映射/未知单位猜测/账本与报告篡改/总体统计字段注入负例拦截；
- **V2 新增验证（4/4 PASS）**：验证 `inspect_inputs.py draft-rules` 生成的可执行草案直接喂给 `clean_table.py run` 且绝不含任何插补规则；验证原生多格式草案与空表留存率（`null`）；验证 `--quarantine` 隔离表与留存率守恒审计；验证双级校验退出码（仅 `warnings` 返回 0，静默填补/行数失账/报告篡改 100% 触发 `ERROR` 拦截）；
- **诚实限制说明**：
  - `draft-rules` 对工单和字典采用保守启发式解析，疑似去重、单位换算与 QC 阈值规则显式标记 `review_required: true`，须由运行时 Agent 结合工单人工确认后再执行；
  - 本地验证基于合成汇总表转录稿与工单用例，未提前接触平台隐藏评测案例，不编造基准分数。
