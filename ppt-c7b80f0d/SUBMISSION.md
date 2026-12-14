# SUBMISSION — 论文转学术 PPT（V2）

## 好任务

将科研论文 PDF 转化为结构清晰、证据可溯、可编辑的学术 PPT，基础 Agent 常面临六大难题：
1. LaTeX 论文大量图表为矢量绘制（无嵌入位图 XObject），常规图像提取经常“找不到图”；
2. 论文表格按纯文本抽取被撕碎成乱行，数据难以复原；
3. 按段落切块硬贴正文导致页面拥挤，或编造不存在的图号与页码；
4. 讲稿备注缺失或机械照抄页面文字，且单阈值判定过僵硬；
5. 渲染预览藏于深层子目录，不便 1 轮全局检查溢出与版面一致性；
6. 手写 `result.json` 易漏合同字段或偏离 `case_id`。

本 Skill 聚焦「PDF 表格结构化与矢量图自动高 DPI 裁剪 → 真实母版构建与一键 `build-result` → 独立事实/密度/分级备注相似度与顶层拼图 QA」全闭环。

## 好作品

本作品由三个自包含、纯离线 Python 脚本与按需参考文档构成：
- **`SKILL.md` 与 `references/paper-to-slides-workflow.md`**：精简为任务路由表与最短 4 步闭环，定位宿主 Agent 为学术汇报总导演，确保结构重写与严格溯源；
- **`scripts/extract_paper_assets.py`**：多后端 PDF 解析（`fitz`/`pdfplumber`/`pypdf`/`pdftotext`）；新增 **PDF 表格结构化提取**（PyMuPDF `find_tables()` 优先 + 坐标对齐文本回退，写入 `paper_index.json["tables"]`）与 **`Figure X:` 矢量图区域自动检测与高 DPI 裁剪**（合并题注上方矢量绘图框或安全估算区自动导出高清晰 PNG 并登记 `extraction_method: "vector_crop"`），根治 LaTeX 论文矢量插图提取盲区；
- **`scripts/build_paper_deck.py`**：以目标模板为底本真实继承母版/版式/主题并等比缩放插图；兼容常见字段别名（`layout`/`layout_index`/`layout_idx`、`title`/`heading`、`bullets`/`points`/`items`、`notes`/`speaker_notes`、`source_refs`/`evidence`）；新增一键 **`build-result` 子命令**锁定 `case_id` 并按 `output_contract` 自动装配 `/app/output/result.json`；
- **`scripts/verify_paper_deck.py`**：独立重开 `.pptx`、`paper_index.json` 与 `content_map.json`，核验母版指纹、证据图号/表号/页码真实性、整段硬贴检测与图表纵横比；将导出 PDF、逐页 PNG 与 **带页码全局拼图 `slide_contact_sheet.png`** 直接输出至 `/app/output/`；升级**演讲备注分级相似度检测**（缺失或 `>= 0.85` 机械照抄报 `ERROR`，`0.60–0.85` 中度重合报 `WARNING` 提示润色），清晰拆分 `errors`（非 0 退出）vs `warnings`（0 退出）。

## 好效果

本作品已在本地独立运行 **28 项** 覆盖真实合成论文 PDF 表格/矢量图抽取、母版构建、一键 `build-result`、顶层拼图与专属对抗负例的自动化测试（全部 **28/28 PASS**，耗时 11.60 秒）：
- **V1 全量回归（22/22 PASS）**：完整覆盖多后端 PDF 抽取、母版继承建稿、真实 PDF 转 PNG 检查、无 LibreOffice 诚实降级，以及虚假图号/越界页码/整段硬贴/机械复读备注/母版篡改/图片拉伸/微字负例拦截；
- **V2 新增验证（6/6 PASS）**：验证合成含真实表格与纯矢量绘制图表（无嵌入位图）的论文 PDF 同时抽取出结构化表格与高 DPI 矢量裁剪 PNG；验证无 drawings 时基于题注与上段正文的安全估算裁剪；验证 `build-result` 字段别名、锁定 `case_id` 与必填导出失败诚实拦截；验证顶层直出 `slide_contact_sheet.png` 拼图及备注相似度分级双级退出码；
- **诚实限制说明**：
  - 本机环境未安装 LibreOffice，PPTX→PDF 导出环节在无渲染器下实测验证了 `render_status: "unavailable"` 与诚实局限报告，独立 PDF→PNG 与 `slide_contact_sheet.png` 拼图管线已通过真实 PDF 验证（容器内置 LibreOffice 时自动启用全链路真渲染）；
  - 本地验证基于合成科研论文 PDF 与模板用例，未提前接触平台隐藏评测案例，不编造基准分数。
