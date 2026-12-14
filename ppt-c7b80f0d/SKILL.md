---
name: research-paper-to-academic-ppt
description: Parse actual research paper PDFs with structured table extraction and automatic Figure-caption vector region high-DPI cropping, build master-inheriting editable academic PPTX slides with field aliases and one-shot contract-locked result.json assembly, and independently verify evidence fidelity, graduated speaker-notes deduplication, top-level PDF/PNG export with contact-sheet visual QA, and dual-tier checks.
---

# 论文转学术 PPT（V2 · 表格结构化 + 矢量图自动裁剪 + 全局拼图 QA）

本 Skill 面向「从真实论文 PDF（无预提取层）与目标母版 `.pptx` 出发，提炼科研汇报主线、提取论文图表与表格、构建真实母版可编辑幻灯片与口语化分离讲稿，并交付顶层 PDF/PNG 预览与合规 `result.json`」任务。脚本严格离线运行，stdout 输出紧凑 JSON 摘要，区分 **`errors`（硬红线，退出码非 0）** 与 **`warnings`（润色建议，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| 抽取论文全文、结构化表格与自动高 DPI 矢量图裁剪 | `extract_paper_assets.py --template ... --pdf ... --out /app/work/paper_index.json` | `references/paper-to-slides-workflow.md` |
| 真实母版生成可编辑 PPTX + 页级证据映射 | `build_paper_deck.py --template ... --plan /app/work/slide_plan.json --out /app/output/presentation.pptx` | `references/paper-to-slides-workflow.md` |
| 一键构建并校验含 PDF/拼图/证据映射的 `result.json` | `build_paper_deck.py build-result --case /input/case.json --template ... --plan ... --paper-index ... --outdir /app/output` | `references/paper-to-slides-workflow.md` |
| 独立核验事实/密度/备注/OOXML + 顶层直出拼图 | `verify_paper_deck.py verify --template ... --deck ... --content-map ... --paper-index ... --outdir /app/output` | — |

## 硬性红线（绝不可违背）

1. **真实溯源零编造**：每页必须绑定真实存在的论文页码、章节、图号或表号（`source_refs`）；严禁编造不存在的图号（如虚构 Figure 9）或篡改数值与单位。
2. **结构重写与讲稿实质分离**：一页一个主张、提纲短语控密度，绝不整段硬贴论文正文；演讲备注 `notes` 须口语化补充过渡与阐释，严禁缺失或机械照抄页面正文（高度重合 `>= 0.85` 触发硬拦截）。
3. **真实母版与等比图表**：以目标模板为底本真实继承 `slide_master` / `slide_layouts`，图表严格等比缩放（误差 `<= 2%`），严禁压出不可读微字。

## 最短 4 步论文转 PPT 闭环

### Step 1 — 真实论文抽取（含结构化表格 + `Figure X:` 矢量图自动高 DPI 裁剪）
```bash
python3 /skills/weekly-skill/scripts/extract_paper_assets.py \
  --template /input/<目标模板.pptx> \
  --pdf /input/<论文.pdf> \
  --assets /app/work/paper_assets \
  --out /app/work/paper_index.json
```
- 多后端回退解析 PDF（`fitz` → `pdfplumber` → `pypdf` → `pdftotext`）；
- 自动使用 `find_tables()`（无则坐标对齐回退）将论文表格结构化写入 `paper_index.json["tables"]`；
- 遇到 LaTeX 纯矢量插图无嵌入 XObject 位图时，自动检测 `Figure X:` / `Fig. X` / `图 X` 题注上方矢量绘图区按高 DPI 裁剪导出 PNG（标注 `extraction_method: "vector_crop"`），也支持 `--crop PAGE:X0,Y0,X1,Y1` 精细补充裁剪。

### Step 2 — 策划 `slide_plan.json` 并一键生成 PPTX 与 `result.json`
编写 `/app/work/slide_plan.json`（兼容 `layout`/`layout_index`/`layout_idx`、`title`/`heading`、`bullets`/`points`/`items`、`notes`/`speaker_notes`、`source_refs`/`evidence` 别名）：
- **方式 A（仅建稿）**：
  ```bash
  python3 /skills/weekly-skill/scripts/build_paper_deck.py \
    --template /input/<目标模板.pptx> \
    --plan /app/work/slide_plan.json \
    --out /app/output/presentation.pptx \
    --content-map /app/output/content_map.json
  ```
- **方式 B（一键建稿 + 顶层渲染拼图 + 锁定 `case_id` 装配 `result.json`）**：
  ```bash
  python3 /skills/weekly-skill/scripts/build_paper_deck.py build-result \
    --case /input/case.json \
    --template /input/<目标模板.pptx> \
    --plan /app/work/slide_plan.json \
    --paper-index /app/work/paper_index.json \
    --outdir /app/output
  ```

### Step 3 — 独立核验 + 顶层直出 PDF/PNG 与全局拼图 QA
```bash
python3 /skills/weekly-skill/scripts/verify_paper_deck.py verify \
  --template /input/<目标模板.pptx> \
  --deck /app/output/presentation.pptx \
  --content-map /app/output/content_map.json \
  --paper-index /app/work/paper_index.json \
  --outdir /app/output
```
- 直接在 `/app/output/` 输出 `presentation.pdf`、逐页 PNG、`verification.json` 与 **带页码全局拼图 `/app/output/slide_contact_sheet.png`**；
- 演讲备注分级检测：缺失或高度机械照抄正文（`>= 0.85`）记为 `ERROR` 拦截，中度重合（`0.60–0.85`）记为 `WARNING` 提示润色而不粗暴中断；无 LibreOffice 时诚实记录 `render_status: "unavailable"`。

### Step 4 — 复核合同 `/app/output/result.json`
```bash
python3 /skills/weekly-skill/scripts/verify_paper_deck.py validate-result \
  --case /input/case.json \
  --result /app/output/result.json
```
确认 `errors: []` 且退出码为 `0` 后交付。
