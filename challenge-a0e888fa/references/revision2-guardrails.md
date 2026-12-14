# `revision2` 科研汇总表清洗红线与规则契约

## 1. 输入性质与最高优先级红线

1. **输入为已发表汇总表转录稿（非原始实验观测）**：
   - 故障类型集中在存储与编码层（BOM、跨行混合编码、mojibake 乱码、零宽/控制字符、混杂分隔符、重复表头、单位不一致、显式工单去重与超限 QC 值）。
   - 运行时不存在 `quality-gold.md`，必须以 `/input/` 内真实表格、数据字典、逐指标单位/QC 规则与显式清洗工单为唯一依据。
2. **严禁填补缺失或无效源值**：
   - 任何空白、`NA`/`N/A`/`ND`/`<LOD`/`BLQ`/`无效`/`#DIV/0!` 等占位符与无法无损解析的值，**只能保留原字面值并记录 `flag` 审计事件**，绝不可用均值、中位数、众数、0 或插值覆盖。
   - 规则校验器（`clean_table.py`）和独立验收器（`verify_cleaning.py`）会硬性拒绝将受保护词元映射成新值或篡改带 flag 单元格。
3. **严禁推断总体统计量**：
   - 汇总摘要与 `result.json` 严禁写入 `mean`/`median`/`mode`/`variance`/`std`/`confidence_interval`/`总体均值`/`总体方差` 等推断统计字段（字段表头本身命名除外），仅允许从实际磁盘文件算得的确定性计数（`rows`, `columns`, `source_rows`, `dropped_rows`, `duplicate_conflict_rows`, `missing`, `anomalies`, `changes`, `flags`, `by_column`, `rule_hits`）。
4. **单位换算与去重必须显式授权且可逆**：
   - 单位换算必须用整数或字符串形式十进制因子（`Decimal` 精确运算，独立验收器用 `Fraction` 复算），不接受浮点近似；未知指标或未知单位只打标 `unknown_metric`/`unknown_unit`，严禁猜测。
   - 去重必须由工单显式提供 `dedup.keys` 与 `dedup.basis`；主键相同但内容冲突的行默认保留并标记 `conflict`，仅当工单显式给出 `pairs` 且双方 QC 状态不冲突时才允许合并剔除。

## 2. 声明式规则 JSON（`rules.json`）结构速览

```json
{
  "basis": "workorder-2026-01 + data-dictionary",
  "reader": {
    "encoding": "utf-8",
    "delimiter": ",",
    "mixed": false,
    "allow_repeated_header": false
  },
  "rename": {
    "Old Col": "new_col"
  },
  "columns": {
    "value": {
      "type": "decimal",
      "strip": true,
      "hidden": true,
      "metric_by": "metric",
      "metrics": {
        "Mass": {
          "min": "0",
          "max": "10000",
          "unit": {
            "column": "unit",
            "to": "g",
            "factors": {"g": "1", "mg": "0.001", "kg": "1000"}
          }
        }
      }
    },
    "label": {
      "type": "text",
      "strip": true,
      "hidden": true,
      "mojibake": "latin1",
      "map": {"Ctrl": "Control"}
    },
    "report_date": {
      "type": "date",
      "format": "%Y/%m/%d"
    }
  },
  "dedup": {
    "keys": ["sample_id", "metric"],
    "keep": "first",
    "basis": "WO-dup-01"
  }
}
```

## 3. 落盘产物清单（由 `clean_table.py run` 生成）

| 文件 | 作用 |
|---|---|
| `cleaned.csv` | 清洗后标准化 UTF-8 CSV 表格（缺失/异常源值原样保留） |
| `change_ledger.jsonl` | 单元格级可逆变更账本（含源码与规则 SHA-256 指纹、每条 `row_id/col/raw_value/cleaned_value/rule_id/action/reversible`） |
| `quality_summary.json` | 确定性实测计数摘要（零推断统计量） |
| `quality_summary.md` | 与 `quality_summary.json` 严格同源的 Markdown 报告 |
| `rules.json` | 本次执行使用的完整规则快照 |
| `rerun.py` | 一键复跑脚本，支撑第三方按原输入与规则复现 |
