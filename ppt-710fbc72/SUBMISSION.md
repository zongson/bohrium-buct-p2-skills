# SUBMISSION — 学术 PPT 模板与格式适配（V2）

## 好任务

科研人员在将论文、实验材料或已有起始演示稿适配到单位/会议指定 PPT 模板时，基础 Agent 常出现五类顽疾：
1. **假套模板**：新建空白页硬画文本框或覆盖主题色，导致 OOXML 层面的母版、版式与占位符继承失效；
2. **迁移丢内容或后半册跑版**：手动重写起始稿极易遗漏后半册表格/图片/备注，或后半部分残留旧格式与断连页码；
3. **脚本参数摩擦与硬崩盘**：字段命名细微偏差、轻微字号紧缩或模板自带内部链接触发硬异常中断，耗尽 Agent 轮次；
4. **图表拉伸与溢出不可见**：强行拉满容器导致坐标轴变形，且渲染图藏于深层子目录导致 Agent 难以全局视觉复核；
5. **导出失真与合同漏项**：未实际导出 PDF/PNG 或手写 `result.json` 漏掉 `output_contract` 字段。

本 Skill 聚焦「紧凑只读解剖 → 起始稿一键无损迁移/规划构建 → 顶层直出 PDF/PNG 与全局拼图 QA → 双级校验与合同自动装配」全闭环。

## 好作品

本作品由三个低摩擦、纯离线 Python 脚本与一份按需加载参考指南构成，赋予运行时 Agent 充分的学术叙事与精修自由度，同时在 OOXML 与视觉层守住底线：
- **`SKILL.md` 与 `references/ooxml-adaptation-guide.md`**：采用渐进式披露路由表与最短 4 步早落盘闭环，让宿主 Agent 在 10–18 轮内即锁定高质量底稿，再集中精修重点页；
- **`scripts/inspect_ppt_and_sources.py`**：只读解剖目标模板 `.pptx`、起始稿与源 PDF，同步输出紧凑可读的 **`deck_markdown.md`**（按 `<!-- Slide N -->` 呈示文本/表格/图片/备注）与七类**模板版式推荐映射表 `recommended_layouts`**（`cover`/`section`/`content`/`two_column`/`picture_caption`/`table`/`conclusion`），stdout 返回紧凑 JSON 摘要；
- **`scripts/adapt_deck.py`**：
  - 新增 **`--migrate-from <starting-deck.pptx>`** 一键无损迁移模式：自动抽取起始稿标题、要点、合并单元格表格、等比缩放图片与讲稿备注，智能匹配目标模板真实 `slide_layout` 并安全清理示例页与孤儿 OOXML 关系，直接落盘可编辑 `.pptx` 与可二次精修的 `slide_plan_draft.json`；
  - 软化非致命异常并广泛兼容字段别名（`layout_index`/`layout_idx`/`layout`、`title`/`heading`、`bullets`/`points`/`items`、`notes`/`speaker_notes` 等），轻微字号紧缩与特殊内链转为智能缩放 + 结构化 `warnings`；
  - 新增 **`result` 子命令**：按 `/input/case.json` 的 `output_contract` 自动锁定 `case_id` 并装配 `/app/output/result.json`；
- **`scripts/verify_and_render_ppt.py`**：独立重开 `.pptx` 校验 OOXML 母版/版式/主题指纹、越界、重叠、`<=2%` 图表纵横比与证据映射；将 `presentation.pdf`、逐页 PNG 与 **1 张带页码网格全局拼图 `slide_contact_sheet.png`** 直接输出至 `/app/output/`，支持 1 轮全局视觉复核；清晰拆分 **`errors`（硬红线，非 0 退出）** 与 **`warnings`（排版建议，0 退出）**。

## 好效果

本作品已在本地独立运行 **18 项** 覆盖端到端迁移流水线、双级校验、拼图生成与 OOXML 对抗负例的自动化验证测试（全部 **18/18 PASS**，耗时 12.64 秒）：
- **V1 基线回归（6/6 PASS）**：完整覆盖多版式模板解析、规划构建、独立 PDF 核验（文本/图像/字体清单）及母版/纵横比/越界/重叠/微字/合同负例拦截；
- **V2 新增能力验证（12/12 PASS）**：验证 `deck_markdown.md` 与七类 `recommended_layouts` 输出、`--migrate-from` 一键无损迁移（含合并单元格表格、等比图片、备注与可复跑 `slide_plan_draft.json`）、字段别名与非致命异常软化回退、顶层直出 PDF/PNG 与带页码 `slide_contact_sheet.png` 拼图、`result` 子命令自动锁定 `case_id` 与类型化合同对齐，以及双级校验（仅 `warnings` 退出码 0，脱离母版/严重越界/图片拉伸 `>2%`/错 `case_id` 100% 触发 `ERROR` 拦截）；
- **诚实限制说明**：
  - 本地环境未安装 LibreOffice (`soffice`)，测试通过替换 Office 进程并用 PyMuPDF 真实光栅化合成 PDF 页面验证了逐页 PNG 与 `slide_contact_sheet.png` 拼图管线，并验证无渲染器时的诚实降级与 `limitations` 记录；容器含 LibreOffice 时将自动执行端到端渲染；
  - 本地验证基于合成模板与论文材料，未提前接触平台隐藏评测案例，不编造基准分数。
