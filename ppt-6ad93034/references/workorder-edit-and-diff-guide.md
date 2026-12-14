# 学术 PPT 工单编辑、逐页 Diff 与 7 根字段合同参考

## 1. 局部编辑操作清单（`ops.json`）六类动作
- `update_text`：定点更新指定页/形状文本，尽量保留原段落 run 样式，不破坏版式占位符。
- `update_notes`：更新指定页的演讲备注（`notes_slide`）。
- `replace_or_insert_image`：按目标容器严格等比缩放居中换图/插图（纵横比误差 `<= 2%`）。
- `add_slide`：继承目标模板真实 `slide_layout` 与占位符新增页面。
- `delete_slide`：安全清理 `sldIdLst` 与 `RT.SLIDE` 关系，零孤儿 slide XML。
- `reorder_slides`：按工单指定新顺序重排页序，保留各页原内容与备注。

## 2. 非目标页零误伤与逐页 Diff 机制
- `edit_or_build_deck.py --mode edit` 在写入最终 `.pptx` 前会校验所有未列入编辑清单的保护页指纹（含 XML、文本、表格、图片、备注与布局关系），若发生意外连带变更立即中止写入；
- `diff_and_verify_deck.py verify` 独立重开基线 `starting-deck.pptx` 与成品 `presentation.pptx`，输出逐页 `slide_diff.json`，并对 `--allowed-pages` 之外的任何改动（包括原地替换共享媒体文件或仅改动版式关系）一律报 `FAIL`。

## 3. 已确认 `result.json` 7 大根字段
1. `case_id`：与 `/input/case.json` 完全一致；
2. `status`：真实完成状态（如 `completed`/`partial`/`failed`）；
3. `editable_source`：可编辑 `/app/output/presentation.pptx` 路径；
4. `export_artifact`：真实导出 PDF/PNG 路径或结构化记录；
5. `content_map`：页级主张、证据与变更映射（或路径）；
6. `compliance_checks`：母版、Diff、版式与渲染实测核验结论；
7. `exceptions`：如实记录局限、未解决告警与人工复核提示。
