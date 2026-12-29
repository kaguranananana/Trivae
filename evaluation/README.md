# Trivae Evaluation Catalog

本目录存放受版本控制的 **离线 Seed Case 合同样例**，不保存私有聊天正文、完整 Trace 或运行结果（私有题集、参考事实与冻结库保存在 Git 忽略的 `data/evaluation/`，如 `bench-v3-20261224`）。

- **现行评测原则、APFS 工作库生命周期、`eval diagnose` 证据漏斗与历史踩坑复盘**：见 [docs/evaluation/overview.md](../docs/evaluation/overview.md)
- **当前项目验证进度**：见 [docs/PROJECT_STATUS.md](../docs/PROJECT_STATUS.md)

## 目录地图

| 路径 | 状态 | 用途 |
| --- | --- | --- |
| `cases/seed-*.json` | 现行 / 合同样例 | 13 个离线 Seed 合同样例（供 `trivae eval cases validate evaluation/cases` 校验，不用于真实数据跑分） |
| [synthetic/](synthetic/README.md) | 现行 / 公开脱敏基准 | 6 维度零隐私合成群聊基准（支持确定性离线全链路与真实模型端到端运行） |

## 常用闭环命令

- `trivae eval run`：在 APFS 隔离工作库上执行版本化 Suite（支持 `sandbox_enabled` 与 `--repeat N`）
- `trivae eval diagnose`：四层确定性证据漏斗 + 原子要点核对（可选 `--check-faithfulness` 引用忠实度与 `--agent-rates-cny`/`--judge-rates-cny` 分模型定价）
- `trivae eval diff`：对比两轮 `diagnose` 报告，输出回归门禁、按标签分桶、Pass@k/Pass^k 稳定性及 `json`/`md`/`html` 报告
- `trivae eval calibrate export \| score`：导出隐藏 Judge 判定的匿名盲标表，人工填完后计算 Exact Agreement、Cohen's Kappa、混淆矩阵与宽严偏差

> 早期已退役的 `eval@v1` / `eval@v2`（`eval-rubric-v1`/`v2`/`v3` 与 `eval-pairwise-v1`）、`regressions/`、`resume-benchmark-v1`、`planner-*`、`router-jev`、`retrieval`、历史 `experiments/` 与旧 `variants/` 均已归档在 Git 历史。
