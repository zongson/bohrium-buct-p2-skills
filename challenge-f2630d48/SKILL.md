---
name: scientific-figure-label-fix-bilingual
description: Inspect scientific raster figures with automatic container OCR text-to-bbox detection and red-box overlay preview, execute pixel-preserving label replacement, deletion, bilingual typesetting, or formula rendering via Telea/gradient inpainting and binary-search font fitting, and independently audit non-target pixel fidelity, OCR loopback, side-by-side crop sheets, and Harbor output contracts.
---

# 科研图片文字修正与中英双语排版（G04 V2 · 自动 OCR 定框 + 无缝擦除 + 局部对照拼图）

本 Skill 面向「对已有科研图片（`original.png`）执行定点错字修正、词表转中文/中英双语排版、公式/上下标更新、长标题折行与阈值删除，同时 100% 保持非目标图形与箭线原样不动」的任务。所有脚本严格离线运行，stdout 输出紧凑 JSON 摘要，并区分 **`errors`（硬红线，退出码非 0）** 与 **`warnings`（非致命提示，退出码 0）**。

## 任务快速路由表

| 场景 | 推荐定位与策略 | 详细参考（按需读取） |
|---|---|---|
| 错字修正 / 全图按 `terms.json` 翻中文 / 双语排版 | `inspect_g04_case.py` 自动 OCR 生成 `ocr_boxes.json` + `ocr_overlay.png` → 直接按 `box_id` 或 `match_text` 下达修改 | `references/bilingual-typesetting-and-edit-protocol.md` |
| 渐变或复杂纹理背景下的文字替换/删除 | `patch_figure_labels.py` 自动触发 `cv2.inpaint(TELEA)` 或四边双线性梯度插值擦除，零硬贴片痕迹 | `references/bilingual-typesetting-and-edit-protocol.md` |
| 公式/上下标修正与长标题安全折行 | `action: "formula"`（MathText 透明高分合成）或 `action: "replace"/"bilingual"`（中英混排二分字号自适应，绝不删限定词） | `references/bilingual-typesetting-and-edit-protocol.md` |
| 需图编/生图模型协作的复杂场景 | 读取 `inspect_g04_case.py` 解析的 `environment/resources.yaml` 端点清单，按协议执行后再用 `verify_labels_and_diff.py` 验真 | `references/bilingual-typesetting-and-edit-protocol.md` |

## 硬性红线（绝不可违背）

1. **语言版本铁律**：严格遵守案例要求的目标语言（`en` / `zh` / `bilingual`）；**绝不可仅因用户提示使用中文就把要求保持英文的图稿改译为中文**。
2. **术语与科学限定词铁律**：100% 遵循 `/input/terms.json` 与原文；绝不擅自改译未授权术语，绝不为塞进文本框而删减科学限定词（如 `in vitro`、浓度/温度条件）。
3. **非目标区零误伤**：已声明编辑框外的所有图形、坐标轴、箭线与色块必须保持像素级保真；`verify_labels_and_diff.py` 会掩蔽编辑区做全图差异与 PSNR 核查。
4. **诚实汇报 OCR 与合同**：容器无 OCR 时如实记录 `ocr_loopback: "unavailable"`，绝不伪造 OCR 读回通过。

## 最短 4 步精准闭环

### Step 1 — 自动 OCR 定框 + 红框编号图 + `resources.yaml` 侦测（仅写入 `/app/work/`）
```bash
python3 /skills/weekly-skill/scripts/inspect_g04_case.py \
  --input-dir /input \
  --work-dir /app/work \
  --grid 50 --candidates
```
- 自动按序探测 `rapidocr_onnxruntime` → `easyocr` → `pytesseract` → `tesseract` CLI（无 OCR 时优雅回退连通域候选框）；
- 在 `/app/work/` 生成 **`ocr_boxes.json`**（每条含 `box_id` 如 `"B01"`、`text`、`bbox`、`bg_rgb`、`fg_rgb`、`est_font_px`）与带清晰红框编号的 **`ocr_overlay.png`**，并同步列出 `environment/resources.yaml` 可用生图/图编工具清单；
- 查看 `ocr_overlay.png` 与 `ocr_boxes.json`，**秒级锁定 `box_id` 或 `match_text`，彻底告别盲猜像素坐标**。

### Step 2 — 编写声明式 `/app/work/edits.json` 并执行局部无缝排版
```bash
python3 /skills/weekly-skill/scripts/patch_figure_labels.py \
  --input-dir /input \
  --edits /app/work/edits.json \
  --ocr-boxes /app/work/ocr_boxes.json \
  --output-dir /app/output \
  --manifest /app/work/edit_manifest.json
```
- 支持三路目标定位：**`box_id`**（如 `"B01"`，支持可选 `pad_px`）、**`match_text`**（按文字自动查框）与显式 **`bbox`**；
- 宽容兼容常见字段别名（`op`/`action`/`type`、`text`/`new_text`/`target_text`、`old`/`old_text`/`match_text`、`font_size`/`font_pt`、`box`/`bbox`/`rect`、`color`/`fg_color`）；
- 支持 `replace`、`delete`、`bilingual`、`formula` 四类动作：渐变背景自动采用 Telea / 四边双线性梯度修复，长中英混排自动按标点防行首规则断行并二分查找最大不越界字号；非致命微调记入 `warnings` 而不中断。

### Step 3 — 独立像素保真 + OCR 回环 + 三联放大对照拼图验收
```bash
python3 /skills/weekly-skill/scripts/verify_labels_and_diff.py \
  --input-dir /input \
  --edits /app/work/edits.json \
  --ocr-boxes /app/work/ocr_boxes.json \
  --output-dir /app/output \
  --manifest /app/work/edit_manifest.json \
  --crops-sheet-out /app/work/diff_crops_sheet.png \
  --buffer 1
```
- 独立核验非目标区像素改动占比与 PSNR、OCR 回环读回（确认旧错字消失且新文字可读）、`terms.json` 词表与语言版本合规，并产出 `/app/output/labels_check.json`；
- 查看 **`/app/work/diff_crops_sheet.png`**（每处编辑的 `[Original | Edited | AbsDiff]` 三联放大拼图），1 眼确认无残留噪点、无补丁色块、无字形截断；若有 `errors` 立即修正 `edits.json` 重跑直至通过。

### Step 4 — 锁定 `case_id` 装配并复核 `/app/output/result.json`
`patch_figure_labels.py` 默认已同步写出 `/app/output/result.json`；若仅需单独按合同重装 `result.json` 可调用：
```bash
python3 /skills/weekly-skill/scripts/patch_figure_labels.py result \
  --input-dir /input \
  --edits /app/work/edits.json \
  --output-dir /app/output \
  --manifest /app/work/edit_manifest.json
```
再复跑 Step 3 确认 `errors: []` 且退出码为 `0`。
