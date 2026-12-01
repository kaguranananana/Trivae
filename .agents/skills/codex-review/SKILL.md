---
name: codex-review
description: 在 Trivae 的 Medium / High 风险改动完成本地验证后，调用独立只读上下文的 Codex CLI 执行对照 REVIEW.md 的结构化 Code Review，并按 3 轮收敛闭环处理审查意见。
---

# Codex 独立上下文 Code Review（Trivae）

## 触发时机

- 改动命中根目录 `REVIEW.md` 定义的 **Medium** 或 **High** 风险路径（跨多路径按最高风险级别判定），且对应本地验证命令（如 `uv run ruff check src tests`、`uv run mypy src`、`uv run pytest`、`pnpm -C web test && pnpm -C web build`）已全部执行通过后自动触发。
- **Low** 风险改动默认不触发，除非用户明确要求执行审查。

## 命令用法

在仓库根目录执行封装脚本（内部使用 `codex exec --sandbox read-only --ephemeral`，只读不改文件）：

```bash
.agents/skills/codex-review/run-review.sh [--round 1|2|3] [--base <ref>] [--focus "<说明>"] [-m <model>]
```

参数说明：
- `--round 1|2|3`：当前审查轮次，默认为 `1`。第 `2`、`3` 轮**必须配合 `--focus`** 传入上一轮意见摘要、本轮修复点与已关闭理由（缺省 `--focus` 时脚本退出码 `2`）；超过 `3` 轮时脚本以退出码 `3` 终止，强制停手升级给人类。
- `--base <ref>`：相对指定 Git 引用审查 diff（同时计入未跟踪新文件，如 `--base main`、`--base HEAD~1`）；省略时默认审查当前工作区全部未提交改动（含 staged、unstaged 及未跟踪文件）。
- `--focus "<说明>"`：补充审查重点（第 `1` 轮可说明已运行的验证命令、回滚方案或鉴权/数据边界；第 `2`、`3` 轮必填，用于向全新只读上下文传递上一轮意见、修复点及已关闭理由）。
- `-m <model>` / `--model <model>`：可选，显式指定 Codex 审查模型。

## 结果处理闭环

审查输出遵循 `REVIEW.md` 第 4 节规范（首行计数统计 + `file:line` 证据 + 严重度分级），按以下规则闭环处理：

1. **`0 Important` / `No issues found.`**
   - 汇总改动范围、实际验证命令与输出、Codex 审查结论及回滚方式，等待用户确认后再执行提交与推送。
   - 若命中 **High** 风险路径，一并附上核心 diff 供用户逐块审阅。
2. **存在 `[Important]`**
   - 优先按问题类型一次性修全同类问题（避免头痛医头），重跑受影响的验证命令，再执行 `--round 2` / `--round 3` 重审。
   - 若某条意见经核实属于误报或明确设计取舍，须给出具体理由关闭并在下一轮 `--focus` 中说明。
   - 严格遵守 **最多 3 轮** 收敛上限：第 3 轮后仍未清零则立即停止自动修复，整理现状与分歧交由人类重新评估。
3. **`[Nit]` 与 `[Pre-existing]`**
   - `[Nit]` 视代码清晰度与改动收益酌情采纳，不强求。
   - `[Pre-existing]` 仅作记录，不阻塞当前提交。
