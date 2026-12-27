# Trivae 独立审查

## 1. 审什么

从本次改动影响的一个真实场景出发，沿调用路径核对输入、状态变化和用户结果（按需判断，不机械打分）：

- **根因**：哪条规则最早失守？换入口或经重试、恢复、降级后是否仍成立？是否靠特判、静默吞错或削弱测试过关？
- **规则归属与模型职责**：谁持有权威数据？是否新增会漂移的副本或隐式默认值？移除新增 Prompt 提醒后，代码能否独立保证权限、引用、格式与事实边界？
- **必要性与防复发**：删掉新增分支或抽象会破坏哪个真实需求？旧实现能否触发失败、修后能否拒绝错输入并通过相邻合法输入？能否由类型、Lint、AST 门禁或行为测试独立拦住？

优先核查：真实群聊/密钥/线上库/master freeze 隔离、消息身份与引用绑定、SQLite 并发写入与迁移、沙箱与只读 SQL 边界、鉴权及 CLI/HTTP/Web 契约。

## 2. 风险分级与触发

主 Agent 先完成 [verify-trivae](.agents/skills/verify-trivae/SKILL.md) 验证，按涉及的最高风险执行：

| 风险 | 范围 | 验证通过后 |
| --- | --- | --- |
| High | `src/trivae/auth/`、`src/trivae/data/`、`src/trivae/sandbox/`、`src/trivae/evaluation/`、`src/trivae/config/`、`config/models.yaml`、`tests/test_repo_guardrails.py`、`.github/workflows/`、`AGENTS.md`、`REVIEW.md`、`.codex/`、`.agents/` | `~/.agents/skills/code-review/run-review.sh --deep` |
| Medium | 常规生产代码、`web/`、`scripts/`、契约文档及其他非低风险改动 | `~/.agents/skills/code-review/run-review.sh` |
| Low | 非契约文档、README、纯注释或文案、仅补单测、局部无行为变化整理 | 可直接交付 |

跳过 `data/`、`build/`、`uv.lock`、`pnpm-lock.yaml`。只读审查者不改文件、不递归审查；Medium/High 核对实际验证命令、结果与回滚方式。

## 3. 报告与收尾

首行输出 `Found X Important, Y Nit, Z Pre-existing.`（无问题写 `No issues found.`），每条附 `文件:行号`、触发路径与实际影响，不构造假想场景。

- **[Important]**：数据/隔离/持久化一致性受损，安全/鉴权/引用校验可绕过，常规可复现功能或契约错误，或引入回归。
- **[Nit]**：有证据的非阻塞设计或可读性建议，每轮最多两条（忽略 Ruff/mypy 已覆盖项）。
- **[Pre-existing]**：本次差异外的存量问题，仅记录。

主 Agent 核实并修复真实 `[Important]` 后重验；复审沿用风险参数并传 `--round 2 --focus "..."`，最多两轮。反复缺陷应沉为可执行约束或回归测试，不把历史案例追加进指令。
