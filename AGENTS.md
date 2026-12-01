# Trivae 开发约定

## 1. 真相源与禁区

- 实现与配置默认值以当前分支源码、`config/models.yaml` 及运行环境/`.env` 为准；现行文档总索引见 `docs/README.md`。
- `docs/archive/`、`research/`、`evaluation/planner-*` 仅作历史溯源，不代表现状或待办。
- `interview-docs/` 由用户自行查阅维护，常规开发与评测后**不要主动创建或更新**。

## 2. 验证命令

按改动范围运行对应检查：

```bash
uv run ruff check src tests
uv run mypy src
uv run pytest
pnpm -C web test && pnpm -C web build
```

## 3. 跨会话接力

- 开工前读 `docs/PROJECT_STATUS.md`，按需看 `docs/DEVLOG.md` 顶部最新条目。
- 仅在实质性实现、排障或评测后，在 `docs/DEVLOG.md` **顶部**插入一条简明可核验记录；仅在摘要或契约变化时同步更新 `docs/PROJECT_STATUS.md` 或对应现行文档。

## 4. 硬红线

- **评测工作库**：禁止让 `create_application` 直接打开 master freeze 或在实验间共享工作库；统一使用 `trivae eval run` 或 `EvaluationWorkspace`，clone 不可用时显式失败，不得清理 master/线上库/历史结果（详见 `docs/evaluation/overview.md`）。
- **自动提交与推送**：任务验证通过后自动提交并推送到当前分支远端（当次明确要求不提交/不推送除外）；只暂存本任务文件，禁止 `git add .`、`--amend`、`--force`，失败时显式报错。
