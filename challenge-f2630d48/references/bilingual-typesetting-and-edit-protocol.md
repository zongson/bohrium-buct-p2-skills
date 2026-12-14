# G04 文字修正、双语排版与图编协作协议

## 1. 声明式 `/app/work/edits.json` 结构示例

```json
{
  "target_language": "en",
  "edits": [
    {
      "id": "fix-1",
      "action": "replace",
      "bbox": [120, 80, 260, 118],
      "expected": "MAPs",
      "target": "MMPs",
      "color": "#111111",
      "align": "center",
      "erase_mode": "border_interp"
    },
    {
      "id": "fix-2",
      "action": "formula",
      "bbox": [310, 140, 480, 185],
      "expected": "R2 = 0.91",
      "target": "$R^2 = 0.94\\ (p < 0.01)$",
      "color": "#111111"
    },
    {
      "id": "fix-3",
      "action": "delete",
      "bbox": [520, 220, 640, 250],
      "expected": "cutoff > 0.5",
      "target": ""
    }
  ]
}
```

- 四类动作：`replace`（定点修正/单语替换）、`delete`（阈值或冗余文字干净擦除）、`bilingual`（按词表中英双行对齐排版）、`formula`（基于 `matplotlib.mathtext` 透明背景高分渲染上下标与希腊字母合成）。
- 坐标 `bbox` 采用半开像素坐标 `[x0, y0, x1, y1]`，可结合 `inspect_g04_case.py --grid 50 --candidates` 输出的 `/app/work/reference.png` 精准读数。

## 2. 图像编辑/生图模型协作规范
当 `capability_scope.json` 要求且 `environment/resources.yaml` 确实提供图像编辑模型时：
1. 仅对目标文字区域下发精确替换指令，显式声明“其余所有图形、箭线、配色、比例尺与非目标文字严禁改动”；
2. 明确目标语言版本与 `terms.json` 逐字对照表，禁止模型自行意译或删减科学限定词；
3. 生成成品后仍须通过 `verify_labels_and_diff.py` 计算非目标区像素变化率并输出真实 `labels_check.json`。
