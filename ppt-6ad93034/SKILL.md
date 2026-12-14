---
name: academic-ppt-generation-and-editing
description: Inspect academic slide workorders, materials, target templates, and starting decks; execute master-inheriting generation or non-target-preserving localized editing using shape_id, (page+match_text), or (page+role) targeting with field aliases, side-by-side before/after contact-sheet visual QA, one-shot 7-root-field result.json assembly, and dual-tier independent verification.
---

# 学术 PPT 生成与编辑（V2 · 语义定位减阻 + 前后对照拼图 + 7 根字段一键构建）

本 Skill 面向「依据 `case.json`、`material.json`、`artifacts/slide-workorder.json`、`target-template.pptx` 与可选 `starting-deck.pptx`，执行全新母版生成或起始演示稿局部无损编辑」任务。所有脚本严格离线运行，stdout 输出紧凑 JSON 摘要，并区分 **`errors`（硬红线，退出码非 0）** 与 **`warnings`（非致命诊断建议，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐入口 | 详细参考（按需读取） |
|---|---|---|
| 局部编辑已有 `starting-deck.pptx`（保非目标页零误伤） | `inspect_workorder_and_deck.py` → `edit_or_build_deck.py --mode edit`（支持 `match_text`/`role`/`shape_id`） | `references/workorder-edit-and-diff-guide.md` |
| 从 `target-template.pptx` 全新生成演示稿 | `inspect_workorder_and_deck.py` → `edit_or_build_deck.py --mode generate --plan ...` | `references/workorder-edit-and-diff-guide.md` |
| 独立逐页 Diff + 前后并排对照拼图 QA | `diff_and_verify_deck.py verify --outdir /app/output` → 查看 `/app/output/diff_contact_sheet.png` | `references/workorder-edit-and-diff-guide.md` |
| 一键装配 7 大根字段 `/app/output/result.json` | `edit_or_build_deck.py build-result --case /input/case.json ...` → `diff_and_verify_deck.py validate-result` | — |

## 硬性红线（绝不可违背）

1. **非目标保护页零误伤**：编辑模式下严禁触碰 `--allowed-pages` 之外保护页的任何 XML、关系文件（`.rels`）、共享媒体资源、版式或演讲备注（写前保护与独立 Diff 双重阻断）。
2. **真实母版与源真值保真**：生成/增页必须继承目标模板真实 `slide_master` / `slide_layouts`；所有实验数字、单位、图号与科学限定词严格忠实于 `material.json`，图表严格等比缩放（误差 `<= 2%`）。
3. **7 大根字段完整契约**：`/app/output/result.json` 必须锁定 `/input/case.json` 的 `case_id` 并完整包含 `case_id`, `status`, `editable_source`, `export_artifact`, `content_map`, `compliance_checks`, `exceptions` 及动态合同字段。

## 最短 4 步低摩擦闭环

### Step 1 — 只读解剖工单、素材、模板与起始演示稿
```bash
python3 /skills/weekly-skill/scripts/inspect_workorder_and_deck.py \
  --input-dir /input \
  --out /app/work/workorder_inventory.json
```
读取模式（`edit` / `generate`）、目标总页数、模板版式占位符及起始稿逐页内容指纹。

### Step 2 — 执行局部编辑或全新生成（支持语义多路定位与字段别名）
- **局部编辑模式（`--mode edit`）**：
  ```bash
  python3 /skills/weekly-skill/scripts/edit_or_build_deck.py \
    --mode edit \
    --input-dir /input \
    --ops /app/work/ops.json \
    --allowed-pages <允许修改页号...> \
    --out /app/output/presentation.pptx \
    --content-map /app/output/content_map.json
  ```
  - 支持三路目标定位：**`(page + match_text)`**（按文字自动定位文本框或表格单元格）、**`(page + role)`**（`title`/`body`/`notes`/`table`/`image`）及原有 `shape_id`/`shape_name`；
  - 宽容兼容常见别名（`slide`/`page`/`slide_index`、`op`/`action`/`type`、`old`/`old_text`/`find`/`match_text`、`new`/`new_text`/`replace`/`text`、`notes`/`speaker_notes`、`layout`/`layout_index`/`layout_idx`、`bullets`/`points`/`items`）；
  - 非致命偏差（如轻度字号微调或单条非关键目标未命中）记入结构化 `warnings` 并给出该页可用 shape 候选诊断，不炸断工作流。
- **全新生成模式（`--mode generate`）**：将 `--ops` 替换为 `--plan /app/work/deck_plan.json`。

### Step 3 — 独立逐页 Diff、顶层直出 PDF/PNG 与前后对照拼图验收
```bash
python3 /skills/weekly-skill/scripts/diff_and_verify_deck.py verify \
  --input-dir /input \
  --deck /app/output/presentation.pptx \
  --allowed-pages <允许修改页号...> \
  --expected-pages <工单目标总页数> \
  --content-map /app/output/content_map.json \
  --outdir /app/output
```
- 直接在 `/app/output/` 输出 `presentation.pdf`、逐页 PNG、`slide_diff.json` 及 **修改前后并排对照拼图 `/app/output/diff_contact_sheet.png`**（每处修改页 `[Before | After]` 左右对照）；
- `errors` 非空（非目标页篡改、脱离母版、图片拉伸 `>2%`、严重越界）则退出码非 0 须立即修复；仅有 `warnings` 时退出码为 0。

### Step 4 — 一键装配并核验 7 根字段 `/app/output/result.json`
```bash
python3 /skills/weekly-skill/scripts/edit_or_build_deck.py build-result \
  --case /input/case.json \
  --outdir /app/output \
  --deck /app/output/presentation.pptx \
  --content-map /app/output/content_map.json \
  --diff /app/output/slide_diff.json \
  --out /app/output/result.json

python3 /skills/weekly-skill/scripts/diff_and_verify_deck.py validate-result \
  --case /input/case.json \
  --result /app/output/result.json
```
自动锁定 `case_id` 并嵌入修改前后 diff 摘要与非目标页冻结结果。
