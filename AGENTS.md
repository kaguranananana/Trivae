# Trivae 开发约定

## 1. 真相源与跨会话接力

- 以当前分支源码、`config/models.yaml` 与运行环境/`.env` 为准；现行文档总索引见 `docs/README.md`，历史归档仅保留在 Git 历史，不在工作区堆砌历史文档或简历/面经草稿。
- 开工前读 `docs/PROJECT_STATUS.md`，按需看 `docs/DEVLOG.md` 顶部最新条目；仅在实质性实现、排障或评测后于 `docs/DEVLOG.md` 顶部追加简明可核验记录，仅在摘要或契约变化时更新对应现行文档。

## 2. 验证与自动化护栏

按改动范围运行对应检查，汇报完成时**必须给出实际执行的命令与关键输出/退出码**：

```bash
uv run ruff check src tests
uv run mypy src
uv run pytest
pnpm -C web test && pnpm -C web build
```

- 仓库结构护栏（新模块 ≤ 500 行 / 存量棘轮上限、禁 `TestCase` 继承复用、现行文档 0 死链）由 `tests/test_repo_guardrails.py` 在 `pytest` 中强制执行；优先把重复问题沉淀为测试或 Lint，而非新增散文规则。
- **Web 浏览器 E2E 与看图自审**：改动 `web/` 或 Web 前后端交互时，必跑 `.agents/skills/verify-trivae/verify-web.sh`，并用读图工具逐张查看产出的桌面/移动端截图自审，发现视觉或交互问题直接修正并重跑复看。
- **真实大模型冒烟**：改动查询主链路、Prompt、工具、模型适配或校准时，直接跑 `.agents/skills/verify-trivae/verify-agent.sh` 做有限轮次真实模型冒烟（已默认授权，无需询问用户）。详情见 `.agents/skills/verify-trivae/SKILL.md`。

## 3. Code Review 与提交门禁

风险分级路径与审查输出见根目录 `REVIEW.md`（跨多路径按最高级别执行），全程由 Agent 自主闭环，不中途打断用户审代码，交付时用大白话讲清方案、修复点、验证输出与回滚说明：

- **Low**：验证通过后直接提交并推送（当次明确要求不提交除外）。
- **Medium**：验证通过后执行 `~/.agents/skills/codex-review/run-review.sh`（最多 2 轮：1 主审 + 1 复检）；真实缺陷修齐、低价值边缘项自主权衡处理并重跑验证通过后直接提交推送。
- **High**：验证通过后执行 `~/.agents/skills/codex-review/run-review.sh --deep`（最多 2 轮：1 主审 + 1 复检）；真实缺陷修齐并重跑验证通过后直接提交推送（单条 `verify-agent.sh` 冒烟已默认授权，仅在涉及不可逆线上数据操作、大批量外部付费评测或重大产品方向变更时暂停询问用户）。

## 4. 不可约红线

- **设计与测试**：先检索复用已有实现，不为单一场景硬套接口/工厂或无意义包装，不给必填配置加隐式默认值，不静默吞错；每个生产契约认一个主 Owner 测试文件，不写纯文案 grep 测试，一次性实验脚本（`scripts/`）不进默认 `tests/`。
- **评测与数据**：统一用 `trivae eval run` 或 `EvaluationWorkspace` 创建隔离工作库，严禁触碰线上库或擅自清理 master freeze / 现行评测结果。
- **Git 纪律**：只暂存本任务相关文件，禁止 `git add .`、`--amend`、`--force`；重实验或跨多步大改动开 `exp/` / `feat/` 分支隔离。
