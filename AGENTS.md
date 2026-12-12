# Trivae 开发约定

- 开工先读 [项目状态](docs/PROJECT_STATUS.md)，按需查 [开发日志](docs/DEVLOG.md)。以当前源码、`config/models.yaml` 和运行环境为准。实质开发、排障或评测后在日志顶部简记结果，契约变化时同步[现行文档](docs/README.md)，历史留在 Git。
- 先复现再修根因，优先删减和复用。每条规则由一处维护，确定性约束落在代码、类型、Lint 或行为测试中，避免用 Prompt 补漏。
- 评测只用 `trivae eval run` 或 `EvaluationWorkspace` 隔离。禁止触碰线上库、清理 master freeze 或现行评测结果。不可逆线上操作、大批量付费评测或重大产品方向变更须先确认。
- 交付前按 [verify-trivae](.agents/skills/verify-trivae/SKILL.md) 验证。Web 交互须跑浏览器并逐张看图，查询链路须跑已授权的真实模型冒烟。再按 [REVIEW.md](REVIEW.md) 最高风险级别完成审查，报告根因或设计取舍、实际命令、结果和回滚方式。
- 重实验或跨多步大改动用 `exp/` 或 `feat/` 分支。只暂存本任务文件，禁用 `git add .`、`--amend`、`--force`。验证与审查通过后直接提交推送，用户另有要求时遵从。
