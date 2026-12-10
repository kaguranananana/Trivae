---
name: verify-trivae
description: "Trivae 端到端真实验收：改前端/Web 时必跑真实 Chrome 浏览器 E2E 并逐张看图自审修正；改查询/Prompt/工具/模型/校准链路时直接跑真实大模型有限轮次冒烟测试（无需询问用户）。两个入口均运行在隔离合成数据上，不替代常规 pytest。"
---

# Verify Trivae：浏览器看图自审 + 真实大模型冒烟

本 Skill 只负责常规单测覆盖不到的**两类真实端到端闭环**（不要重复教怎么跑 `pytest`/`ruff`/`mypy`）。

## 1. Web 浏览器 E2E + 看图自审（改 `web/` 或前后端交互时必跑）

```bash
.agents/skills/verify-trivae/verify-web.sh
```

脚本自动用隔离合成群聊启动本机 FastAPI + 正式构建的 Vue 静态前端 + 本机真实 Chrome（仅替身模型，零 LLM 费用），走完「选群 → 输入提问 → 渲染带来源回答 → 点开右侧分栏回读原文 → 校验不遮挡与 Trace 落库 → 切换移动端窄屏复验」，并输出 5 张截图（`SCREENSHOT:` 行）：

- `01-empty-scope.png` / `02-answer-desktop.png` / `03-source-split-desktop.png`（桌面 `1280×850`）
- `04-answer-mobile.png` / `05-source-mobile.png`（移动端 `390×844`）

**视觉自审闭环（必须执行）：**
1. 跑完后用读图工具逐张查看本次产出的全部截图（不要只看退出码）。
2. 检查排版层次、对齐间距、文字截断、元素遮挡、窄屏挤压与可读性。
3. 发现任何视觉或交互问题，直接修改代码、重跑 `verify-web.sh` 并复看新截图，确认无误再交付。
4. 改动引用校验或脚本断言时，可用 `.agents/skills/verify-trivae/verify-web.sh --negative-control` 验证伪造引用必然失败（预期非零退出码）。

## 2. 真实大模型冒烟（改查询/Prompt/工具/模型/校准链路时直接跑，无需询问用户）

```bash
.agents/skills/verify-trivae/verify-agent.sh
# 需要指定其他已配置 profile 时：
.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash
```

- 默认复用本机 `.env` / `config/models.yaml` / OAuth 已配置的查询模型，在**临时隔离合成群聊**上跑 1 条有限轮次真实查询（≤6 模型轮次、≤4 工具轮次、120s 超时），验证真实模型自主调用工具并引用目标原消息。
- 已获用户默认授权，每次涉及 Agent/查询/模型链路改动直接执行，**不要停下来询问是否允许调用真实模型**。

## 隔离与汇报底线

- 严禁触碰真实群聊数据库或打印任何密钥；所有证据留在 `data/evaluation/verify-trivae/`（已 gitignore）。
- 汇报必须给出实际执行的命令、退出码、截图自审发现与修正（如有）或真实模型 `model_name`/`tools`/`trace_id`；不把 `verify-web.sh` 的替身结果说成真实模型验证。
