# SUBMISSION — G01 系列图的素材与风格统一（V2）

## 好任务

科研论文与汇报常包含多张关联流程/机制插图。基础 Agent 在系列图统一任务中常陷入四大痛点：各图配色、描边与字体各自为政；同一实验对象画法不统一或外部素材引用断链；配置键名或 SVG 分组属性稍有变化即触发脚本硬报错中断；重绘后破坏原有科学节点、拓扑连线或缺乏全局视觉对比与量化一致性报告。

本 Skill 聚焦「SVG 系列图确定性保真统一与多属性素材自包含复用 + `resources.yaml` 生图模型风格锁双轨协议 + 并排一致性拼图与量化跨图审计」闭环，且严格遵守提交包 100% 零二进制文件红线。

## 好作品

本作品由三个纯 UTF-8 离线 Python 脚本与双轨协议指南构成（严格零二进制文件入包）：
- **`SKILL.md` 与 `references/style-lock-and-imagegen-protocol.md`**：精简为任务路由表与最短 3 步闭环，清晰呈现“确定性 SVG 重写”与“`resources.yaml` 生图模型风格锁提示词”双轨执行路径；
- **`scripts/inspect_series.py` & `scripts/unify_svg_series.py`**：
  - 宽容兼容 `style.json`、`assets_map.json`、`terms.csv` 的嵌套结构与常见字段别名（`colors`/`palette`/`color_scheme`、`font`/`font_family`/`fontFamily`、`stroke_width`/`line_width`、`target`/`selector` 等），支持 SVG 元素按 **`id`、`data-name`、`inkscape:label`、`class` 多属性匹配**，将非致命偏差转为结构化 `warnings` + 合理回退（`unify_svg_series.py` 仅保留 6 处必要 `raise`）；
  - `inspect_series.py` 同步解析 `environment/resources.yaml` 中的生图/图编工具清单；`unify_svg_series.py` 自包含嵌入外部素材并导出可持续复用的 `unified_style.json`、`reusable_assets_map.json` 与 `style_lock_prompt`；
- **`scripts/render_and_audit_series.py`**：
  - 物理独立重开原系列与成品，校验 XML 合法性、科学文本/术语/节点数/布局方向守恒及隐藏 CSS 零漂移；
  - 新增**等高并排系列总览拼图 `series_comparison_sheet.png`**（`--comparison-sheet-out`）、**量化跨图一致性指标**（色板重合度、字号/线宽方差、节点守恒率、术语命中率）以及 **`build-result` 子命令**（严格锁定 `case_id` 并按 `output_contract` 装配 `result.json`），以 `errors`（非 0 退出）vs `warnings`（0 退出）双级输出。

## 好效果

本作品已在本地独立运行 **19 项** 覆盖多图系列统一、外部素材复用、别名容错、并排一致性拼图、量化指标与对抗负例的自动化测试（全部 **19/19 PASS**，耗时 4.03 秒）：
- **V1 全量回归 + V2 新增验证**：验证 2/3 图系列 SVG 统一、三类外部素材自包含嵌入、`terms.csv` 校准、新增图稿无缝复用，以及 V2 嵌套/别名配置与 `data-name`/`inkscape:label` 多属性匹配、`series_comparison_sheet.png` 等高并排拼图、跨图一致性指标、`build-result` 锁定 `case_id`；验证独立审计器 100% 拦截隐藏 CSS 漂移、节点/文本篡改、漏用素材、损坏 PNG、合同强制 PNG 不可跳过及错误 `case_id`；
- **零二进制红线实测**：`validate_submissions.py` PASS，全部 7 个交付文件均为纯 UTF-8 文本，零二进制/零 `__pycache__` 残留；
- **诚实限制说明**：
  - 本机实测通过 QtSvg 后端完成 SVG→PNG 导出与重渲染验证；面对纯位图或生图模型场景提供完整 `style_lock_prompt` 与尺寸/非空白核验，位图内部科学标签与拓扑仍需视觉确认；
  - 本地验证基于临时目录合成 SVG 系列与规则，未提前接触平台隐藏评测案例，不编造基准分数。
