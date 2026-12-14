# 五阶段多步骤数据分析编排与数字溯源参考

## 1. 五阶段产物血缘

| 阶段 | 核心职责 | 关键产物 | 检查点保障 |
|---|---|---|---|
| `ingest` | 多表/CSV/TSV/XLSX/SQLite 只读加载与字段别名对齐 | 标准化原始表快照 | 锁定原始输入 SHA-256 与输入顺序 |
| `clean` | 显式缺失/异常/去重规则执行与可逆审计（不静默丢行或插补） | `cleaned.csv` + 清洗审计 | 支持 `undo_clean` 回溯验证 |
| `analyze` | 前提驱动描述/推断统计、效应量与固定种子置信区间 | `metrics.json`（单一真值） | 固定随机种子可复现 |
| `visualize` | 直接消费 `cleaned.csv` 与 `metrics.json` 绘制色盲安全图 | 发表级图件（PNG/PDF） | 图形与底层数据严格同源 |
| `report` | `report_binder.py` 程序化回填模板占位符并写入合同元数据 | `report.md`、`number_provenance.json`、`result.json` | 零手抄数字；未解析占位符即阻断 |

## 2. 自定义阶段钩子（高自由度扩展）
当案例需要定制清洗、回归模型或多面板图时，在 `/app/work/custom_stages.py` 定义接收 `StageContext`（含 `ctx.read(...)`、`ctx.path(...)`、`ctx.params`、`ctx.default()`）的函数，并通过 `--stage analyze=custom_stages:my_analyze` 挂载，既保持完全自由，又自动享受 SHA-256 检查点、`--resume` 与 `verify_pipeline.py` 独立验收。
