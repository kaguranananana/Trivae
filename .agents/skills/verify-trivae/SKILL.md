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
| Web 或前后端交互 | `pnpm -C web lint && pnpm -C web test && pnpm -C web build`，并完成浏览器验收 |
| 查询主链路、Prompt、工具、模型适配或校准 | 完成相应代码检查和真实模型冒烟 |

[仓库测试](../../../tests/test_repo_guardrails.py)检查生产模块行数、TestCase 继承和现行文档链接。每项生产契约由一处测试主责，优先覆盖真实失败输入和相邻合法输入。对确定性缺陷检查旧实现能否复现、修后能否拦截。禁止纯文案 grep 测试，一次性实验脚本不纳入默认测试。

## 浏览器验收

运行 `.agents/skills/verify-trivae/verify-web.sh`。真实 Chrome 连接隔离的 FastAPI、Vue 和 SQLite，使用替身模型。按输出中每个 `SCREENSHOT:` 路径逐张读图，检查桌面和移动端的引用、来源分栏、状态面板及后台。关注遮挡、截断、溢出和交互状态。修正后重跑并复看。修改引用验证时可用 `--negative-control` 确认伪造引用会触发预期失败。

## 真实模型冒烟

运行 `.agents/skills/verify-trivae/verify-agent.sh`，可用 `--model <profile_id>` 指定已配置模型。单条有限轮次冒烟已获授权。使用隔离合成群聊，核实工具调用和原消息引用，报告 `model_name`、`tools` 和 `trace_id`。单次冒烟只能证明链路可用，判断语义质量变化需对照代表性评测样例。

两类端到端证据保存在 `data/evaluation/verify-trivae/`。不得使用真实群聊库或输出密钥。
