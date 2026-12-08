# Trivae 开发增量日志

本文件按**时间倒序（最新条目在顶部）**记录 2026-11 起的实质性开发、调试与评测结果，用于跨会话快速接力。当前能力与限制见 [PROJECT_STATUS.md](PROJECT_STATUS.md)；2026-10 及更早期的日志与 Trellis 历史均保存在 Git 历史与标签 `archive/pre-trellis-cleanup`。

记录原则：仅记录真实落地改动、实际验证命令/结果与下一步；闲聊或琐碎修改不写入；不把历史待办自动视为当前计划。

## 2026-12-09 · 上下文工程 Step 1 + Step 2：精简编排、渐进式披露、紧凑聊天记录投影与 `hybrid_search`

- **Step 1（去冗余与跨调用去重）**：
  - 删除前置 `RuleRouter`（`src/trivae/query/router.py`）与 `SoftPlanner`（`src/trivae/query/planner.py`），[orchestrator.py](../src/trivae/query/orchestrator.py) 与 [application.py](../src/trivae/bootstrap/application.py) 直接进入统一 Agent Runtime；同步清理 `.agents/skills/verify-trivae/` 验收入口和 [overview.md](architecture/overview.md) 残留引用。
  - 清理工具结果与模型输出死字段：移除模型侧 `provenance.message_sources`、冗余毫秒 `timestamp`/`urls`/`reply_to_source_message_id`，精简工具描述并移除多轮 `ConversationMessage.to_model_context()` 中的 `Historical evidence findings` 回显；最终 JSON 合同允许省略 `finding`/`criterion`/`sufficiency`（省略 `sufficiency` 保守记为 `partial`，拒绝显式空串），并新增同次 Run 跨工具调用长消息去重（`same_as=mN-K`，带视图清晰度守卫确保 `index` 预览不会挡住 `full` 原文读取）。
- **Step 2（渐进式披露 + 紧凑时间线投影 + `hybrid_search` + 本地检索缓存）**：
  - 新增 [transcript.py](../src/trivae/query/evidence/transcript.py) 并接入 [projection.py](../src/trivae/query/evidence/projection.py)：将消息工具结果投影为按 `(session_id, UTC 日期)` 分组的紧凑时间线聊天记录（同名不同 `session_id` 显式区分组头、多行正文续行缩进两空格、可见句柄计数直接源自权威槽位而非正文正则），搜索工具默认 `detail="index"`（120 字单行预览 + `[len=...c next_offset=...]` + `[replies=N]`）与 `context_before=0, context_after=0`，引导 Agent 先低成本扫目录、再并发 `get_message_context` 精读关键线程。
  - 新增 [hybrid.py](../src/trivae/retrieval/hybrid.py) 与 [hybrid_search.py](../src/trivae/capabilities/hybrid_search.py)：在单次工具调用内并行执行 FTS5 词法与 Dense 语义召回并以 RRF (`k=60`) 融合排序；同步在 [sqlite_lexical_read.py](../src/trivae/data/storage/sqlite_lexical_read.py) 与 [sqlite_read.py](../src/trivae/data/storage/sqlite_read.py) 引入 `PRAGMA data_version` 缓存消除 `ensure_lexical_ready` 与全表 `COUNT(*)` 重复全扫，并复用覆盖索引 `idx_messages_session_reply` 批量统计直接回复数。
  - Calibration 思考档位实测验证：Step 1 将 DeepSeek Flash Calibration 设为 `none` 虽把总输出压低 62.0%，但 `EG`（`3.17 → 2.92`）与 `EC`（`2.83 → 2.58`）各降 `0.25`；Step 2 恢复为 `low` 后全维度回升并反超基线。
- **12-case 隔离实测对照**（`frozen-20261028-validated` APFS 隔离工作库，同 12 题、`deepseek-flash`、`eval-rubric-v3` 单臂 `gpt-6.2-sol` 裁判，跳过换位盲测；基线 `head-12` vs `step1-12` vs `step2-12-cal-on`，三组均 12/12 `completed + valid`、0 JSON 修复）：
  - **三轴质量（`HEAD-12 → Step 1 → Step 2`）**：`task_satisfaction` `2.67 → 2.75 → 2.75 (+0.08)`、`evidence_grounding` `3.17 → 2.92 → 3.17 (12/12 全员 ≥ 3)`、`epistemic_calibration` `2.83 → 2.58 → 3.00 (+0.17)`，三轴均 ≥ 3 达 `7/12`。
  - **上下文效率（`HEAD-12 → Step 2`）**：Runtime 未缓存输入 **`400,906 → 246,093 (-38.6%)`**，Runtime Prompt Cache 命中率 **`57.2% → 74.0% (+16.8 pp)`**，全链路未缓存输入 `549,667 → 382,624 (-30.4%)`，目标线程精读（`get_message_context`）从 `29 → 108` 次（`3.7×`），9/12 题自然调用 `hybrid_search`（13 次），估算 API 成本 `-16.7%`。
- **离线验证与回滚**：`uv run ruff check src tests scripts/run_eval_v2_e2e_ab.py`、`uv run mypy src`（140 源文件）、`uv run pytest -q`（**870 passed, 1 skipped**，含新增 [test_context_progressive_step2.py](../tests/test_context_progressive_step2.py) 与仓库护栏）、`uv run trivae eval cases validate evaluation/cases`、`uv run trivae eval regression` 与 `pnpm -C web test && pnpm -C web build`（67 passed + 构建通过）全部退出 `0`。回滚方式：提交后可用 `git revert <commit>` 一键回退；未提交前可使用 `git stash --include-untracked` 暂存工作区后再切回 `main`（`a4dbb296`）。

## 2026-12-08 · 清理过时文档与历史实验产物、刷新现行文档并落地护栏测试

- 移除工作区 32 个过时/非代码文档文件以降低上下文噪音：`interview-docs/`（18 文件）、`data/interview_raw/`（6 文件）与 `docs/archive/`（8 文件），历史内容保留在 Git 历史；另经用户明确确认无需备份后，清理本机 ignored `data/evaluation/` 下 51 项已退役的 8–10 月早期实验产物与旧 TUI 导出文件（被 Git 忽略的本地文件不可通过 `git revert` 恢复；严格保留冻结主库 `frozen-20261028-validated`、线上库及 11–12 月 6 个现行评测目录）。
- 刷新滞后的现行文档以对齐 2026-12-06 至 12-08 源码：更新 [PROJECT_STATUS.md](PROJECT_STATUS.md)（最新能力、实测与测试基线）、[overview.md](architecture/overview.md)（补齐独立证据核验校准阶段与跳过/回退路径、双向回复链上游原消息补全及 Prompt Cache 前缀稳定性设计）、[configuration.md](guides/configuration.md)（补齐 `gpt-6.2-sol` profile 与 `TRIVAE_ANSWER_CALIBRATION_ENABLED`）、[docs/README.md](README.md)、[README.md](../README.md)、[overview.md](evaluation/overview.md) 与 [verify-trivae](../.agents/skills/verify-trivae/SKILL.md) 残留的已删除目录/TUI 引用，修复历史脚本死链。
- 规则转代码并精简常驻指令：新增 [test_repo_guardrails.py](../tests/test_repo_guardrails.py) 在 `pytest` 中强制执行生产模块行数上限/存量棘轮、禁 `unittest.TestCase` 子类继承复用与现行 Markdown 0 死链；同步将 [AGENTS.md](../AGENTS.md) 精简至 2.6 KB（-35.6%），并精简 [REVIEW.md](../REVIEW.md) 跳过路径与重复项。
- 验证：`uv run ruff check src tests`、`uv run mypy src`（139 源文件）、`uv run pytest -q`（**884 passed, 1 skipped**，含 3 项仓库护栏测试）、`pnpm -C web test && pnpm -C web build`（12 文件 / 67 passed + 构建通过）、`uv run trivae eval cases validate evaluation/cases` 与 `uv run trivae eval regression` 均退出 `0`。

## 2026-12-08 · Prompt Cache 前缀稳定性优化

