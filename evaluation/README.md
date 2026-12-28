# Trivae Evaluation Catalog

本目录存放受版本控制的 **离线 Seed Case 合同样例**，不保存私有聊天正文、完整 Trace 或运行结果（私有题集、参考事实与冻结库保存在 Git 忽略的 `data/evaluation/`，如 `bench-v3-20261224`）。

- **现行评测原则、APFS 工作库生命周期、`eval diagnose` 证据漏斗与历史踩坑复盘**：见 [docs/evaluation/overview.md](../docs/evaluation/overview.md)
- **当前项目验证进度**：见 [docs/PROJECT_STATUS.md](../docs/PROJECT_STATUS.md)

## 目录地图

| 路径 | 状态 | 用途 |
| --- | --- | --- |
| `cases/seed-*.json` | 现行 / 合同样例 | 13 个离线 Seed 合同样例（供 `trivae eval cases validate evaluation/cases` 校验，不用于真实数据跑分） |

> 早期已退役的 `eval@v1` / `eval@v2`（`eval-rubric-v1`/`v2`/`v3` 与 `eval-pairwise-v1`）、`regressions/`、`resume-benchmark-v1`、`planner-*`、`router-jev`、`retrieval`、历史 `experiments/` 与旧 `variants/` 均已归档在 Git 历史。
