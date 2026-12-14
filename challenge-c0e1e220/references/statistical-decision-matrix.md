# 统计方法自动选型与检验前提参考矩阵

| 分析场景 (`kind`) | 先验前提检查 | 满足前提（参数路径） | 不满足前提（稳健/非参数路径） | 匹配效应量与区间 | 多重比较校正 |
|---|---|---|---|---|---|
| `describe` | 缺失/重复/IQR 离群点 | 全量与分组 `n`, `n_missing`, `mean`, `sd`, `median`, `iqr`, `q25`, `q75`, `min`, `max`, `skew`, `kurtosis` | 同左（同步给出敏感性对照） | — | — |
| `two_independent` | Shapiro-Wilk + median-Levene | Welch t-test | Mann-Whitney U | Hedges' $g$ + 均值差 CI；rank-biserial $r$ / Cliff's $\delta$ + Hodges-Lehmann 移位 CI | 适用多指标时 Holm/BH |
| `two_paired` | 差值 Shapiro-Wilk | Paired t-test | Wilcoxon signed-rank | Cohen's $d_z$；rank-biserial $r$ | 同上 |
| `multi_group` | 各组 Shapiro-Wilk + median-Levene | One-way ANOVA / Welch ANOVA | Kruskal-Wallis | $\eta^2$, $\omega^2$, $\epsilon^2$ + 事后两两比较 | Holm-Bonferroni / BH-FDR |
| `correlation` | 双变量正态性 | Pearson $r$ | Spearman $\rho$ | Fisher $z$ CI / 固定种子 Bootstrap CI | 多对相关 Holm / BH-FDR |
| `categorical` | 列联表期望频数 | Pearson $\chi^2$ | Fisher 精确检验（2×2 小期望频数） | Cramér's $V$ | — |
| `ols` | 残差正态性诊断 | OLS 回归 | 提示残差违背与不确定性 | 系数、标准误、CI、$R^2$ / adj-$R^2$ | — |

## 科学解读硬性约束
1. 始终区分统计显著性与实际效应大小，绝不将 $p < 0.05$ 表述为「证明有效」。
2. 始终标明效应方向、单位、样本量 $n$、缺失数及敏感性分析结果。
3. 置信区间是对总体参数的估计不确定性刻画，绝不误读为个体观测值的取值范围。
4. 通过 `stat_engine.render_report(result)` 输出带 JSON Pointer 的 Markdown 数值表，确保文字报告与 `stats.json`/`result.json` 100% 同源，并通过 `verify_stats.py` 独立磁盘复算验真。