- 定位到 DeepSeek Chat Completions 主查询与后续阶段缓存命中率偏低（12.5%–29%）的三处根因：[openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 每轮向 `instructions` 末尾追加动态 `Tool-round budget`、`Host-verified` 资格、`plan_guidance` 与 `finalizing` 提示；[runtime_hooks.py](../src/trivae/query/runtime/runtime_hooks.py) 在进入 `finalizing` 时执行 `agent.tools.clear()` 清空约 4.7K token 工具定义；[prompt.py](../src/trivae/query/runtime/prompt.py) 的 `CALIBRATION_AUDIT_PROMPT` 与已退役的 `planner.py` 将动态 `{query}`/`prior_context` 置于静态审计清单或能力摘要之前。
- 按前缀缓存最佳工程实践完成四项等价改造（保持检索、预算、引用校验与 `chatgpt-plan` OAuth 协议不变）：
  - **冻结主 Agent `system` 前缀与 `plan_guidance` 后置**：在 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 对 Chat Completions 链路令 `Agent.instructions` 恒定为纯静态 `SYSTEM_PROMPT`，将 `plan_guidance` 移入 `_build_input`（位于 `prior_context` 之后、`query` 之前），使跨轮、跨路由及多轮对话复用同一 `SYSTEM_PROMPT + tools + prior_context` 前缀。
  - **每轮动态提示尾部临时注入**：在 [prompt.py](../src/trivae/query/runtime/prompt.py) 新增 `build_runtime_dynamic_instructions` 统一生成预算与终态资格提示，由 `RunConfig.call_model_input_filter` 仅在当次模型请求的 `input` 末尾追加临时 `system` 消息，不污染 `Runner` 累积历史。
  - **收尾轮保留 `tools` 与 `tool_choice` 前缀并由运行时强拦截**：核对 DeepSeek V4.1 编码器（`renders_tool_prompt = tool_choice != None && !tools.is_empty()`）后，[runtime_hooks.py](../src/trivae/query/runtime/runtime_hooks.py) 对非 `chatgpt-plan` 链路在 `finalizing` 时保持 `tools` 与 `tool_choice` 不变，避免服务端在收尾轮剥离工具定义或丢弃 `reasoning_content` 导致整段前缀失效；禁调工具由尾部临时 `system` 指令配合 `on_llm_end` / `on_tool_start` 硬拦截保证（`chatgpt-plan` 仍沿用 `agent.tools.clear()`）。
  - **重排 Calibration 与 Planner 静态前缀**：在 `CALIBRATION_AUDIT_PROMPT` 将 6 项审计清单移至 `{query}`/`{prior_context}` 之前；在已退役的 `planner.py` 将 `available capabilities` 与 `capability summaries` 移至 `locale`/`query`/`prior_context` 之前。
- 验证：更新 4 处旧位置断言并新增 3 项前缀字节级一致性与强拦截回归（[test_agent_runtime.py](../tests/test_agent_runtime.py)），`uv run ruff check src tests`、`uv run mypy src`（139 文件）与 `uv run pytest -q`（**881 passed, 1 skipped**）均退出 `0`；回滚可通过 `git revert` 一键恢复。
- 真实模型对照实测（同 6 题 `cap1-01/04/05/14/21/24`、`deepseek-flash`、`frozen-20261028-validated` 隔离 APFS 工作库；优化前基线 `data/evaluation/answer-quality-upgrade-6case-v2/candidate` vs 优化后 `data/evaluation/prompt-cache-6case-20261208/candidate`，`6/6` 全部 `status=completed`、`fin=valid`）：
  - **Runtime Agent 主循环**：`cached_input_tokens / input_tokens` 由 `76,160 / 522,968`（**`14.6%`**）提升至 `180,352 / 377,462`（**`47.8%`**，`+33.2 pp` / **3.27×**），未命中全价输入 Token 由 `446,808` 降至 `197,110`（**-55.9%**）；3 轮多回合查询第 3 轮缓存命中率：`cap1-14` `19.7% → 91.8%`（`36,224 / 39,441`）、`cap1-21` `7.4% → 87.2%`（`37,120 / 42,557`）、`cap1-01` `7.2% → 70.7%`（`22,784 / 32,241`）；`cap1-04/05/24` 触发 `finalizing` 仍稳定命中 `7,296–7,680`（未出现 `tools` 剥离雪崩且 0 例违规工具调用）。
  - **全链路（含 Router / Planner / Agent / Calibration）**：由 `79,488 / 605,231`（**`13.1%`**）提升至 `186,240 / 459,224`（**`40.6%`**，`+27.5 pp`），Calibration 后 5 题全部稳定命中 `768` Token 静态审计前缀，Planner `cap1-24` 命中 `1,024 / 1,354`（`75.6%`）。

## 2026-12-07 · `feat/answer-quality-upgrade`：双向回复链、提前预算收尾与投影压缩、独立证据核验校准阶段

- 基于 `eval@v2` 83 条 `eval-rubric-v3` 真实诊断与源码根因定位，在基于 `main` (`0f8416a8`) 新开的隔离分支 `feat/answer-quality-upgrade` 落地 4 项答案生成质量联动升级：
  - **提前预算收尾与无损投影压缩**：在 [runtime_hooks.py](../src/trivae/query/runtime/runtime_hooks.py) 将工具轮末提前切入 finalizing 阈值调至 `max(6 * next_minimum, 1_200)`（在严格守住共享池上限与账本结算的前提下，避免残余数百 token 时继续开放工具触发 `cap1-14` 类多并发准入崩溃）；在 [projection.py](../src/trivae/query/evidence/projection.py) 动态将高频重复 `session` 收入 `message_defaults` 无损压缩，释放 32K 证据池有效正文空间。
  - **双向回复链上游目标自动补全**：新增 [sqlite_reply_read.py](../src/trivae/data/storage/sqlite_reply_read.py) 复用 `idx_messages_session_source_id` 索引批量读取命中消息的**上游被回复原消息**（严守会话、时间半开边界与转发容器隔离），在 [sqlite_read.py](../src/trivae/data/storage/sqlite_read.py)、[context.py](../src/trivae/retrieval/context.py) 与 [get_message_context.py](../src/trivae/capabilities/get_message_context.py)（含上游目标被下游回复挤出时准确置 `truncated=True`）接入，并在 [projection.py](../src/trivae/query/evidence/projection.py) 预算裁剪时优先保留被命中指向的上游原消息。
  - **高信噪比 Prompt 重构 + 独立证据核验校准阶段**：重构 [prompt.py](../src/trivae/query/runtime/prompt.py) 为 5 节结构化指令并收纳校准模板；新增 [calibration_evidence.py](../src/trivae/query/calibration_evidence.py) 与 [calibration.py](../src/trivae/query/calibration.py)，接入 [orchestrator.py](../src/trivae/query/orchestrator.py)、[application.py](../src/trivae/bootstrap/application.py)、[openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 与 [settings.py](../src/trivae/config/settings.py)（`TRIVAE_ANSWER_CALIBRATION_ENABLED`，默认开启）。校准阶段按精确 `(tool_result_id, result_item_id)` 保留长消息分页引用，优先完整保留所有被引用消息原文与 SQL 结构化行（超预算时跳过校准不作残缺审计，非引用上下文截断显式标 `TRUNCATED`），构造带参考时区本地时间、上游回复目标与 ±3 紧邻上下文的 28KB 证据时间线执行一次可取消（监听 `abort_event` 及外层 `task.cancel()` 清理）的无工具审计校准并严格重走 `finalize_answer_gracefully`（超时、401/403/429 鉴权/额度受限或校验退化均安全保留已验证初版并在 Trace 中保留精确 `provider_error_code` / transport）；同步补齐 DeepSeek `json_object` 偶发纯空白终态的一次性确定性恢复（支持 `abort_event`、transport/异常透传及区分“无过滤空时间窗”与“带词/过滤零命中”的 `no_result`/`insufficient_evidence` 合法出口）；在 [model_capabilities.py](../src/trivae/config/model_capabilities.py)、[models.yaml](../config/models.yaml) 与 [run_eval_v2_e2e_ab.py](../scripts/run_eval_v2_e2e_ab.py) 新增 `gpt-6.2-sol (medium)` 裁判支持。
- 真实模型闭环验证（6 道高缺陷代表题：`cap1-01`/`04`/`05`/`14`/`21`/`24`，独立 APFS 工作库，DeepSeek Flash 32K 证据池；基线为 `eval-v2-e2e-20261122/candidate`，候选为本分支工作区产物 `data/evaluation/answer-quality-upgrade-6case-v2/`；由同一 `gpt-6.2-sol (medium)` 通过 `run_eval_v2_e2e_ab.py run-arm/judge/pairwise --judge-model gpt-6.2-sol` 完成，exit 0，全部 Judge 结论为 provisional）：
  - **交付率**：`5/6 (83.3%) → 6/6 (100.0%)`（此前崩溃的 `cap1-14-agent-interview` 本次 `completed + valid` 并获 `TS=4 / EG=3 / EC=4`，0 moderate 缺陷）。
  - **配对 5 题三轴均分**：`evidence_grounding` **`2.20 → 3.20 (+1.00)`**（5/5 全部 ≥ 3）、`epistemic_calibration` **`2.20 → 3.00 (+0.80)`**（4/5 ≥ 3）、`task_satisfaction` `2.60 → 2.60`（含 `cap1-14` 全量 6 题均值 `2.83`）；全量 6 题三轴同时 ≥ 3 从 **`0/6 → 4/6 (66.7%)`**；中等缺陷从 **`23 → 7 (-69.6%)`**，总缺陷 `31 → 19 (-38.7%)`。
  - **换位盲比（5 组配对 / 10 次独立评审）**：一致胜负 **新分支 3 胜 / 旧 `main` 0 胜 / 换位不一致 2**（单次胜负 7:1:2）。
- 离线验证与审查：三轮独立 Codex `--deep` 审查指出的 `6 + 4 + 3` 项 `[Important]` 均已按根因修复并补齐回归测试（含第 3 轮的 Runtime 空白恢复 HTTP 401/403/429 错误码透传、首条超 28KB 结构化行严守预算与空归档/辅助 SQL 零结果提示统一），`uv run ruff check src tests scripts/run_eval_v2_e2e_ab.py`、`uv run mypy src`（139 源文件）、`uv run pytest -q`（**878 passed, 1 skipped**）、`pnpm -C web test && pnpm -C web build`（12 文件 / 67 passed + 构建通过）、`uv run trivae eval cases validate evaluation/cases` 与 `uv run trivae eval regression` 均退出 `0`；回滚方式：设置 `TRIVAE_ANSWER_CALIBRATION_ENABLED=false` 可单独关闭校准与空白恢复，全量回滚可从 `main` (`0f8416a8`) 重新检出或合入后 `git revert`。

## 2026-12-06 · `refactor/slim-and-clean` Wave 8–9：移除 `research/` 与 `opencode-go` 兼容层，等价压缩评测 / Evidence / Observability 主干

- 继续在 `refactor/slim-and-clean` 完成 Wave 8 与 Wave 9 瘦身（Wave 8+9 净减约 **7,720** 行并释放 9.2 MB `research/` 历史调研文件；分支相对 `main` 累计净减 **90,820+** 行，Python 源码 `src/trivae/` `56,475 → 36,832` 行净减 **34.8%**，全仓 Python `100,545 → 63,869` 行净减 **36.5%**），完整保留 Web UI、导入检索、邮件晚报、`RuleRouter` + `SoftPlanner`、`gpt-plus` OAuth、`eval@v2`（24 题）+ `eval-rubric-v3` + `eval-pairwise-v1` + APFS 隔离工作库及 5 个保留脚本：
  - **Wave 8A（显式清理）**：删除 `research/`（53 文件 / 9.2 MB）；移除 `opencode-go` 兼容分支与 `_OpenCodeGoChatCompletionsModel` / `_JSON_REPAIR_OBSERVER` / `json_repair_before_shape`（[model_capabilities.py](../src/trivae/config/model_capabilities.py)、[models.py](../src/trivae/config/models.py)、[settings.py](../src/trivae/config/settings.py)、[provider_models.py](../src/trivae/query/runtime/provider_models.py)、[openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py)、[runtime_hooks.py](../src/trivae/query/runtime/runtime_hooks.py)）；移除 4 个零生产调用评测符号（`capability_report`、`compare_model_experiments`、`build_review_packet`、`create_failure_diagnosis` 及 `ReviewPacket` / `FailureDiagnosis`）并同步清理 [configuration.md](guides/configuration.md)、[overview.md](evaluation/overview.md) 与 [real_agent_smoke.py](../.agents/skills/verify-trivae/scripts/real_agent_smoke.py)。
  - **Wave 8B（`src/trivae/evaluation/` 等价压缩）**：精简 [contracts.py](../src/trivae/evaluation/contracts.py)（`1,188 → 916` 行，抽取 `_ContractBase` / `_pick` / 统一校验辅助并移除死类型 `DiagnosisStatus` / `DiagnosisOwner`）、[checks.py](../src/trivae/evaluation/checks.py)（`991 → 614` 行）与 [capability_judge.py](../src/trivae/evaluation/capability_judge.py) 重复显示字段逻辑，`evaluation/` 总行数 `5,436 → 4,512`（**-17.0%**）。
  - **Wave 9A（`src/trivae/query/evidence/` 等价压缩）**：统一校验/序列化/列表裁剪辅助，精简 [types.py](../src/trivae/query/evidence/types.py)、[models.py](../src/trivae/query/evidence/models.py)、[tool_records.py](../src/trivae/query/evidence/tool_records.py)、[projection.py](../src/trivae/query/evidence/projection.py)、[finalization.py](../src/trivae/query/evidence/finalization.py) 与 [recovery.py](../src/trivae/query/evidence/recovery.py)，`query/evidence/` 总行数 `3,936 → 2,834`（**-28.0%**），全部 provenance / scope / 预算裁剪 / 优雅降级契约与错误码严格不变。
  - **Wave 9B（`src/trivae/observability/` 等价压缩）**：精简 [contracts.py](../src/trivae/observability/contracts.py)、[projection.py](../src/trivae/observability/projection.py)、[sqlite.py](../src/trivae/observability/sqlite.py)、[text.py](../src/trivae/observability/text.py)、[collector.py](../src/trivae/observability/collector.py) 与 [transcript.py](../src/trivae/observability/transcript.py)，`observability/` 总行数 `2,973 → 2,016`（**-32.2%**），Trace 脱敏、落库与 Transcript 输出保持字节级等价。
- 审查与验证：独立只读上下文 Codex `--deep` 第 1 轮即收敛（`Found 0 Important, 2 Nit, 0 Pre-existing`，两项 Nit——[finalization.py](../src/trivae/query/evidence/finalization.py) 诊断路径严格对齐与 [overview.md](evaluation/overview.md) 能力清单同步——均已修复并重验）；`uv run ruff check src tests`（含 5 个保留脚本）、`uv run mypy src`（136 源文件）、`uv run pytest -q`（**865 passed, 1 skipped**）、`pnpm -C web test && pnpm -C web build`（12 文件 / 67 passed + 构建通过）、`uv run trivae eval cases validate evaluation/cases && uv run trivae eval regression` 与保留脚本 `--help` 烟测均退出 `0`；随后合并回 `main`。

## 2026-12-06 · `refactor/slim-and-clean` Wave 7：清理流投影与 Jev 残余、移除 `feedback` / `prompt_screening` / 旧版 Evaluation 及历史数据

- 继续在 `refactor/slim-and-clean` 推进精简（Wave 7 净减 **52,523** 行；分支相对 `main` 累计 `316 files changed, +3,063 / -86,176`，Python 源码 `src/trivae/` `56,475 → 40,108` 行净减 **29.0%**，全仓 Python `100,545 → 67,378` 行净减 **33.0%**），完整保留 Web UI、导入检索、邮件晚报、`RuleRouter` + `SoftPlanner`、`eval@v2`（24 题）+ `eval-rubric-v3` + `eval-pairwise-v1` + APFS 隔离工作库及 `data/evaluation/`：
  - **TUI/CLI 与 Jev 死分支清理**：移除 [streaming.py](../src/trivae/query/streaming.py) / [web/streaming.py](../src/trivae/interfaces/web/streaming.py) / [contracts.ts](../web/src/types/contracts.ts) 中的纯文本 `result_detail`；清除已退役的 `router.py`（`486 → 260` 行）、[orchestrator.py](../src/trivae/query/orchestrator.py) 与 [checks.py](../src/trivae/evaluation/checks.py) 中不可达的 Jev & `shadow` 壳代码。
  - **移除零调用与旧版评测模块**：删除 `src/trivae/feedback/`、`src/trivae/evaluation/prompt_screening.py`（测试辅助 `ProviderCallBudget` 内联至 [test_chatgpt_responses.py](../tests/test_chatgpt_responses.py)）、`langsmith_sync.py`（辅助函数迁入 [reporting.py](../src/trivae/evaluation/reporting.py)）、`suite_maintenance.py` 及对应 5 条 CLI 子命令；[capability_judge.py](../src/trivae/evaluation/capability_judge.py) 收敛为只执行 `eval-rubric-v3` + `eval-pairwise-v1`。
  - **清理历史评测数据与收紧审查边界**：移除 `evaluation/` 下 125+ 个已退役历史目录/文件及 `docs/evaluation/langsmith-and-suites.md`（仅保留 `suites/eval-v2.json`、13 个 Seed 合同样例与 `regressions/`）；在 [REVIEW.md](../REVIEW.md) 明确离线实验脚本的偏门手工误用边界不记为阻塞性 `[Important]`。
- 审查与验证：`uv run ruff check src tests`（含保留脚本）、`uv run mypy src`（136 源文件）、`uv run pytest -q`（**869 passed, 1 skipped**）、`pnpm -C web test && pnpm -C web build`（12 文件 / 67 passed + 构建通过）、`uv run trivae eval cases validate evaluation/cases && uv run trivae eval regression` 与全仓现行文档 0 死链扫描均退出 `0`；经 3 轮 Codex `--deep` 审查（第 1、2 轮所报历史 v2.1 报告兼容问题全部修复验证，第 3 轮剩余 1 项离线脚本跨版本续跑旧目录的偏门误用经用户确认按说明关闭）。

## 2026-12-06 · `refactor/slim-and-clean` Wave 1–6：移除 TUI、CLI Chat、历史实验脚本与停用评测子系统

- 在独立分支 `refactor/slim-and-clean` 完成 6 轮等价精简与显式功能退役（相对 `main` 累计 `158 files changed, +3,088 / -33,685`，Python 代码 `100,545 → 70,081` 行，净减 **30.3%**；`src/trivae/` `56,475 → 42,009` 行，净减 **25.6%**），核心 Web UI、导入检索、邮件晚报及现行 `eval@v1/v2` + `eval-rubric-v3` + APFS 隔离工作库保持完整：
  - **Wave 1–5（`ae4b6e0d`、`cc874473`）**：清理死代码与重复逻辑（工具层、SQLite 事务/错误包装、Observability、Conversation、Semantic 索引与评测契约去重），并完整移除 TUI（`src/trivae/interfaces/tui/`、`process_warmup.py`、`textual` / `tqdm` 依赖）。
  - **Wave 6**：移除 CLI 交互聊天（`trivae chat`：`cli/chat.py`、`cli/chat_display.py`、`cli_renderer.py`）、53 个历史一次性实验脚本（`scripts/` 仅保留 `macos/`、`qce-incremental/` 与 3 个现行 `eval@v2` 脚本，将 `verify_capability_bundle` 迁入 [capability_audit.py](../src/trivae/evaluation/capability_audit.py)），以及三块已停用历史评测子系统（`evaluation/benchmark/` + `cli/benchmark.py`、`retrieval_evaluation.py` + `retrieval_annotation.py`、`router_jev.py` + `router_utility.py` + `query/jev_provider.py` + `RouterJevSettings`），同时将 `_git_commit` 及脏工作树拒绝回归迁入 [experiment_manifest.py](../src/trivae/evaluation/experiment_manifest.py) / [test_evaluation_platform.py](../tests/test_evaluation_platform.py) 并同步现行文档与 `verify-trivae` 验收清单。
- 审查与验证：Wave 6 经 3 轮独立只读上下文 Codex `--deep` 审查收敛至 **`0 Important`**（`Found 0 Important, 1 Nit, 0 Pre-existing`，文档 Nit 已一并修正）；`uv run ruff check src tests`、`uv run mypy src`（142 源文件）、`uv run pytest -q`（**890 passed, 1 skipped**）、`pnpm -C web test && pnpm -C web build`（12 文件 / 67 passed + 构建通过）、`uv run trivae eval cases validate evaluation/cases && uv run trivae eval regression` 均退出 `0`。

## 2026-12-02 · 全仓 `test-audit` 测试瘦身、死缝隙清理与测试防膨胀纪律

- 按 7 条模块泳道对全仓测试与历史夹具完成审计瘦身，并在 [AGENTS.md](../AGENTS.md) 增补「测试纪律」（单 Owner 测试文件 + 禁 `TestCase` 继承复用、一次性实验脚本不进默认 CI、禁止留存无回归引用的大快照夹具）：
  - **后端测试与夹具**：`tests/test_*.py` `101 → 70`（-31 文件），`test_*` 声明 `1,098 → 788`（-28.2%），pytest 用例 `1,429 → 1,031`（-27.9%）；清理 `tests/fixtures/` 历史 Prompt/Replay 快照 `-8,281` 行（保留被回归引用的 `archify-low-r2-artifact.json`）；拆断 `StructuredRetrievalTests → LexicalRetrievalTests → CapabilityContractTests` 继承链消除 38 次重复执行；修复 8 处失效/宽泛测试断言（含 `test_evaluation.py` 复用 dict 掩盖后置断言、`test_evidence.py` 截断边界与压缩 Token/provenance 对照、`test_chatgpt_auth.py` 宽泛正则等）。
  - **前端测试与死代码**：`web/tests/` `13 → 12` 文件、`80 → 67` 用例（耗时 `2.46s → 0.99s`），清理 [processSegments.ts](../web/src/components/chat/processSegments.ts) 与 [AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue) 中恒为 `false` 的死参数 `isText` 及 `hasLaterFoldable`。
  - **解锁清理零调用生产缝隙**（净 `-120` 行）：[review.py](../src/trivae/evaluation/review.py)（`JudgeAdapter`/`run_judge`/`add_operational_diff`）、[quality.py](../src/trivae/evaluation/quality.py)（`FAILURE_LABELS`）、[search_messages.py](../src/trivae/capabilities/search_messages.py)（3 个死静态方法）、[application.py](../src/trivae/bootstrap/application.py)（`retrieve_messages`/`aggregate_messages`）、[settings.py](../src/trivae/config/settings.py)（`DeepSeekSettings` 别名）及 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 3 个仅测试重导出；同步更新 [verify.sh](../.agents/skills/verify-trivae/verify.sh)、`scripts/run_prompt_screening.py`（后于 Wave 6 移除）与相关文档节点引用。
- 审查与验证：经 3 轮独立上下文 Codex `--deep` 审查收敛至 **`0 Important`**（首轮拦截并修复 `verify.sh` / `run_prompt_screening.py` 节点、恢复受版本控制的 Gate 2 `benchmark/freeze.py` 与 V1 五轴 `parse_review_v1`、补强 HTTP 429 终态 Trace、多源日期绑定、压缩等价性、Planner 逐路径调用与 `SourcesBlock` 跨实例隔离）；5/5 变异抽检全部 KILLED。
  - `uv run ruff check src tests scripts/run_prompt_screening.py`（退出 0）、`uv run mypy src`（168 文件，退出 0）、`pnpm -C web test && pnpm -C web build`（12 文件 / 67 passed / 构建通过，退出 0）。
  - 分支覆盖率：`83.17% → 83.24% (+0.07 pp)` 语句、`69.02% → 69.01% (-0.01 pp)` 分支、`79.38% → 79.43% (+0.05 pp)` 综合，168 个源码文件无一出现 `> 0.5 pp` 语句回撤；无覆盖率全量 `uv run pytest -q` **1030 passed, 1 skipped in 35.62s**（`real 37.01s`，较基线 `44.50s` 提速 16.8%）。

## 2026-12-01 · 增补单文件规模规范并拆分 4 个主干大文件

- 在 [AGENTS.md](../AGENTS.md) 与 [REVIEW.md](../REVIEW.md) 增补单文件规模与存量防膨胀准则（新建常规生产模块原则上 ≤ 500 行；存量 > 600 行大文件禁止继续塞入独立新功能，按自然职责拆子包且不切碎直线主流程）。
- 在隔离分支 `refactor/split-large-modules` 对 4 个主干巨石文件完成纯结构拆包（保持原导入路径、CLI 入口与测试/实验脚本 patch 契约不变）：
  - `src/trivae/query/evidence.py`（3,603 行）→ `src/trivae/query/evidence/`（8 文件：`__init__.py`、`types.py`、`models.py`、`tool_records.py`、`zero_result.py`、`projection.py`、`finalization.py`、`recovery.py`），同步更新 [overview.md](architecture/overview.md) 链接。
  - `src/trivae/interfaces/cli.py`（2,666 行）→ `src/trivae/interfaces/cli/`（7 文件：`__init__.py`、`parser.py`、`benchmark.py`、`evaluation.py`、`semantic.py`、`chat_display.py`、`chat.py`）。
  - `src/trivae/query/runtime/openai_adapter.py`（2,182 → 1,130 行）→ 拆出 `runtime_projection.py`、`provider_models.py`、`runtime_hooks.py`。
  - `src/trivae/data/storage/sqlite_read.py`（1,738 → 955 行）→ 拆出 `sqlite_read_helpers.py`、`sqlite_readonly_sql.py`、`sqlite_lexical_read.py`；同步更新 `scripts/validate_cjk_unigram_index.py`（后于 Wave 6 移除）源码快照清单，并在 [test_lexical_retrieval.py](../tests/test_lexical_retrieval.py) 补充旧词法库缺 `trivae_derived_meta` 时先报 `LexicalIndexError` 的回归测试。
- 审查与验证：经 2 轮独立上下文 Codex `--deep` 审查收敛至 `0 Important`（第 1 轮拦截并修复 `eval@v2` baseline 引号修复补丁、旧词法索引错误优先级与快照漏存 3 项回归）；`uv run trivae --help`、`uv run ruff check src tests scripts/validate_cjk_unigram_index.py`、`uv run mypy src`（168 源文件）、`eval@v2` baseline/candidate wiring 自检与 `uv run pytest -q`（**1428 passed, 1 skipped**）均退出 0。

## 2026-12-01 · 重构项目文档结构、彻底退场 Trellis 并精简 Agent 指令

- 清理已弃用的 Trellis 残留与过时配置：先在 `HEAD` 创建带注释 Git 标签 `archive/pre-trellis-cleanup` 保留完整历史，随后移除 `.trellis/`（2,019 个跟踪文件）、`.opencode/`、`.archify/`、3 个 Trellis Skill（`.agents/skills/trellis-*`）、与 `AGENTS.md` 重复的 `project-memory` Skill 及本地临时目录 `.zcode/`、`tmp/`；更新 `.codex/config.toml`（项目内 Skill 仅保留 `verify-trivae`）。
- 测试解耦：将测试原本硬编码读取的 `.trellis` 历史工件精简迁入 `tests/fixtures/prompt-policy-audit/` 与 `tests/fixtures/frozen-plan-replay/`，同步更新 `tests/test_prompt_parameter_contracts.py`、`tests/test_prompt_limit_contract.py`、`tests/test_prompt_screening.py`、`evaluation/planner-p1-stability/run_frozen_plan_replay.py`、`evaluation/regressions/archify-temporal-relation.json` 及 `src/trivae/bootstrap/process_warmup.py` 注释。
- 文档分层与指令重构：
  - 重写 [AGENTS.md](../AGENTS.md)（纯中文、去 Trellis 痕迹、增加仓库速查地图与真相源层级，并按用户要求移除常规开发后更新 `interview-docs/` 的约束）。
  - 重组 `docs/` 为 `guides/`、`architecture/`、`evaluation/`、`reference/`、`archive/` 并新增 [docs/README.md](README.md) 总索引；将 2026-10 的 50 条日志拆至 `docs/archive/devlog-2026-10.md`（后于 2026-12-08 归档至 Git 历史），`docs/DEVLOG.md` 改为时间倒序（最新在顶部）；刷新 [PROJECT_STATUS.md](PROJECT_STATUS.md) 与根目录 [README.md](../README.md) 导航（补入 `daily-digest.md`）。
  - 提纯现行指南（`configuration.md`、`qce-auto-import.md`、`semantic-incremental-index.md`、`evaluation/overview.md`），并将 [evaluation/README.md](../evaluation/README.md) 精简为清晰的评测目录地图，消除所有失效 `.trellis` 链接。
- 验证：`uv run pytest -q` **1425 passed / 1 skipped**（39.04s）；`uv run ruff check src tests` 与 `uv run mypy src`（149 文件）通过；`trivae eval cases validate evaluation/cases` 与 `trivae eval regression` 通过；全仓 40 份 Markdown 共 204 条相对链接校验 0 死链。

## 2026-11-22 · 离线 Judge 升级至三正交维度 `eval-rubric-v3`、输入富化与换位盲比

- 审视 4 批共 115 份真实 `eval-rubric-v2`/`v2.1` 评审数据与源码后，定位双维 Judge 的核心局限：`answer_reliability` 承接了 91.5% 诊断（硬事实/引用与归纳克制混扣、在配对改进时互相抵消），分数塌缩于 2/3 分且出现 22% 的 `(4, 2)` 割裂；输入层存在 3 处信息盲区（原始 Unix 毫秒戳、上下文缺发言人显示名、缺 `source_message_id` 与远距离回复目标）及上下文/snapshot 重复膨胀（中位 181.5K 字符）；`needs_adjudication` 触发率 95.6% 失去分流意义；`run_eval_v2_e2e_ab.py` 与 `capability_judge.py` 存在 payload 漂移。
- 落地改动（保持 `eval-rubric-v1`/`v2`/`v2.1` 不可变与完全兼容）：
  - [contracts.py](../src/trivae/evaluation/contracts.py)：`EvaluationReview` 新增可选 `adjudication_priority`（`high`/`medium`/`low`/`none`），兼容历史 JSON。
  - [capability_judge.py](../src/trivae/evaluation/capability_judge.py)：新增三正交维度 `eval-rubric-v3`（`task_satisfaction`、`evidence_grounding`、`epistemic_calibration`，含诚实保护、防割裂封顶与物理证据缺失 `unknown` 边界）、分级 `compute_adjudication_priority`（仅 `high`/`medium` 置 `needs_adjudication=True`）、统一 `build_review_payload`（补齐时区对齐的 `timestamp_iso`、发言人 `sender_display`、群名、同毫秒邻居排序、跨 ±3 窗口远回复目标解析，以及 v3 去重 `evidence_threads` 与精简 `evidence_links`）、以及换位去偏盲比 `eval-pairwise-v1`（`prepare_pairwise_input` / `parse_pairwise_judgment` / `aggregate_position_swapped_pairwise`）。
  - [judge_capability.py](../scripts/judge_capability.py) 与 [run_eval_v2_e2e_ab.py](../scripts/run_eval_v2_e2e_ab.py) 收口至 `build_review_payload`，新增 `--rubric-version eval-rubric-v3`、`pairwise` 子命令及三轴/盲比汇总报告；新增文档 [eval-rubric-v3.md](evaluation/rubric-v3.md) 并更新 `eval-rubric-v2.md`（后归档于 Git 历史）与 [evaluation.md](evaluation/overview.md)。
- 离线验证：新增 3 项回归测试后，全量后端 pytest **1425 passed / 1 skipped**（39.18s），`ruff check src tests scripts` 与 `mypy src`（149 文件）全通过；在 `eval@v2` 全部 45 份已保存真实 `answer_artifact.json` 上干跑 `build_review_payload(..., rubric_version='eval-rubric-v3')` 45/45 通过，输入体积平均缩减 **45.8%**（中位数 `181.5K → 95.4K` 字符），8,033 条线程消息 100% 解析出可读发言人名，恢复关联 125 条回复目标。
- 真实离线重评（复用昨天已保存的 45 份答案，0 Agent 费用，独立目录 `data/evaluation/eval-v2-e2e-20261122/judge-v3` 与 `pairwise-v1`，不覆盖原 v2.1 记录；首轮于 `29/45` v3 + `17/21` pairwise 遇 ChatGPT OAuth `subscription_sharing_usage_limit_exceeded` 干净暂停，额度重置后于 15:18–15:29 断点续跑补齐全部 **45/45 份 `eval-rubric-v3`** 与 **21/21 组 `eval-pairwise-v1`**，合计 87 次真实 Judge 调用，0 解析失败/0 重试；完整汇总存 `data/evaluation/eval-v2-e2e-20261122/report-v3/ab-summary.json`）。全量 45/45 实证（provisional）：
  - **v3 相对 v2.1 的裁判质量与成本改善**：45 次评审输入 Token 从 `2,529,764`（均值 `56,216`）降至 **`1,890,980`（均值 `42,021`，`-25.3%`）**，输出 `54,631` Token；`needs_adjudication` 报警从 `43/45 (95.6%)` 降至 **`27/45 (60.0%)`**（`high: 2, medium: 25, low: 15, none: 3`）；`(4, ≤2)` 跨轴割裂从 **`10/45 → 0/45`**；171 条诊断清晰解耦为 `epistemic_calibration 81 (47.4%)` / `evidence_grounding 77 (45.0%)` / `task_satisfaction 13 (7.6%)`；`evidence_grounding=4` 出现 **9 次**（Baseline 3 → Candidate 6），`cap1-12-agent-tools` 两侧首次真实触发 `unknown` 并标 `high`。
  - **A/B 质量结论（`n=20` 全数值三轴配对；`cap1-12` 两侧 `evidence_grounding=unknown`）**：三轴配对均分全部小幅正向——`task_satisfaction` `2.850 → 2.950`（+0.100，4/14/2）、`evidence_grounding` `2.950 → 3.000`（+0.050，5/11/4）、`epistemic_calibration` `2.550 → 2.600`（+0.050，6/9/5），三轴均 ≥ 3 从 `8/20 → 9/20`；全量已交付（22 vs 23）中等缺陷均值 `2.50 → 2.17`（-13.0%）、`attribution_error` `16 → 11`，但 `epistemic_calibration` 仍是最低短板轴（均分 `2.52–2.59`）且 `unsupported_assertion` 双臂 `33 vs 33` 持平。
  - **全量 21/21 换位盲比 `eval-pairwise-v1`**（42 次调用，输入 `2,719,014`、输出 `32,849` Token）：正反序一致率 **`17/21 (81.0%)`**，拦截 **4 组**位置偏置（`tie_position_inconsistent`）；综合胜负 **Candidate 8 胜 / Baseline 5 胜 / 一致平局 4 / 换位不一致 4**（分轴一致胜负：`evidence_grounding` 7:5、`epistemic_calibration` 7:5、`task_satisfaction` 7:8）。
- 后续：结合 10–12 题人工金标准裁决验证 Judge-Human 一致率，并针对 `epistemic_calibration`（`unsupported_assertion`）推进生成层证据强度/边界约束优化。
## 2026-11-22 · JSON 引号容错与 `eval@v2` 24 题端到端闭环 A/B

- 实测官方 DeepSeek `deepseek-flash` 端点拒绝 `response_format={"type":"json_schema"}`（HTTP 400 `This response_format type is unavailable now`），继续保留 `json_object`。新增 `src/trivae/query/json_repair.py` 并在 `streaming.py`（`QueryStreamAdapter` 仅对字符串值闭合后的非法后继延迟至回合末修复，不可修复时重抛原 `AnswerDeltaParseError`）、`evidence.py`（`finalize_answer_gracefully` 修复后重走 100% 严格 `finalize_answer` 并在 `FinalizationDiagnostics` 显式记 `repaired_unescaped_json_quotes` 与 `normalization_count`）及 `orchestrator.py` 接入；严格 `AnswerArtifactDeltaParser` 与 `finalize_answer` 契约不变。提交 `4cb252d0`，验证全量后端 pytest **1422 passed / 1 skipped**（94.13s）、`ruff check src tests scripts` 与 `mypy src`（149 文件）全通过，并用真实历史 6,037 字符坏样例及 18 项新单测验证。
- 新增 `scripts/run_eval_v2_e2e_ab.py`（`106ed339`），在冻结主库 `frozen-20261028-validated`（864,615 条，rev 98835）上通过两个并发隔离 `EvaluationWorkspace` APFS 克隆完成 24×2 端到端对照（固定 `deepseek-flash`、Prompt B `bef01f27`、7 工具、`128K` context / `32K` shared pool、6 工具轮 / 8 turns、Jev 关），仅对照 Baseline（回滚 `ce553277~1` R2+R6 与关闭 JSON 修复）vs Candidate（当前 `main`）；双臂结束后 APFS 工作库均自动清理。随后以同一 `gpt-plus`（`gpt-6.1-sol / medium`）按 `eval-rubric-v2.1` 交替盲评全部 45 份完整无损 `answer_artifact.json`（0 失败/0 重试）。
- 实测结果（provisional，未人工全量审定）：交付率 `22/24 (91.7%) → 23/24 (95.8%)`（Baseline `cap1-03`/`09`、Candidate `cap1-14` 为 32K 预算准入失败）；Candidate `cap1-07-mcp-skills` 实测触发 4 处未转义引号修复并严格通过 `valid` 校验，盲评获 `4/3`。全量 24 题口径：任务满足度 ≥ 3 从 `19/24 (79.2%)` 升至 `21/24 (87.5%)`（+8.3pp），回答可信度 ≥ 3 与双轴均 ≥ 3 从 `11/24 (45.8%)` 升至 `12/24 (50.0%)`（+4.2pp），新增零缺陷 4/4 答案 `cap1-17-context-cost`。全部已交付（22 vs 23）：task 均分 `3.455→3.522`、rel 均分 `2.500→2.565`、moderate 缺陷 `50→41`（单题均值 `2.27→1.78`，-21.6%）。严格共同交付配对（`n=21`，21/21 触发语义截断）：task `3.429→3.476`（3/15/3）、rel `2.476→2.571`（6/11/4）、双轴均 ≥ 3 `10/21→11/21`、moderate 缺陷 `49→39`（-20.4%），其中 `temporal_or_scope_error` `17→12`（-29.4%）、`omitted_key_information` `6→4`（-33.3%），但 `unsupported_assertion` 持平 `20→20`（主瓶颈已转至生成层外推）。典型案例 `cap1-24-recent-models` 因不再按时间升序挤掉 10 月高分块，由 `2/2` 提升至 `4/3`。
- 资源消耗：Baseline / Candidate Agent 累计输入 `2,427,591 / 2,180,329` Token（-10.2%，cached `686,848 / 633,984`）、输出 `102,752 / 101,109` Token、耗时 `1498.6s / 1492.7s`，按离峰价目估算两臂合计约 US$0.62；45 次 OAuth Judge 累计输入 `2,529,764`、输出 `43,683` Token。私有完整产物留存 ignored `data/evaluation/eval-v2-e2e-20261122/`，脱敏面试闭环报告归档至 `interview-docs/Evaluation端到端闭环对照-20261122.md`。下一步优先治理生成层过度归纳（`unsupported_assertion`）与 32K 预算终止边界（Q6）。

## 2026-11-22 · 筛选构建 24 题 `eval@v2` 并清理废弃候选快照题目

- 在同一冻结快照 `frozen-20261028-validated`（864,615 条消息，revision 98835）上新增 24 题套件 `evaluation/suites/eval-v2.json`（仅身份清单）与本机 ignored 私有包 `data/evaluation/eval-v2-20261122/`：原样保留 `eval@v1` 全部 16 题（`cap1-01@v2`–`cap1-16@v2`），并从原 `capability-user-first-20261028` 余下 15 题中按消息去重与证据质量筛选补充 8 题（`cap1-17@v1`–`cap1-24@v1`），回读冻结库补齐会话名、回复元数据与邻近上下文；淘汰 7 题撞车或证据偏薄候选。
- 清理已废弃或重复的 2026-10-28 候选快照题目：移除受跟踪的 `capability-user-first-candidate-v1.json`、`capability-v2.json`、`evaluation/capability-v2/catalog.json`、`capability-v1.json`、`regression-v1.json`、`evaluation/catalog/curated-v1.json` 及对应两份废弃说明文档，同步更新 `evaluation/README.md`、`docs/evaluation-langsmith.md` 与 `docs/eval-v1.md`；移除本机 ignored 对应废弃/重命名前草稿与 stub 夹具目录。保留 `frozen-20261028-validated` 主快照、`eval@v1` 及其全部历史评测运行/结果，以及测试依赖的 Seed/Benchmark/Planner-Utility 套件。
- 验证：`trivae eval cases validate` 通过 24/24 `eval@v2` 与 13/13 顶层 Seed Case；`audit_evidence` 对冻结主库核验 24/24 Case、78 条来源（73 唯一消息、8 会话）与 546 条上下文全部一致；定向 pytest（`test_evaluation.py`、`test_evaluation_platform.py`、`test_capability_judge.py`、`test_router_utility.py`、`test_cli.py`）80 passed（2.12s）；更新文档链接检查 0 断链；0 模型请求。下一步可推进 JSON 解析容错及 `eval@v2` 端到端对照实验。

## 2026-11-22 · 大规模真实库语义索引增量更新实测

- 新增 `scripts/benchmark_semantic_incremental_large.py`（后于 Wave 6 归档于 Git 历史），通过 `EvaluationWorkspace` 在独立 APFS 克隆工作库（基于主冻结快照 `frozen-20261028-validated`：`864,615` 条规范消息 + `16,621` 条转发、`104,741` 个语义分块）上实测真实日常追增批次 `*_20261028_10*.json`（8 份真实 QCE 导出，接收 `1,555` 条、新增 `1,386` 条、去重 `169` 条、冲突 `3` 条，入库 `0.51–0.80 s`）。全程使用正式 `Qwen/Qwen3-Embedding-0.6B`（Apple M4 16GB `mps:0` `bfloat16`，`batch_size=8`，离线缓存 `HF_HUB_OFFLINE=1`）与真实 `sqlite-vec 0.1.9`，主冻结库、线上库与原始文件均未修改，工作库在结果持久化后已回收。
- 实测增量更新（最终 `866,001` 规范 + `16,728` 转发 = `882,729` 条消息、`104,935` 分块）：仅重切 7 群 35 个时间连通段（`3,601` 条消息、`429` 个受影响分块），移入复用池 `235` 个旧块，实际仅新算 `197` 个 Embedding（28 batches），复用 `104,738` 个旧向量，**向量复用率 / 计算节省率 `99.812%`**。同会话配对下暖模型增量耗时 `223.56 s`（`3.73 min`，其中编码 `142.60 s`、写入 `3.76 s`、转发清单与事务校验等其余开销 `77.20 s`），冷启动 `231.30 s`（`3.86 min`，含模型加载 `10.69 s`）；无变更二次更新 `2.04 s`（0 模型调用）。
- 一致性核验：全库真实流式扫描分块（`132.69 s`）逐字段比对全部 `104,935 / 104,935` 个分块 100% 一致（0 缺失、0 字段差异）；全部 `197` 个新增向量独立重算比对 `float32` 最大绝对误差 `7.42e-09`；`integrity_report` 为 `valid`；真实语义检索烟雾返回 5 条命中（`top_score=0.888338`）并恢复 72 条原文。
- 全量重建对照：在全库流式分块上做 `16 × 64 = 1,024` 块系统分层连续窗口采样（保持真实相邻分块 padding、长输入 `>2048` 隔离与 `sqlite-vec` 写入），实测吞吐 `3.29 chunks/s`（`303.85 ± 110.51 ms/chunk`），外推全库 `104,935` 块暖模型全量重建约 `8.89 h`（95% CI `7.18–10.61 h`，相对暖模型增量约 `143.2×`），与只读核对本机 `auto_import_runs` 历史 78.9 万 / 79.7 万条两次真实全量重建墙钟（`7.94 h` / `7.43 h`）一致。同时识别出本地千级追增为分钟级而非秒级，且 `~62–77 s` 固定开销来自转发清单全库扫描。
- 验证：实测脚本 `ruff check` 与 `py_compile` 通过，端到端完整实跑 exit 0（总时长 `1,252.7 s`）；未修改产品源码。完整报告原存于 `evaluation/experiments/semantic-incremental-large-20261122/report.md`（归档于 Git 提交 `f40839c5`），历史面试口径原存于 `interview-docs/增量语义索引大库实测-简历与面试.md`（已归档于 Git 历史），私有原始 JSON 留存 ignored `data/evaluation/semantic-incremental-large-20261122/benchmark_result.json`。

## 2026-11-09 · 集成已验收改动并修复 CI 前置条件

- 将 QCE 离线修复及恢复记录、验证 Skill 和文档治理移植到 main。容量参数、研究脚本、请求账本和实验产物仍保留在研究分支。
- 复现既有 main CI 缺少 tqdm 导致测试收集失败。补齐 dev 依赖。两项使用替身 Application 的评测 CLI 测试各自配置虚拟密钥。预热回归固定使用 spawn 锁，在默认 fork 的环境也会触发它要验证的 resource tracker 路径。
- Python 3.12 干净开发环境全量 1397 passed / 1 skipped。修正 spawn 复现后，默认 fork 模式下 21 项预热和评测回归通过。Ruff、Mypy、前端 80 项测试、ESLint、构建、Chrome 隔离 E2E 和文档链接检查均通过。浏览器证据保留在本机 ignored `data/evaluation/verify-trivae/main-integration.aOsBcF/`。
- 首次云端运行通过依赖安装，随后确认 Linux runner 不支持本套件的 APFS 与 macOS 行为，普通包安装也没有提供仓库内模型配置和脚本所需的 `.venv`。CI 改用 macOS runner，在仓库内建立 `.venv` 并以 editable 模式安装开发依赖。工作流语法检查通过，本机按同样的目录和安装方式再次验证 1397 passed / 1 skipped，Ruff、Mypy 通过。
- macOS 云端默认解释器未启用 SQLite 扩展加载，导致 sqlite-vec 初始化失败。CI 改用与本机验证一致的 uv 管理 Python 3.12.13 和锁定依赖。本机验证真实 sqlite-vec 加载、工作流 Shell 语法和 27 项相关回归通过。

## 2026-11-09 · 精简当前文档并标清 Trellis 历史边界

- `AGENTS.md` 要求解释现行实现时核对源码和测试；README 与状态页移除重复架构、配置和实验过程，详情指向现行指南与原始记录。后端 Spec 索引去掉过时 Stage 和必读要求，旧任务、ADR、Failure Case、实验结果与回放路径均保留。
- 核对 `limits.py`、`settings.py` 和 SDK Runtime：仓库默认 6 工具轮、8 SDK 回合，显式配置可覆盖，同一回合的多个工具调用只计一轮。旧 Provider 任务的 3 轮和 DeepSeek 默认仅适用于历史设计；现行 profile 默认由 `models.yaml` 选择。核对 `TrivaeApplication.query` → `QueryOrchestrator.run`：Router 返回路径，编排器只为 Planned 调一次 Planner，两路共享 Runtime。
- 查询编排、Runtime、模型配置和 Planner 工程回归共 83 项通过；隔离配置加载确认默认与显式轮数覆盖。564 个受跟踪 Markdown 的本地链接与标题锚点检查修复 1 处失效锚点，未新增坏链；106 处既有缺失图片引用均在原始面试资料。Diff 检查通过，未改产品代码或测试，未调用真实模型。

## 2026-11-09 · 将 Verification Skill 改为真实功能验收

- 根据现有 Codex 已运行上千 pytest、前端 Vitest 和完整代码回归的实际情况，保留旧 `verify.sh` 作为可选固定回归，不再宣称它能验证所有新功能。更新 Skill 选路与 Feature Map。
- 新增 `verify-web.sh` 和 `scripts/fixture_server.py` / `browser_e2e.mjs`。隔离合成 QQ 群数据和临时 SQLite，FastAPI 托管真实 Vue 构建，Playwright 驱动本机 Chrome 选择范围、发送问题、验证带来源的答案、点击原文、从 API 回读持久化 Conversation 和 Trace。只替换 LLM 决策边界，外部浏览器请求被阻止。正向实跑通过，临时数据库清理。
- 负例在合成模型输出中注入伪造引用，浏览器找不到预期的来源，脚本非零退出并留存失败截图。未修改产品源码；新增的 `playwright-core` 是锁定的前端开发依赖，复用本机 Chrome。
- 新增 `verify-agent.sh --run` 真实模型 Smoke 入口，强制额外费用许可、显式 HTTPS Provider 配置、单条合成 Case、最多4模型轮次/2工具轮次、单轮1200输出Token、120秒超时；未实际请求真实 Provider，费用未知，不能当作Benchmark。
- 回归：前端 Vitest 80 passed，ESLint 通过，构建通过；旧 `verify.sh` 的35 pytest和13 Seed Case合同通过。证据在 ignored `data/evaluation/verify-trivae/browser.*/` 和 `run.*/`。

## 2026-11-09 · 增加 Trivae 确定性验证 Skill

- 新增 `.agents/skills/verify-trivae/` 的说明、可执行入口与五项功能地图。复用现有 pytest、SDK 查询链路、ASGI transport 和 Evaluation Case CLI。没有新增测试框架、合成语料副本或产品代码改动。
- 按 Skill 执行锁定依赖安装和完整默认流程，CLI 探测成功，13 个顶层 Seed Case 合同有效，35 个定向测试通过（2.07 秒）。SDK 查询从全文命中补读远距离回复，最终引用绑定到 `qq:100:reply`，并从 SQLite 回读补读 Trace。Web 流协议使用进程内 ASGI 和固定 Runtime。未调用真实模型或运行正式 Benchmark。
- 核对成功运行的日志、JUnit 和临时目录清理。额外用无效 pytest 参数验证失败退出码 4 向上透传，错误日志留存，临时目录已移除。本机证据分别在 `data/evaluation/verify-trivae/run.vMxhTg/` 和 `data/evaluation/verify-trivae/run.aUAKFv/`。

## 2026-11-05 · 补全 11-04 群聊数据与晚报

- 用户要求先完成入库再重发简报。11-04 北京时间自然日结束后，逐群对照 QCE 历史查询和实际导出。10 群共导出 5,086 个唯一消息 ID，覆盖本轮历史查询返回的全部 ID。正式导入完成 10 个批次，新增 4,168 条、重复 918 条（其中 52 个既有 ID 有版本差异，按既有契约保留来源版本）、错误 0。导入后按群、日期和消息 ID 逐项核对无遗漏。核验边界为本轮 QCE 可查记录。
- 等前一轮完成并释放写入锁后运行正式导入，全文和语义索引均完成，退出码 0，待索引工作为空。运行清单、原始文件及核验保留在本机 ignored `data/digests/revised-20261104/`。
- 入库覆盖核验通过后，重做 11-04 自然日晚报。15 个阅读批次及综合完成，读取 5,086 条根消息，汇总 24 个话题。运行 `20261105-000327-c3f271a7` 于 00:13:30 获 SMTP 接受。邮件状态已记录，回执保留在本机，收件箱到达未核验。

## 2026-11-04 · QCE 离线空导出与新群接续

- 恢复后的自然调度实际运行：10:00 导出 752 条、入库新增 691 条，22:00 的 8 份 JSON 均为空。NapCat 日志记录 01:40:47 登录失效、01:40:48 转为离线；QCE 的 HTTP 鉴权仍成功，历史查询能读到离线前的缓存，`/api/system/info` 明确返回 `napcat.online=false`。22:01 已派发晚报，前两批完成，第三批模型调用报 `ConnectError`，状态为 `generation_failed`，未提交邮件。
- 导出入口检查实际 NapCat 在线状态，离线立即报错，保留水位。使用当前离线 QCE 实跑确认退出 1，未提交导出任务。核验 8 个离线前的成功任务及原始 JSON 后，将本机水位恢复至 11-03 23:19:34；原状态备份留在本机。两个新群已加入本机调度，分别从最后入库消息接续。只读预览确认 10 群待补窗口。
- 新增隔离回归覆盖群级起点优先级及 QCE 可鉴权但 QQ 离线时水位不变；导出与调度定向测试 33 passed / 1 skipped，全量 1404 passed / 1 skipped，Ruff 和 Mypy（148 源码文件）通过。
- 用户手动登录后，QCE 返回 `napcat.online=true`。通过既有 LaunchAgent 补采 10 群，导出 83,309 条、入库新增 82,557 条，10 个入库批次完成且错误 0。原 8 群的补采中有 151 条落在 22:00 空导出时间窗内；两新群分别新增 19,564 和 62,738 条。全文索引已更新，语义索引仍在运行。
- 历史补采用于检索，本次晚报按北京时间 11-04 00:00 至补采截止 23:00:17 生成，复用正式快照读取、来源校验、交付锁和 SMTP 状态。运行 `20261104-232314-66b947b6` 的 10 批与综合均完成，覆盖 918 条根消息、筛选 6 个话题，23:25:57 获 SMTP 接受；收件箱到达未核验。
- 晚报发出后复核当天异常密度：NapCat 当次日志在 01:40 明确离线，随后至 23:14 新进程启动前无新消息接收记录。重连后的首次导出仍低估覆盖，23:30 用同一 01:40:48 至 21:45:01 窗口逐群核对，QCE 历史查询合计 3,569 条、Canonical 仅 215 条。QCE 日志显示历史查询按消息序列补缺；单群同窗隔离重导也成功返回 1,121 条，与文件条数一致。未以隔离验证改写原导出水位或日报状态。

## 2026-11-04 · 恢复群聊晚报自动化

- 排查确认 `com.trivae.import-once` 与 `com.trivae.daily-digest` 的 plist 仍安装且未禁用，但两个 LaunchAgent 均未加载；最后成功导入为 10-29 22:05，最后一封成功邮件为 10-29 22:29。QCE 本机接口可连通，但采集脚本所用令牌已过期，`GET /api/tasks` 返回 403 `TOKEN_EXPIRED`。用户在 QCE 控制台更新后，接口返回 HTTP 200。未启动或登录 QQ。
- 先加载独立 digest worker，再加载 import worker。8 群增量导出全部完成；正式导入状态 `completed`、exit 0：246 个输入文件共收到 1,036,473 条，新增 21,520 条、错误 0、部分/失败批次 0、待索引 0。词法索引完成 917,499 条全量重建；语义索引与现有模型及 chunker identity 一致，按增量模式完成，生成 2,730 个 embedding、复用 106,397 个 chunk，耗时约 25 分钟。没有全量重建语义库。
- 语义索引完成时已过午夜，导入入口的 22 点后 dispatch 条件没有触发；检查确认 11-03 日期未发送后，显式运行 `digest run --delivery-day 2026-11-03`。43/43 阅读批次和最终综合均成功，运行 `20261104-000710-7e037d8d` 于 11-04 00:32:12 获 SMTP `sent` 确认，推进至 revision 133514；发件箱外的收件确认未核验。报告、原文清单及 Trace 留在 ignored `data/digests/20261104-000710-7e037d8d/`。
- 最终状态：两个 LaunchAgent 均已加载；导入任务 last exit code 0，未运行中的 worker 保持已加载以接收日历触发。下一步观察恢复后的自然 10:00/22:00 周期；本轮补发成功不冒充自然周期验收。
