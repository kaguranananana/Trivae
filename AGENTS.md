# Trivae

- **文档**：状态看 [PROJECT_STATUS.md](docs/PROJECT_STATUS.md)，配置以 `config/models.yaml` 为准；实质改动后在 [DEVLOG.md](docs/DEVLOG.md) 顶部简记，契约变更同步[现行文档](docs/README.md)。
- **验证与评测**：评测用 `trivae eval run` 或 `EvaluationWorkspace` 隔离（不动 master freeze）；交付前按 [verify-trivae](.agents/skills/verify-trivae/SKILL.md) 验证，按 [REVIEW.md](REVIEW.md) 审查。
- **发布授权**：验收通过后可合入推送 `main`；仅可上线改动同步发布云端（纯文档/测试/指令不触发），发布前避开运行中任务并保留可回滚旧版，发布后核对 Web 就绪与 OneBot 连接。
