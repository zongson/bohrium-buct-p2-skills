# SUBMISSION — 统计分析与结果解读（V2）

## 好任务

科研人员面对实验表、随访记录或 SQLite 数据库时，基础 Agent 常犯五类高危统计错误：
1. 静默删失或填补缺失值，不披露重复行与离群点敏感性影响；
2. 跳过正态性与方差齐性检验直接套参数检验，或多元回归忽略 VIF 共线性与异方差诊断；
3. 多指标/多分组任务中逐条手动写零散统计脚本，易漏效应量、固定种子 CI 或 Holm/BH-FDR 多重校正，且极易在 64 轮预算内反复碰壁；
4. 报告中出现“$p<0.05$ 证明有效”或“均值 CI 即个体区间”等概念误导，或手抄数字与计算结果漂移；
5. 手写 `result.json` 遗漏 `output_contract` 字段或发生 `NaN`/`Infinity` 与 `case_id` 偏差。

本 Skill 聚焦「只读多源数据画像与方案推荐 → 一键多分析批处理套件与科研报告草稿 → `result.json` 合同自动装配 → 物理独立复算双级校验」全闭环。

## 好作品

本作品以三个纯离线、低摩擦 Python 脚本与方法选型矩阵构成，兼顾统计严谨度、运行时自由度与高步数效率：
- **`SKILL.md` 与 `references/statistical-decision-matrix.md`**：精简为任务快速路由表与最短 4 步早落盘闭环，清晰固化统计前提、效应量配对、多重校正与科研表述护栏；
- **`scripts/inspect_data_sources.py`**：只读扫描 CSV/TSV/XLSX/JSON/SQLite（自动 UTF-8-SIG/GBK/Latin-1 编码回退与特殊表名兼容），新增 `--suggest-suite` 自动推荐初始 `analysis_suite.json`（含候选分组列、结局列、相关性对、列联表与质量风险标注）；
- **`scripts/stat_engine.py`**：
  - 保留全部 V1 单检验子命令（`describe`/`two_independent`/`two_paired`/`multi_group`/`correlation`/`categorical`/`ols`）并兼容字段别名，新增一键批处理 **`suite`（别名 `batch`）** 与 **`--auto-profile`** 快速模式，单次运行即可完成全表描述统计、重复/IQR 异常明细、前提检验自动路由参数/非参数推断、事后两两比较 + Holm/BH-FDR 校正、全量 vs 去异常敏感性对照与固定种子 Bootstrap CI；
  - 升级多元 **`ols`** 回归：完整输出系数表（$\beta$/SE/$t$/$p$/95% CI）、$R^2$/adj-$R^2$、**各变量 VIF 共线性诊断**、残差正态性、Breusch-Pagan 异方差检验及杠杆/Cook's D 强影响点；
  - 支持 `--draft-out` 自动生成结构化自然科研 **`report_draft.md`** 草稿（锁定统计锚点并内嵌概念护栏提示），新增 **`result` 子命令**按 `/input/case.json` 锁定 `case_id` 并装配 `/app/output/result.json`（拒接 `NaN`/`Inf`）；对小样本/零方差/常量列/空表/完全共线性优雅返回 `not_applicable` 与 `warnings`；
- **`scripts/verify_stats.py`**：独立重开磁盘源数据复算样本量守恒与关键统计量/效应量/CI，支持原有 JSON-Pointer 表格与多节多表自由 Markdown 报告数值绑定核验，明确拆分 **`errors`（硬红线，非 0 退出：数值漂移、漏前提/效应量/校正、误导措辞、`case_id` 或合同错误）** 与 **`warnings`（排版建议，0 退出）**。

## 好效果

本作品已在本地独立运行 **44 项** 覆盖多源读取、批处理套件、OLS+VIF 诊断、自由 Markdown 报告复算与对抗负例的自动化测试（全部 **44/44 PASS**，耗时 6.02 秒）：
- **V1 基线全量回归（25/25 PASS）**：覆盖 CSV/TSV/XLSX/JSON/SQLite 读取画像、7 类统计子命令、固定种子 Bootstrap CI、Holm/BH-FDR 校正、敏感性对照及原有负例对抗；
- **V2 新增验证（19/19 PASS）**：覆盖 `--suggest-suite` 推荐与编码回退、UCI 仿真多指标/SQLite `suite` + `--auto-profile` 批处理、多元 OLS 高共线性 VIF 与异方差/影响点诊断、`report_draft.md` 生成、`result` 子命令 `case_id` 锁定与 `NaN`/`Inf` 拒绝，以及 `verify_stats.py` 双级校验（多节自由报告正确数字返回 0，故意篡改数字/漏前提/写“证明有效”/静默删数/改坏 `case_id` 100% 触发 `ERROR` 拦截）；
- **诚实限制说明**：
  - 本地测试基于合成与仿真数据集及动态合同，未提前接触平台隐藏评测案例，不编造基准分数；
  - 自由报告核验依赖可识别的统计量标签或数值锚点，复杂分层/混合效应模型仍支持运行时 Agent 在 `/app/work/` 按需扩展并附独立复算记录。
