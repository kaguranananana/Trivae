# Trivae Code Review 准则

本文件供独立上下文的 Reviewer（如 Codex）及人类自审使用。审查目标是在不制造噪音的前提下，拦截真实缺陷与架构风险。

## 1. 本仓库中“故障长什么样”

优先狩猎以下高价值问题：
- **数据隔离与隐私泄漏**：触碰真实群聊数据、`.env` 密钥，或绕过 `EvaluationWorkspace` / `trivae eval run` 直接读写 master freeze / 线上库。
- **幻觉引用与证据失真**：回答引用不存在或错位的消息 ID、把测试替身（`ScriptedModel`/`FixedRouter`）冒充为真实模型行为。
- **状态与持久化破坏**：SQLite 事务/并发写冲突、schema 变更无兼容或破坏既有数据、静默吞错掩盖根因。
- **契约与权限回退**：破坏 `src/trivae/auth/` 鉴权边界、配置默认值漂移、破坏已有 CLI / HTTP / Frontend API 契约。
- **重复造轮子与过度抽象**：新增通用逻辑未复用仓库已有公共实现（审查时主动检索同类函数/组件）；仅为单一场景硬套接口、工厂或无意义多层包装，或残留未使用的死代码。
- **过度防御与自明性退化**：给必填配置/环境变量加无依据默认值、重复校验上游已保证的不变量、局部吞错掩盖根因；或把直线主流程切碎成多跳微函数导致代码难以顺读。
- **规范过时**：改动违反 `AGENTS.md` 红线，或导致 `AGENTS.md` / 现行文档中的路径、命令失效。

## 2. 风险分级与审查路径

当一次变更跨越多个路径时，**按最高风险级别执行**。

| 风险等级 | 典型路径 / 改动范围 | 门禁要求 |
| --- | --- | --- |
| **Low（低风险）** | `docs/`（非契约文档）、`README.md`、注释/文案修正、纯单测补充（不改生产代码）、局部无行为变化整理 | 跑通对应验证命令后，可直接提交推送 |
| **Medium（中风险）** | `src/trivae/` 常规模块（`conversation/`、`digest/`、`feedback/`、`interfaces/`、`observability/`、`query/`、`retrieval/`、`capabilities/`）、`web/`、`scripts/` | 验证命令全绿 + **Codex 独立上下文 review（`0 Important`）** 后自动提交推送并附主线摘要（超 3 轮未收敛时升级人工） |
| **High（高风险）** | `src/trivae/auth/`、`src/trivae/data/`、`src/trivae/evaluation/`、`src/trivae/config/`、`config/models.yaml`、`.github/workflows/`、`AGENTS.md`、`REVIEW.md`、`.codex/`、`.agents/` | 验证命令全绿 + **Codex 深度 review（`--deep`）** + **人类按 VS Code 重点文件导览审阅核心改动** 后确认提交 |

## 3. 跳过路径（无需审查）

- `docs/archive/`、`research/`、`evaluation/planner-*`、`interview-docs/`
- `data/`、`build/`、`uv.lock`、`pnpm-lock.yaml`

## 4. 审查输出规范

1. **首行计数总结**：第一行直接给出统计，例如 `Found 1 Important, 1 Nit, 0 Pre-existing.`；若无问题，直接写 `No issues found.`。
2. **证据优先**：每条意见必须给出具体 `file:line` 与复现/触发推理，禁止凭函数名猜测。
3. **严重度分级**：
   - `[Important]`：真实 Bug、数据/安全风险、契约破坏、测试盲区。**必须修复或说明合理理由关闭后才能提交。**
   - `[Nit]`：可读性或轻微结构建议。**每次 review 最多 2 条**；已被 `ruff` / `mypy` 覆盖的格式与类型问题直接忽略。
   - `[Pre-existing]`：diff 之外的存量问题。仅记录，不阻塞当前提交。
4. **验证与回滚检查（Medium / High）**：检查本次改动是否附带真实命令与退出码，以及出问题时如何回滚（如 `git revert` 或配置回退）。
5. **禁止制造过度防御**：只对真实可触发的生产或开发路径报 `[Important]`；不得为几乎不可能出现的极端输入要求堆砌额外防御分支或校验逻辑。

## 5. 收敛规则与演进闭环

- **最多 3 轮上限**：AI 写码与 AI 审查之间最多来回 3 轮。第 2 轮起只审增量 diff，不重复已解决或已说明关闭的意见；按“问题类型”一次性修全同类问题。超过 3 轮仍未收敛时停止自动修复，交由人类重新评估设计方案。
- **缺陷沉淀**：凡是线上/本地漏检导致回滚或反复出现的同类问题，必须补充 1 条回归测试，或在本文件第 1 节追加 1 行规则。
