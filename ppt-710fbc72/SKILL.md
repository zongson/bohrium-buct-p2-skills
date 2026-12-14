---
name: academic-ppt-template-adaptation
description: Adapt research papers, study materials, or starting slide decks onto real master/layout-based academic PowerPoint templates with one-shot starter migration, verifiable OOXML inheritance, aspect-ratio-safe figure fitting, contact-sheet visual QA, and independent PDF/PNG render auditing.
---

# 学术 PPT 模板与格式适配（V2 · 早落盘迁移 + 全局拼图 QA + 双级校验）

本 Skill 面向「将论文/研究材料或起始演示稿无损适配到目标母版 `.pptx` 模板，并交付可编辑演示稿、顶层 PDF/PNG 预览、页级证据映射与合规 `result.json`」任务。所有脚本严格离线运行，stdout 输出紧凑 JSON 摘要，并区分 **`errors`（科学/母版硬红线，退出码非 0）** 与 **`warnings`（非致命排版提示，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| 已有 `starting-deck.pptx` 需迁入目标模板 | `inspect_ppt_and_sources.py` → `adapt_deck.py --migrate-from` → 精修 `slide_plan_draft.json` 重跑 | `references/ooxml-adaptation-guide.md` |
| 仅有论文 PDF/材料从零适配目标模板 | `inspect_ppt_and_sources.py`（读取 `recommended_layouts`）→ 编写 `deck_plan.json` → `adapt_deck.py --plan` | `references/ooxml-adaptation-guide.md` |
| 全局版面防重叠/防裁切视觉自查 | `verify_and_render_ppt.py verify --out-dir /app/output` → 查看 `/app/output/slide_contact_sheet.png` | `references/ooxml-adaptation-guide.md` |
| 一键生成合同合规 `/app/output/result.json` | `adapt_deck.py result --case /input/case.json ...` → `verify_and_render_ppt.py validate-result` | — |

## 硬性红线（绝不可违背）

1. **真实母版继承**：必须以目标模板 `.pptx` 为底本使用真实 `slide_master` / `slide_layouts` / 占位符，保留主题字体、主题色、页眉页脚与动态页码，全册所有页面一视同仁。
2. **禁止图表拉伸与数据篡改**：图表严格保持原始纵横比等比缩放（误差 `<= 2%`）；不得编造源材料中不存在的数据或图号。
3. **禁止不可读微字与复读备注**：溢出优先精简文本或拆页，不得压出不可读微缩字号；演讲备注 `notes` 须口语化展开而非原样复制页内正文。
4. **诚实汇报渲染与局限**：严禁伪造 PDF/PNG 渲染通过；无渲染器时如实保留 `limitations`。

## 最短 4 步早落盘闭环（10–18 轮锁定高分底稿）

### Step 1 — 只读解剖模板、起始稿与论文（产出紧凑 `deck_markdown.md` + `recommended_layouts`）
```bash
python3 /skills/weekly-skill/scripts/inspect_ppt_and_sources.py \
  --template /input/<目标模板.pptx> \
  --starter /input/<起始稿.pptx> \
  --pdf /input/<论文.pdf> \
  --assets /app/work/assets \
  --out /app/work/source_inventory.json \
  --deck-md /app/work/deck_markdown.md
```
> 无起始稿或无 PDF 时省略对应参数；直接阅读 `deck_markdown.md`（按 `<!-- Slide N -->` 紧凑呈现原稿内容）与 `source_inventory.json` 中的 `recommended_layouts`（自动映射 `cover`/`section`/`content`/`two_column`/`picture_caption`/`table`/`conclusion`）。

### Step 2 — 早落盘可编辑初稿（二选一）
- **路径 A（有起始稿，一键无损迁移并导出可精修草案）**：
  ```bash
  python3 /skills/weekly-skill/scripts/adapt_deck.py \
    --template /input/<目标模板.pptx> \
    --migrate-from /input/<起始稿.pptx> \
    --out /app/output/presentation.pptx \
    --plan-draft-out /app/work/slide_plan_draft.json \
    --content-map /app/output/content_map.json
  ```
  自动无损迁移标题、要点、合并单元格表格、等比图片与演讲备注到目标模板真实版式，并生成 `slide_plan_draft.json` 供你结合研究主线精修后按路径 B 重跑。
- **路径 B（按规划 JSON 构建或精修重跑，宽容字段别名）**：
  ```bash
  python3 /skills/weekly-skill/scripts/adapt_deck.py \
    --template /input/<目标模板.pptx> \
    --plan /app/work/deck_plan.json \
    --out /app/output/presentation.pptx \
    --content-map /app/output/content_map.json
  ```
  兼容 `layout_index`/`layout_idx`/`layout`、`title`/`heading`、`bullets`/`points`/`items`、`notes`/`speaker_notes`、`images`/`figures`、`table`/`tables`；非致命排版微调自动智能缩放并记入 `warnings` 而非中断。

### Step 3 — 独立 OOXML 验收 + 顶层直出 PDF/PNG 与全局拼图 QA
```bash
python3 /skills/weekly-skill/scripts/verify_and_render_ppt.py verify \
  --template /input/<目标模板.pptx> \
  --deck /app/output/presentation.pptx \
  --content-map /app/output/content_map.json \
  --out-dir /app/output
```
- `presentation.pdf`、逐页 PNG、`verification.json` 与 **1 张带页码网格总览 `/app/output/slide_contact_sheet.png`** 直接输出至 `/app/output/`；
- 只需查看 `slide_contact_sheet.png` 与 `verification.json` 的 `errors`/`warnings`，即可 1 轮定位任何溢出、重叠或风格不一致页面并精修重跑。

### Step 4 — 一键装配并核验 `/app/output/result.json`
```bash
python3 /skills/weekly-skill/scripts/adapt_deck.py result \
  --case /input/case.json \
  --deck /app/output/presentation.pptx \
  --content-map /app/output/content_map.json \
  --verification /app/output/verification.json \
  --out /app/output/result.json

python3 /skills/weekly-skill/scripts/verify_and_render_ppt.py validate-result \
  --case /input/case.json \
  --result /app/output/result.json
```
自动锁定原始 `case_id` 并对齐 `/input/case.json` 的 `output_contract`；若出现 `errors` 必须修复直至通过，`warnings` 可按需优化后诚实记录。

## 异常处理速查

- **模板缺失对应占位符**：脚本自动回退至安全版心并在 `warnings`/`exceptions` 登记，结合 `slide_contact_sheet.png` 目视确认无压盖页脚即可。
- **PDF 含纯矢量插图**：若 XObject 位图未覆盖，直接用 PyMuPDF 高 DPI 渲染对应页面并裁切清晰插图引用。
- **渲染器不可用**：`verification.json` 自动标记 `render_status: "unavailable"` 并写入 `limitations`，如实透传至 `result.json`。
