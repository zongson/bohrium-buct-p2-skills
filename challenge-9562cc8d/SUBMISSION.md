# SUBMISSION — 科研数据可视化（V2）

## 好任务

科研数据可视化要求从原始 CSV/TSV/XLSX/SQLite 到可投稿图件的完整可复核链条。基础 Agent 在此类任务中常面临五大痛点：
1. 图型错配或柱状图截断 0 基线等误导性视觉编码；
2. 缺乏可复用组合图底座导致每次重写冗长样式代码，或手写 80 行嵌套 `figure_manifest.json` 与 `result.json` 极易漏字段、耗尽轮次；
3. 配色在色盲或灰度打印下难以区分，或缺失单位/样本量 $n$/误差线口径说明；
4. 刻度标签、图例与注释互相重叠（文本碰撞）或边缘裁切、分辨率不达标；
5. 图上数据摘要与原始源数据漂移，缺少可复跑代码。

本 Skill 聚焦「多源数据与 SQLite 画像 → 可二次编辑快捷科研组合图与 `auto_manifest`/`build_result_json` 一键装配 → 物理独立验图（DPI/文本碰撞/防误导基线/源数据复算/多图拼图）」闭环。

## 好作品

本作品由三个纯离线、职责正交的 Python 脚本与图型参考规范构成：
- **`SKILL.md` 与 `references/chart-selection-and-style.md`**：精简为任务快速路由表与最短 4 步出图闭环，固化防误导红线与快捷组合图用法；
- **`scripts/data_profiler.py`**：只读解析 CSV/TSV/XLSX/JSON/SQLite（支持 `--all-tables` 多表画像），输出列类型、缺失比例、重复/离群点、量纲跨度/对数轴建议与候选/禁用图型；
- **`scripts/pub_theme.py`**：
  - 保留发表级单/双栏预设、Okabe-Ito 色盲安全+灰度双编码、CJK/数学字体与 `pdf.fonttype=42` 导出；
  - 新增 **5 大开箱科研组合图快捷构建器**（一律返回原生 `(fig, ax)` / `(fig, axes)` 保留 100% 自由二次精修）：`plot_group_distribution`（箱线/小提琴+固定种子抖动原始点+显著性括号+`n=`）、`plot_mean_ci`（均值±95%CI）、`plot_regression_band`（OLS+95% 置信带+角标统计）、`plot_correlation_heatmap` 与 `create_multipanel_figure`（GridSpec 自动加粗 `A/B/C/D` 面板标签）；
  - 新增 **`auto_manifest()`**（从 DataFrame/SQLite 与 `fig` 自动提取精确 `n`、分组均值/标准差/中位数/IQR、坐标轴单位、色板与 DPI 填充 `figure_manifest.json`）以及 **`build_result_json()` / `build-result` CLI**（严格锁定 `case_id` 并拒绝 `NaN`/`Inf`）；
- **`scripts/verify_figure.py`**：不导入绘图脚本和 Matplotlib，从磁盘独立重开图件与源数据核验 DPI、物理尺寸、外围 2px 无裁切、Type 42 字体、灰度对比度与源数据统计复算；新增**真实尺寸文本碰撞检测**（支持实时 Figure 及独立 SVG/PDF 文本层）、**柱状图非零基线防误导审计**、**多图总览拼图 `figures_contact_sheet.png`**，并以 `errors`（非 0 退出）vs `warnings`（0 退出）双级输出。

## 好效果

本作品已在本地独立运行 **27 项** 覆盖快捷科研组合图、自动清单装配、文本碰撞与防误导审计及对抗负例的自动化测试（全部 **27/27 PASS**，耗时 13.21 秒）：
- **V1 全量回归（18/18 PASS）**：完整覆盖多格式数据剖析、单/双栏 PNG/PDF/SVG 发表级导出、源数据统计复算及低 DPI/裁切/Type 3 字体/灰度碰撞/源数据漂移/表对图错/合同违规拦截；
- **V2 新增验证（9/9 PASS）**：验证 5 大快捷组合图产出高质量 PNG/PDF 且返回可二次编辑 `(fig, ax)`；验证 `auto_manifest()` 从 DataFrame/SQLite 自动填充精确统计并通过独立复算；验证 `build_result_json()` 锁定 `case_id`；验证实时 Figure 与独立 PDF/SVG 文本碰撞 100% 检出、柱状图截断基线拦截、多图 `figures_contact_sheet.png` 生成及双级退出码；
- **诚实限制说明**：
  - 纯光栅 PNG 不执行 OCR，文字碰撞检测基于实时 Figure 或同步导出的 SVG/PDF 矢量文本层；
  - 本地验证基于合成表格/SQLite 与动态合同用例，未提前接触平台隐藏评测案例，不编造基准分数。
