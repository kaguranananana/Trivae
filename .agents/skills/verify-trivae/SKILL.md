---
name: verify-trivae
description: Trivae 开发交付前按变更范围执行检查。覆盖静态检查、回归、Web 浏览器截图自审与查询链路真实模型冒烟。
---

# Trivae 验证

按实际影响选取下列检查，跨范围时合并执行。修复后重跑受影响的检查。报告实际命令、关键结果或退出码，以及未验证的部分。

## 本地检查

| 影响范围 | 执行命令 |
| --- | --- |
| 文档、项目指令、技能说明 | `uv run pytest -q tests/test_repo_guardrails.py`，核对修改过的命令与路径 |
| Python、测试、构建配置 | `uv run ruff check src tests`、`uv run mypy`、`uv run pytest` |
| `.github/workflows/` | 用 PyYAML 的 `BaseLoader` 解析变更文件，按目标事件核对 `on`、分支和路径过滤、作业条件及步骤顺序。在隔离环境运行受影响的本地命令，标明仅能在 GitHub 验证的部分 |
| Web 或前后端交互 | `pnpm -C web lint && pnpm -C web test && pnpm -C web build`，并按受影响页面完成浏览器验收 |
| 查询主链路、Prompt、工具、模型适配或校准 | 完成相应代码检查和真实模型冒烟 |

[仓库测试](../../../tests/test_repo_guardrails.py)检查前后端生产模块行数、AST 分层依赖边界、静默吞错、TestCase 继承和现行文档链接。每项生产契约由一处测试主责，优先覆盖真实失败输入和相邻合法输入。对确定性缺陷检查旧实现能否复现、修后能否拦截。禁止纯文案 grep 测试，一次性实验脚本不纳入默认测试。

## 浏览器验收

运行 `.agents/skills/verify-trivae/verify-web.sh`（真实 Chrome 连接隔离 FastAPI、Vue 和 SQLite，使用替身模型）。**默认按改动影响的页面传 `--only <scope[,scope...]>`**，避免只改单个页面却全量截图：

- 可选范围：`chat`（主对话页 `/`）、`admin-overview`、`admin-models`、`admin-groups`、`admin-traces`，以及组合别名 `admin`（全部已覆盖后台页）和 `all`（默认，全量）；支持逗号组合，例如 `--only admin-overview,admin-models`。
- **局部页面改动**（如单个后台 Tab 或仅主对话页）：只跑对应 `--only` 范围，按输出中每个 `SCREENSHOT:` 路径逐张读图，关注遮挡、截断、溢出和交互状态；修正后也只重跑并复看受影响范围。
- **公共或跨页改动**：改动后台壳层/公共样式（如 `AdminConsole.vue`、`admin.css`）用 `--only admin`；改动全局壳层、公共样式、公共接口/Store 或跨页导航时，再跑不带 `--only` 的全量验收。
- **未内置覆盖的子页**（如 `/digests`、`setup`/`memory`/`logs`）：仅针对该单页做隔离截图自审或补一个最小范围，不必为了验单页全量重看无关页面。
- 修改引用验证时可用 `--negative-control`（默认仅跑 `chat`）确认伪造引用会触发预期失败。

## 真实模型冒烟

运行 `.agents/skills/verify-trivae/verify-agent.sh`，可用 `--model <profile_id>` 指定已配置模型。单条有限轮次冒烟已获授权。使用隔离合成群聊，核实工具调用和原消息引用，报告 `model_name`、`tools` 和 `trace_id`。单次冒烟只能证明链路可用，判断语义质量变化需对照代表性评测样例。

两类端到端证据保存在 `data/evaluation/verify-trivae/`。不得使用真实群聊库或输出密钥。
