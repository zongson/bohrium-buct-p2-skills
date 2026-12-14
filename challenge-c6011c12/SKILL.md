---
name: scientific-figure-series-style-unification
description: Inspect, unify, and independently audit series of scientific SVG/raster figures with tolerant style/asset/term alias parsing, multi-attribute SVG group matching, side-by-side series comparison contact sheets, quantitative cross-figure consistency metrics, contract-locked result.json assembly, and image-generation style-lock guidance.
---

# 科研系列图素材复用与风格统一（G01 V2 · 双轨统一 + 宽容匹配 + 并排一致性拼图）

本 Skill 面向「多张关联科研插图（及后续新增/替换图稿）统一视觉风格、复用外部 SVG 素材与校准科学术语，同时 100% 保留原有科学节点、拓扑连线与布局方向」的任务。所有脚本严格离线运行，stdout 输出紧凑 JSON 摘要，区分 **`errors`（硬红线，退出码非 0）** 与 **`warnings`（非致命提示，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| SVG 系列图风格统一 + 外部素材自包含复用 + 术语校准 | `inspect_series.py` → `unify_svg_series.py` → `render_and_audit_series.py --comparison-sheet-out` | `references/style-lock-and-imagegen-protocol.md` |
| 新增/替换第 $N+1$ 张图沿用既有风格与素材库 | 传入已导出的 `--style unified_style.json --assets-map reusable_assets_map.json` 重跑 `unify_svg_series.py` | `references/style-lock-and-imagegen-protocol.md` |
| 位图输入或需调用容器生图/图编模型 | 读取 `inspect_series.py` 解析的 `environment/resources.yaml` 端点 + `unify_svg_series.py` 生成的 `style_lock_prompt` | `references/style-lock-and-imagegen-protocol.md` |
| 单独按合同装配 `/app/output/result.json` | `render_and_audit_series.py build-result /input /app/output --case /input/case.json` | — |

## 硬性红线（绝不可违背）

1. **科学内容与拓扑守恒**：绝不丢失原图文本节点、图形对象数、连线关系或翻转主轴布局方向；严格按 `terms.csv` 校准术语，绝不删减科学限定词。
2. **素材自包含零断链**：外部 SVG 图标必须内嵌自包含，绝不残留失效外部链接；跨图配色、字体、描边及隐藏 CSS 零离群。
3. **双轨诚实边界**：纯位图输入不得将原图冒充为已统一成品；无可用光栅化器时诚实记录 `limitations`，合同强制要求 PNG 时不得跳过。

## 最短 3 步统一与审计闭环

### Step 1 — 只读勘察系列差异与 `environment/resources.yaml` 生图工具
```bash
python3 /skills/weekly-skill/scripts/inspect_series.py /input --case /input/case.json
```
自动解析系列图、`style.json`、`assets_map.json`、`terms.csv` 及 `environment/resources.yaml` 可用生图/图编工具，输出跨图色板/字体/描边/拓扑差异矩阵。

### Step 2 — 宽容解析并执行风格统一、素材复用与配置导出
```bash
python3 /skills/weekly-skill/scripts/unify_svg_series.py /input /app/output --case /input/case.json
```
- 宽容兼容常见配置别名（`colors`/`palette`/`color_scheme`、`font`/`font_family`/`fontFamily`、`stroke_width`/`line_width`、`assets_map` 字典或列表形态）与多属性 `<g>` 匹配（`id`、`data-name`、`inkscape:label`、`class`）；
- 输出统一后的系列 SVG、可选 PNG 预览、可持续复用的 `unified_style.json`、`reusable_assets_map.json`、`style_lock_prompt` 及锁定 `case_id` 的 `/app/output/result.json`。

### Step 3 — 独立审计 + 等高并排系列总览拼图 + 量化一致性指标
```bash
python3 /skills/weekly-skill/scripts/render_and_audit_series.py /input /app/output \
  --case /input/case.json \
  --comparison-sheet-out /app/work/series_comparison_sheet.png
```
- 独立重开原系列与成品，计算跨图色板重合度（`palette_overlap_ratio`）、字号/线宽方差、对象守恒率与术语命中率，并输出等高并排总览拼图 **`series_comparison_sheet.png`** 供 1 轮目视确认全局一致性；
- 如需单独重建合同 `result.json`，执行 `render_and_audit_series.py build-result /input /app/output --case /input/case.json`；
- `errors` 非空则退出码非 0 须修复；仅含 `warnings` 时退出码为 0。
