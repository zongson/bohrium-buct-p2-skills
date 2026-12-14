# OOXML 母版继承与学术 PPT 格式适配参考

## 1. 真实母版/版式继承要点

1. **以目标模板 `.pptx` 为底本**：
   - `adapt_deck.py` 直接打开目标模板，清理示例页及其 `custShowLst`/`sectionLst`/`sldIdLst` 与 `RT.SLIDE` 关系，完整保留原模板的 `slide_masters`、`slide_layouts`、主题色（`clrScheme`）与主题字体（`fontScheme`）。
   - 独立验收器 `verify_and_render_ppt.py` 会对母版、版式及关联资源做 XML C14N 指纹比对，任何破坏母版或脱离版式继承的修改都会被立刻拦截。
2. **占位符优先 + 安全回退记录**：
   - 优先使用版式真实占位符（`TITLE`/`SUBTITLE`/`BODY`/`OBJECT`/`PICTURE`/`TABLE`），图片与表格通过 `<p:ph>` 绑定保留版式层级；
   - 若某页目标版式缺失对应占位符，自动按安全版心回退并在 `content_map.json` 的 `exceptions` 字段中如实记账（`no_placeholder`/`safe_area_fallback`）。
3. **图表等比缩放与可读性保护**：
   - 所有图片严格按原始像素纵横比缩放并居中落入容器框（`fit_image`），验收阈值纵横比误差 `<= 2%`，禁止拉伸变形或静默裁剪；
   - 文本正文默认最小可读字号 `12pt`（页脚 `>= 10pt`），禁止启用 `normAutofit` 静默压成不可读微字；当 `estimate()` 预估高度超出文本框时返回 `text_overflow` 告警与建议动作，由 Agent 精简要点或拆分跨页。

## 2. 声明式规划 `deck_plan.json` 示例结构

```json
{
  "sources": ["/input/paper.pdf", "/input/target-template.pptx"],
  "footer": "BUCT Research Seminar",
  "page_numbers": true,
  "omit_footer_pages": [1],
  "changes": ["Adapted source paper into target institutional template"],
  "slides": [
    {
      "master_index": 0,
      "layout_index": 0,
      "claim": "Title slide introducing study scope",
      "title": "Study Title",
      "subtitle": "Author Group | Venue",
      "notes": "Introduce motivation and key takeaway in 45 seconds.",
      "evidence": {"source": "paper.pdf", "pages": [1], "section": "Title & Abstract"}
    },
    {
      "master_index": 0,
      "layout_index": 1,
      "claim": "Primary performance improvement on benchmark",
      "title": "Key Experimental Results",
      "bullets": [
        {"text": "Primary metric improved by 14.2% (n=120)", "level": 0},
        {"text": "Consistent across all 3 evaluation splits", "level": 1}
      ],
      "images": [
        {"path": "/app/work/assets/fig2.png", "reference": "Figure 2 (p. 4)", "alt": "Figure 2 bar chart"}
      ],
      "notes": "Walk through Figure 2 from baseline on the left to proposed method on the right; emphasize error bar definition.",
      "evidence": {"source": "paper.pdf", "pages": [4], "figures": ["Figure 2"], "tables": ["Table 1"]}
    }
  ]
}
```

## 3. 独立渲染与合同校验说明

- `verify_and_render_ppt.py verify` 返回 `status: passed | partial | failed`：
  - 若容器安装有 LibreOffice (`soffice`) 与 PyMuPDF/`pdftoppm`/`pdffonts`，自动导出真实 PDF 与逐页 PNG，检查页数、文字丢失、图片计数、空白页、边缘 2px 接触与可能字体替换；
  - 若环境缺少 LibreOffice 或 `pdffonts`，诚实写入 `limitations` 并返回 `partial`，绝不伪报已渲染通过。
- `verify_and_render_ppt.py validate-result` 依据 `/input/case.json` 的 `output_contract` 动态校验 `case_id`、必填字段、产物文件非空与格式有效（PPTX/PDF/PNG/JSON）。
