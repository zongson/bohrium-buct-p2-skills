---
name: scientific-data-visualization-audit
description: Profile CSV/TSV/XLSX/JSON/SQLite scientific tables, build publication-grade Matplotlib figures using customizable multi-panel scientific plot helpers with Okabe-Ito colorblind-safe/grayscale-redundant styling, auto-populate figure_manifest.json and contract-locked result.json, and independently verify DPI, clipping, text-bbox collisions, anti-misleading baselines, contact sheets, and source-data fidelity.
---

# 科研数据可视化（V2 · 快捷科研组合图 + 自动清单构建 + 碰撞与防误导审计）

本 Skill 面向「从科研表格或 SQLite 数据库出发，选定恰当图型、交付可复跑绘图脚本、发表级 PNG/PDF/SVG 图件、独立图注与合规 `result.json`」任务。所有快捷图模板均返回原生 `(fig, ax)` / `(fig, axes)` 保留 100% 二次定制自由度，验图器区分 **`errors`（硬红线，退出码非 0）** 与 **`warnings`（排版建议，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| 只读数据剖析与多表 SQLite 图型推荐 | `data_profiler.py /input/<文件> --goal auto [--all-tables]` | `references/chart-selection-and-style.md` |
| 一键绘制可二次编辑科研组合图 | `pub_theme.{plot_group_distribution\|plot_mean_ci\|plot_regression_band\|plot_correlation_heatmap\|create_multipanel_figure}` | `references/chart-selection-and-style.md` |
| 自动回填 `figure_manifest.json` + `result.json` | `pub_theme.auto_manifest(...)` + `pub_theme.build_result_json(...)`（或 `pub_theme.py build-result` CLI） | `references/chart-selection-and-style.md` |
| 物理独立验图（DPI/碰撞/防误导/多图拼图） | `verify_figure.py --case /input/case.json --output /app/output --contact-sheet --required-dpi 300` | — |

## 硬性红线（绝不可违背）

1. **防误导编码红线**：柱状图绝不截断 0 基线；无序分类不用折线或饼图；严禁静默丢弃或插补缺失值/离群点。
2. **双编码与独立图注**：统一 Okabe-Ito 色盲安全色板 + 形状/线型灰度冗余编码；图注与元数据须完整说明坐标轴单位、样本量 $n$ 与误差线口径（SD / SE / 95% CI）。
3. **同源复跑与零漂移**：最终绘图脚本同步落盘至 `/app/output/`；`verify_figure.py` 独立从磁盘重开源数据复算统计锚点，拦截数值漂移、低 DPI、边缘裁切、文本碰撞及 `case_id` / 合同违规。

## 最短 4 步发表级出图闭环

### Step 1 — 只读剖析数据与 SQLite 多表画像
```bash
python3 /skills/weekly-skill/scripts/data_profiler.py /input/<数据文件> --goal auto --all-tables
```
获取列类型、缺失比例、量纲跨度/对数轴建议、分组样本量与推荐/禁用图型清单。

### Step 2 — 编写可复跑绘图脚本（快捷组合图 + `auto_manifest` 自动回填）
在 `/app/work/make_figures.py`（并同步保存至 `/app/output/make_figures.py`）中自由调用并二次精修：
```python
import sys
sys.path.insert(0, "/skills/weekly-skill/scripts")
import pub_theme

pub_theme.apply_publication_style(columns="single", height_mm=65)
fig, ax = pub_theme.plot_group_distribution(df, group="treatment", value="strength", kind="box")
# 可直接对 fig/ax 自由二次定制（补充注释、标题、参考线等）
saved = pub_theme.save_publication_figure(fig, "/app/output/figure_main", formats=("png", "pdf"), dpi=300)
manifest = pub_theme.auto_manifest(
    fig, df, fields={"group": "treatment", "value": "strength"},
    files=saved, source_path="/input/data.csv",
    error_bars="Median with IQR and raw points",
    caption="Figure 1. Strength across treatment groups (MPa, n=...)."
)
```
> 其他开箱模板：`plot_mean_ci(...)`、`plot_regression_band(...)`、`plot_correlation_heatmap(...)`、`create_multipanel_figure(nrows, ncols)`（GridSpec 自动加粗 `A/B/C/D` 标签）。`auto_manifest` 自动提取精确 `n`、分组统计锚点、坐标轴单位、色板与 DPI，告别 80 行手写 JSON。

### Step 3 — 一键锁定 `case_id` 构建 `/app/output/result.json`
```bash
python3 /skills/weekly-skill/scripts/pub_theme.py build-result \
  --case /input/case.json \
  --output /app/output \
  --script /app/output/make_figures.py
```
自动锁定 `case_id`、对齐 `output_contract` 并拒绝任何 `NaN`/`Infinity`。

### Step 4 — 物理独立验图（DPI / 文本碰撞 / 防误导基线 / 多图拼图）
```bash
python3 /skills/weekly-skill/scripts/verify_figure.py \
  --case /input/case.json \
  --output /app/output \
  --contact-sheet /app/output/figures_contact_sheet.png \
  --required-dpi 300
```
- 独立从磁盘核查 PNG/PDF/SVG：DPI、物理尺寸、外围 2px 无裁切、Type 42 字体、SVG/PDF 文本盒碰撞、柱状图非零基线截断、源数据统计复算及合同完整性；多图时同步输出并排总览拼图 `figures_contact_sheet.png`；
- `errors` 非空则退出码非 0 须立即修复；仅有 `warnings` 时退出码为 0。
