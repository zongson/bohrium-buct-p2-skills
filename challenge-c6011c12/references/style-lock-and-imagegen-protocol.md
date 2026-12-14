# G01 风格锁定与生图模型协作协议

## 1. 双轨选择原则
1. **可编辑 SVG 系列优先走确定性引擎**：面对 `series_*.svg` + `style.json` + `assets_map.json` + 外部 `.svg` 图标 + `terms.csv`，直接由 `unify_svg_series.py` 执行 XML/CSS 级无损统一，确保 100% 保留原有科学节点数、连线拓扑、布局主轴方向与精准字面术语，并将外部 SVG 素材自包含嵌入消除断链风险。
2. **位图或明确要求生图模型时的风格锁流程**：
   - 先核查 `environment/resources.yaml` 确认实际可用的图像生成/编辑模型接口（无接口时绝不伪造调用，诚实写入 `limitations`）；
   - 读取 `unify_svg_series.py` 生成的 `style_lock_prompt` 与 `unified_style.json`，向生图模型显式锁定五项不变量：
     1. **固定调色板（Hex）**：主色、辅色、强调色、文字色、背景色；
     2. **固定线宽与字号层级**：描边统一像素/pt、标题与节点字号阶梯、指定字体族；
     3. **固定对象资产映射**：严格沿用 `reusable_assets_map.json` 指定的对象外形与数量；
     4. **严格保留清单**：列出全部科学节点标签、箭头方向、流程阶段顺序与 `terms.csv` 规范写法；
     5. **同尺寸画布与留白比例**：保证系列图并排展示视觉一致。
   - 生成后使用 `render_and_audit_series.py` 校验文件可读、非空白、尺寸一致，并结合视觉检查确认无幻觉节点或错字。

## 2. 新增/替换图稿复用方式
当需要为已有系列增补 `series_d.svg` 或替换某张图稿时，直接传入前序产出的配置即可实现风格零漂移：
```bash
python3 /skills/weekly-skill/scripts/unify_svg_series.py /input_new /app/output \
  --style /app/output/unified_style.json \
  --assets-map /app/output/reusable_assets_map.json \
  --case /input_new/case.json
```
