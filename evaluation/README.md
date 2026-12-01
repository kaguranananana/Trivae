# Trivae Evaluation Catalog

本目录存放受版本控制的 **Suite、Case 合同、Variant 定义、回归样例与实验记录**，不保存私有聊天正文、完整 Trace 或运行结果（私有运行产物保存在 Git 忽略的 `data/evaluation/`）。

- **现行评测原则、APFS 工作库生命周期与命令**：见 [docs/evaluation/overview.md](../docs/evaluation/overview.md)
- **冻结数据快照、候选题维护与 LangSmith 同步**：见 [docs/evaluation/langsmith-and-suites.md](../docs/evaluation/langsmith-and-suites.md)
- **现行离线 Judge v3 标准与换位盲比**：见 [docs/evaluation/rubric-v3.md](../docs/evaluation/rubric-v3.md)
- **当前项目验证进度**：见 [docs/PROJECT_STATUS.md](../docs/PROJECT_STATUS.md)

## 当前正式题集（`frozen-20261028-validated`）

| Suite | 题数 | 说明 |
| --- | --- | --- |
| [suites/eval-v1.json](suites/eval-v1.json) | 16 | 真实用户问题历史基线（冻结详情见 [docs/archive/eval-v1.md](../docs/archive/eval-v1.md)） |
| [suites/eval-v2.json](suites/eval-v2.json) | 24 | 现行扩展正式集（16 题原集 + 8 题去重精选）；原始题面与参考消息保存在本地 `data/evaluation/` |

## 目录地图

| 路径 | 状态 | 用途 |
| --- | --- | --- |
| `suites/` | 现行 | 版本化 Suite 清单（`eval-v1.json`、`eval-v2.json` 及历史基准清单） |
| `cases/` | 现行 / 合同样例 | Seed 合同样例（`seed-*.json` 使用占位 Snapshot，不直接用于真实数据跑分） |
| `variants/` | 现行 / 历史 | Controlled Variant 定义（修改模型/Prompt/预算时应新建版本，不覆盖旧 Variant） |
| `snapshots/` | 历史冻结 | 早期基准冻结元数据 |
| `regressions/` | 现行 | 版本化 Failure Case 回归映射（供 `trivae eval regression` 查看） |
| `experiments/` | 历史实验归档 | 各次独立专项实验报告（如 CJK bigram、回答质量对照、预算可靠性修复等） |
| `diagnostics/`、`retrieval/`、`router-jev/` | 诊断 / 历史 | 检索盲审、Router Jev shadow 诊断等专项输入与配置 |
| `planner-p1-stability/`、`planner-quality/`、`planner-utility/` | **已关闭历史实验** | 2026-09 至 2026-10 的 Planner 工程收口实验，不再安排付费扩样 |
| `reports/` | 历史归档 | 早期 `resume-benchmark-v1` 事实索引（见 [resume-benchmark-v1-fact-index.md](reports/resume-benchmark-v1-fact-index.md)） |

## 历史实验边界提示

以下早期实验目录仅保留用于溯源与防止回归，**不代表当前默认配置、模型或待办计划**：

1. **Planner 工程收口（2026-10-03 已关闭）**：`planner-p1-stability/`、`planner-quality/`、`planner-utility/` 记录了当时 P1 canonical Planner（`deepseek-flash` / `none`）与保守路由收口结论；原详细任务报告归档在 Git 标签 `archive/pre-trellis-cleanup`。
2. **`resume-benchmark-v1`（2026-09-25 已收口）**：Development 37 + Calibration 10 + 封存 Holdout 18；v1 Holdout 因 worktree 未注入 `.env` 封存为 unavailable，v2 recovery 属于已暴露 Case 复验而非盲测，详见 [resume-benchmark-v1-fact-index.md](reports/resume-benchmark-v1-fact-index.md)。
3. **Router Jev 诊断（`router-jev/`）**：独立可选的 shadow 路由诊断集（16 条），路由标签不能等同于端到端答案质量收益。
4. **CJK bigram 检索实验（2026-10-20）**：见 [experiments/cjk-bigram-v1/report.md](experiments/cjk-bigram-v1/report.md)，记录字面完整性与 top10 排序对照，不代表端到端 Agent 准确率。
