# Trivae 开发约定

## 1. 真相源与禁区

- 实现与配置默认值以当前分支源码、`config/models.yaml` 及运行环境/`.env` 为准；现行文档总索引见 `docs/README.md`。
- `docs/archive/`、`research/`、`evaluation/planner-*` 仅作历史溯源，不代表现状或待办。
- `interview-docs/` 由用户自行查阅维护，常规开发与评测后**不要主动创建或更新**。

## 2. 验证命令与证据要求

按改动范围运行对应检查，并在汇报完成时**给出实际执行的命令与关键输出/退出码**（不得口头宣称“已通过”）：

```bash
uv run ruff check src tests
uv run mypy src
uv run pytest
pnpm -C web test && pnpm -C web build
```

需要真实浏览器 E2E 或真实模型 Smoke 时，按 `.agents/skills/verify-trivae/SKILL.md` 选择最小成本入口。

## 3. 跨会话接力

- 开工前读 `docs/PROJECT_STATUS.md`，按需看 `docs/DEVLOG.md` 顶部最新条目。
- 仅在实质性实现、排障或评测后，在 `docs/DEVLOG.md` **顶部**插入一条简明可核验记录；仅在摘要或契约变化时同步更新 `docs/PROJECT_STATUS.md` 或对应现行文档。

## 4. Code Review 与风险分级提交门禁

审查规则、风险分级路径与输出格式见根目录 `REVIEW.md`（多路径变更按最高风险级别执行）：

- **Low（低风险）**：验证命令通过后，可自动提交并推送到当前分支远端（当次明确要求不提交/不推送除外）。
- **Medium（中风险）**：验证命令通过后自动执行 `~/.agents/skills/codex-review/run-review.sh`（独立只读上下文 Codex 审查，默认 `medium` 推理，用法见全局技能 `codex-review`）；若存在 `[Important]`，按问题类型修复并重跑验证与审查（传 `--round 2` / `--round 3`，严格遵守 3 轮上限，超限停手交由用户重新评估）；所有 `[Important]` 清零或说明合理理由关闭后，自动提交并推送到当前分支远端（当次明确要求不提交/不推送除外），并在汇报中附带简短主线摘要、验证输出、Codex 审查结论与回滚说明。
- **High（高风险）**：验证命令通过后**暂停提交与推送**，先自动执行 `~/.agents/skills/codex-review/run-review.sh --deep`（首轮与复审均传 `--deep`，同样遵守 3 轮收敛上限）；所有 `[Important]` 清零或说明合理理由关闭后，汇总改动范围、**VS Code 重点文件阅读导览**、验证输出、Codex 审查结论与回滚说明，经用户确认后再提交推送。

## 5. 硬红线

- **编码纪律**：新增通用逻辑前先检索并复用仓库已有实现，不重复造轮子；不为单一场景硬套接口、工厂或无意义多层包装，不给必填配置/环境变量加隐式默认值或局部吞错，保持主流程直白顺读并及时清理死代码；新建常规生产模块原则上不超过 500 行，存量超 600 行大文件禁止继续塞入独立新功能，按自然职责拆为子包（不切碎直线主流程）。
- **测试纪律**：每个生产契约只认一个主 Owner 测试文件，不新增单测碎片文件或纯文案 grep 测试，不通过继承 `unittest.TestCase` 复用夹具（改用纯 Mixin）；一次性实验脚本（`scripts/`）不进入默认 CI `tests/`，实验机制转正后落入 `src/` 并直接测 `src/`；`tests/fixtures/` 不保留无生产回归引用的历史大快照（新增超 100 行夹具须绑定明确回归入口与淘汰条件）。
- **评测工作库**：禁止让 `create_application` 直接打开 master freeze 或在实验间共享工作库；统一使用 `trivae eval run` 或 `EvaluationWorkspace`，clone 不可用时显式失败，不得清理 master/线上库/历史结果（详见 `docs/evaluation/overview.md`）。
- **Git 提交纪律**：只暂存本任务相关文件，禁止 `git add .`、`--amend`、`--force`，失败时显式报错；重实验或跨多步大改动优先开 `exp/` / `feat/` 分支隔离，收尾确认后再合回主分支。
