# Trivae Evaluation Catalog

本目录存放受版本控制的 **现行正式 Suite、Seed Case 合同与失败回归映射**，不保存私有聊天正文、完整 Trace 或运行结果（私有 24 题题面、答案与冻结库保存在 Git 忽略的 `data/evaluation/`）。

- **现行评测原则、APFS 工作库生命周期与命令**：见 [docs/evaluation/overview.md](../docs/evaluation/overview.md)
- **现行离线 Judge v3 标准与换位盲比**：见 [docs/evaluation/rubric-v3.md](../docs/evaluation/rubric-v3.md)
- **当前项目验证进度**：见 [docs/PROJECT_STATUS.md](../docs/PROJECT_STATUS.md)

## 当前正式题集（`frozen-20261028-validated`）

| Suite | 题数 | 说明 |
| --- | --- | --- |
| [suites/eval-v2.json](suites/eval-v2.json) | 24 | 现行正式评测集（配套 `eval-rubric-v3` 三正交维度与 `eval-pairwise-v1` 换位盲比）；原始题面与参考消息保存在本地 `data/evaluation/` |

## 目录地图

| 路径 | 状态 | 用途 |
| --- | --- | --- |
| `suites/eval-v2.json` | 现行 | 24 题正式 Suite 清单 |
| `cases/seed-*.json` | 现行 / 合同样例 | 13 个离线 Seed 合同样例（供 `trivae eval cases validate evaluation/cases` 校验，不用于真实数据跑分） |
| `regressions/` | 现行 | 版本化 Failure Case 回归映射（供 `trivae eval regression` 查看） |

> 早期已退役的 `resume-benchmark-v1`、`planner-*`、`router-jev`、`retrieval`、历史 `experiments/` 与旧 `variants/` 均已归档在 Git 历史（提交 `f40839c5` 及更早版本）。
