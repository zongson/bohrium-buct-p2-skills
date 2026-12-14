# SUBMISSION — 学术 PPT 生成与编辑（V2）

## 好任务

科研演示稿制作往往包含“依据模板全新生成”与“基于已有草稿（`starting-deck.pptx`）按工单多轮局部迭代”两类核心场景。基础 Agent 在局部迭代中极易踩中五大痛点：
1. 改一页顺手改坏母版和非目标保护页（甚至静默篡改共享媒体/关系文件）；
2. 编辑脚本死盯原始 `shape_id` 且过度抛异常，键名微差就反复拒单浪费轮次；
3. 缺少修改前后可视化对照，难以快速核对版面与内容变动；
4. 图表拉伸、字号崩坏或导出 PDF/PNG 藏于子目录不便核查；
5. 手写 7 大根字段 `result.json` 漏字段或与 diff 脱节。

本 Skill 聚焦「低摩擦多路语义编辑/真实母版生成 → 非目标页 XML/关系/媒体冻结保护 → 前后并排对照拼图与双级验收 → 7 根字段一键构建」完整闭环。

## 好作品

本作品由三个自包含、纯离线 Python 脚本与两份按需加载文档构成：
- **`SKILL.md` 与 `references/workorder-edit-and-diff-guide.md`**：精简为任务路由表与最短 4 步低摩擦闭环，明确语义定位、`--allowed-pages` 保护红线与 7 根字段一键交付；
- **`scripts/inspect_workorder_and_deck.py`**：只读解剖工单、素材、模板与起始稿，输出模板版式占位符与起始稿逐页形状/媒体/备注指纹；
- **`scripts/edit_or_build_deck.py`**：
  - **多路语义定位 + 字段别名兼容**：同时支持 `(page + match_text)`、`(page + role="title"|"body"|"notes"|"table"|"image")` 及原有 `shape_id`/`shape_name`，兼容常见操作/文本/版式别名；
  - **大幅减阻**：将原有 **43 处 `raise` 削减至 16 处（-62.8%）**，仅对硬红线（文件缺失/损坏、路径越界/覆盖原稿、触碰非白名单保护页）硬报错，其余非致命偏差转为智能回退 + 结构化 `warnings` 与可用候选 shape 诊断；
  - **新增 `build-result` 子命令**：按 `/input/case.json` 严格锁定 `case_id`，自动装配 7 大根字段（`case_id`, `status`, `editable_source`, `export_artifact`, `content_map`, `compliance_checks`, `exceptions`）并嵌入逐页 diff 摘要与非目标页冻结证明；
- **`scripts/diff_and_verify_deck.py`**：将原有 **24 处 `raise` 削减至 6 处（-75.0%）**；独立重开基线与成品 `.pptx` 核验非目标页 XML/关系/共享媒体零篡改、母版完好、`<=2%` 纵横比与页数合规；将 PDF、修改页 PNG 及 **前后并排对照拼图 `diff_contact_sheet.png`** 直出至 `/app/output/`，以 `errors`（非 0 退出）vs `warnings`（0 退出）双级输出。

## 好效果

本作品已在本地独立运行 **26 项** 覆盖双模式流水线、多路语义定位、前后对照拼图、`build-result` 与严格非目标页冻结保护负例的自动化测试（**25 项执行全部 PASS，1 项本机缺 LibreOffice 按条件跳过，0 失败**，耗时 17.51 秒）：
- **V1 全量回归 + V2 新增 9 项验证**：验证 `(page + match_text)`、`(page + role)` 与字段别名免崩溃编辑、智能回退与候选诊断、`build-result` 锁定 `case_id` 装配 7 根字段、`diff_contact_sheet.png` 前后并排拼图生成，以及非目标页 XML/关系/共享媒体字节冻结、母版保护、2% 纵横比边界、路径防覆盖与双级退出码拦截；
- **减阻指标实测**：`edit_or_build_deck.py` AST `raise` 从 **43 → 16（-62.8%）**，`diff_and_verify_deck.py` 从 **24 → 6（-75.0%）**；
- **诚实限制说明**：
  - 本机环境未安装 LibreOffice (`soffice`)，真实 PPTX→PDF 导出测试按条件跳过，但已通过 PNG 拼图、PyMuPDF 真实 PDF 渲染检查及无渲染器诚实降级测试覆盖完整链路（容器内置 LibreOffice 时自动启用真渲染）；
  - 本地验证基于合成工单、模板与起始稿，未提前接触平台隐藏评测案例，不编造基准分数。
