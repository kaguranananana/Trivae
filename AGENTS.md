# Trivae 开发与协作指南

## 1. 真相源与文档层级

- **源码与测试为准**：解释当前实现、调用链或配置默认值，必须核对当前分支源码、测试与受跟踪配置（如 `config/models.yaml`、`src/trivae/config/`）；实际生效值还需考虑 Shell 环境与本机 `.env`。
- **现行文档**：按需查阅 `docs/PROJECT_STATUS.md`、`docs/guides/`、`docs/architecture/`、`docs/evaluation/`（总索引见 `docs/README.md`）。文档与源码冲突时显式指出差异，结合需求与运行证据判断修正方向。
- **历史归档与私有材料**：`docs/archive/` 与 `research/` 仅用于溯源历史实验和决策，**不代表当前实现、默认配置或待办计划**。`interview-docs/` 由用户自行查阅维护，**常规开发与评测后不要主动创建或更新面试文档**。
- **代码表达优先**：优先用命名、类型、数据结构和测试表达意图；注释保留业务约束、非显而易见的权衡与坑点，避免复述代码。

## 2. 仓库速查与标准验证

- `src/trivae/`：Python 后端（数据导入、SQLite/FTS5/sqlite-vec 检索、Router/Planner/Runtime、Evidence/Citation、Trace、Evaluation、Web API、Digest）
- `web/`：Vue 3 + TypeScript 前端
- `config/models.yaml`：受跟踪的模型 profile 注册表
- `evaluation/`：版本化 Suite、Case、Variant 与实验目录（`planner-*` 为已关闭历史实验）
- `docs/`：现行文档与历史归档（见 `docs/README.md`）

按改动范围选择对应检查，不必对无关模块做全量重跑：

```bash
uv run ruff check src tests
uv run mypy src
uv run pytest
pnpm -C web test && pnpm -C web build
```

## 3. 跨会话进度接力

- 开始实质性工作前，先读 `docs/PROJECT_STATUS.md`，按需看 `docs/DEVLOG.md` 顶部最新条目。
- 完成实质性实现、排障或评测后，在 `docs/DEVLOG.md` **顶部**插入一条简洁、可核验的记录（改动文件、实际命令与结果、遗留边界/下一步）。仅在项目摘要变化时更新 `docs/PROJECT_STATUS.md`，仅在契约或操作变更时更新对应现行指南。
- 闲聊、纯问答或琐碎修改不写日志。

## 4. 评测数据库生命周期红线

- 正式 Suite 评测统一使用 `trivae eval run --record-dir ... --freeze-manifest <master>/freeze.json`，由入口自动校验冻结身份并创建/回收独立 APFS 写时复制工作库；手写实验脚本复用 `trivae.evaluation.workspace.EvaluationWorkspace`，并在结果、Trace 与清单全部持久化后调用 `mark_results_persisted()`。
- **禁止**让 `create_application` 直接打开 master freeze 或在实验间共享工作库；clone 不可用时显式失败，不退回普通整库复制。不得清理 master freeze、线上库或历史结果。细节见 `docs/evaluation/overview.md`。

## 5. 任务完成后自动提交与推送

- 每次任务完成且相关验证通过后，自动提交本任务改动并推送到当前分支对应的远端，无需再次询问（若某次任务明确要求暂不提交或暂不推送，以该次要求为准）。
- 只暂存本任务负责的改动，保留其他未提交工作，禁止直接 `git add .`；无新改动时不创建空提交；提交信息沿用仓库既有风格。
- 已配置 upstream 时执行 `git push`；未配置时为当前分支设置已确认远端的 upstream。禁止 amend 或 force push。
- 验证、提交或推送失败时显式报告具体错误与已完成步骤，不得把“已提交但未推送”报告为全部完成。
