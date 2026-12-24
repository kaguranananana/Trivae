# Trivae 开发增量日志

本文件按**时间倒序（最新条目在顶部）**记录 2026-11 起的实质性开发、调试与评测结果，用于跨会话快速接力。当前能力与限制见 [PROJECT_STATUS.md](PROJECT_STATUS.md)；2026-10 及更早期的日志与 Trellis 历史均保存在 Git 历史与标签 `archive/pre-trellis-cleanup`。

记录原则：仅记录真实落地改动、实际验证命令/结果与下一步；闲聊或琐碎修改不写入；不把历史待办自动视为当前计划。

## 2026-12-24 · 动态拉取各模型思考强度与服务商原生默认（移除静态档位子集与人为默认值）

- **需求与根因**：此前 [model_capabilities.py](../src/trivae/config/model_capabilities.py)、[runtime_control.py](../src/trivae/config/runtime_control.py) 与 [contracts.py](../src/trivae/interfaces/web/contracts.py) 静态写死仅 4 个型号的思考强度子集（如 ChatGPT 仅 `medium`/`high`、API 仅 `deepseek-flash`），且硬编码 `deepseek-flash` 人为默认档位 `low`；导致其他已配置模型在网页中完全无法选择思考强度，已支持的 `low` / `xhigh` / `max` / `ultra` / `persistent` 等档位也无法使用。
- **落地内容**：
  - **统一拉取与协议校验**：在 [model_capabilities.py](../src/trivae/config/model_capabilities.py) 新增 `extract_model_reasoning_capabilities_status`（兼容 ChatGPT `supported_reasoning_levels`/`default_reasoning_level`、DeepSeek `effort.supported_levels`/`default_level` 与规范格式，区分「未提供能力字段」与「明确声明空列表」），移除静态子集限制与 `deepseek-flash` 人为 `low` 默认，仅保留旧版未同步配置的安全兼容回退；[chatgpt.py](../src/trivae/auth/chatgpt.py) 的 `list_models()` 保留完整 `supported_reasoning_efforts`（含显式空列表）、`default_reasoning_effort` 与 `context_window`；[models.py](../src/trivae/config/models.py) 新增可选 `capabilities` 字段；[settings.py](../src/trivae/config/settings.py)、[runtime_control.py](../src/trivae/config/runtime_control.py)、[contracts.py](../src/trivae/interfaces/web/contracts.py)、[chatgpt_responses.py](../src/trivae/query/runtime/chatgpt_responses.py)（含实时目录校验）、[openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py)（`Reasoning.model_construct` 透传动态档位）与 [model_completion.py](../src/trivae/query/runtime/model_completion.py) 统一按拉取能力校验，未显式覆盖时不注入人为 `reasoning_effort`。
  - **保存自动拉取与批量同步**：新增 [admin_model_capabilities.py](../src/trivae/interfaces/web/admin_model_capabilities.py)，并在 [admin_model_probe.py](../src/trivae/interfaces/web/admin_model_probe.py) 与 [admin_models.py](../src/trivae/interfaces/web/admin_models.py) 中扩展 `/api/admin/models/discover` 返回 `model_capabilities`、保存模型时自动拉取并写入 `capabilities`、新增带乐观锁 `revision`、`auth` 与 `chatgpt_auth_epoch()` 双重校验的 `POST /api/admin/models/sync`，并在 `GET /api/models` 投影每模型实际 `effective_reasoning_effort`。
  - **前端模型选择器与后台配置**：更新 [ModelPicker.vue](../web/src/components/composer/ModelPicker.vue)（展示全部拉取档位、遵循后端 `effective_reasoning_effort` 与模型原生默认、切模型不注入人为默认、将 `localStorage` 升级至 v2 丢弃旧自动缓存档位）、[AdminModelsTab.vue](../web/src/components/admin/AdminModelsTab.vue)（通道思考强度默认「跟随模型默认」且可随时清空覆盖、新增「同步思考强度」按钮并在模型卡片/发现列表中展示拉取档位）及 [configuration.md](guides/configuration.md)。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep` 两轮审查（第 1 轮 6 项 Important + 1 项 Nit、第 2 轮 2 项终轮边界均逐一根因修复并补回归）。最终复验通过：`ruff check src tests`、`mypy`（200 文件）、受影响 11 组 pytest **228 passed**（含 `test_repo_guardrails.py`；此前全量 `pytest` **1,162 passed, 1 skipped**，仅存量 `tests/test_web_search.py::_fake_deliver` 缺 `on_progress`）、`pnpm -C web lint && test && build`（**122 passed**）、`.agents/skills/verify-trivae/verify-web.sh --only chat,admin-models`（10 张桌面/移动端截图目检通过）及 `.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol` `trace-1a7a3eae68714be3a298a412d249ee7d` 与 `deepseek-flash` `trace-96173413ceee4995a8116061eccf0520` 均 `valid`）。无数据库迁移；回滚方式：`git revert` 本提交，并恢复云端旧版应用文件、`web/dist` 与完整 `data/models.yaml` 备份（含 `channels` 与 `capabilities`）。

## 2026-12-23 · 统一 Chat Completions 单次补全为标准 SSE 流式聚合（根治第三方网关 120s HTTP 524）

- **根因排查（云端日报 `preview-20261223-223836-190021` 连续 HTTP 524）**：
  - 云端切用 `openai-compatible` 模型 `deepseek-v4.1-flash`（`https://api.megaseek.dev/v1`，位于 Cloudflare 后）跑预览日报时，单批深度思考消耗近万 `reasoning_tokens`、总耗时超过 120 秒；而 [provider_models.py](../src/trivae/query/runtime/provider_models.py) 的 `complete_chat_text` 与 [model_completion.py](../src/trivae/query/runtime/model_completion.py) 的 `_complete_api_key` 仍使用非流式 `chat.completions.create()`，在全部思考与正文生成完毕前不返回任何字节，必然触发 Cloudflare `120s` Proxy Read Timeout（HTTP 524）。
- **通用修复（不按模型/平台特化）**：
  - 在 [provider_models.py](../src/trivae/query/runtime/provider_models.py) 抽出共享 `collect_chat_completion_stream`（标准 `stream=True` SSE 聚合，仅对官方 OpenAI 附加 `stream_options.include_usage=True`，第三方按 SDK 同口径省略）；统一覆盖 `complete_chat_text`（日报、Router/Planner、证据校准、空白恢复、模型连通测试与记忆蒸馏）与 [model_completion.py](../src/trivae/query/runtime/model_completion.py)（评测裁判），并在 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 的 `completion_request_projection` 如实标注 `stream: True`。
  - 统一边界保护：消费流时无论成功或异常均关闭底层流，保留思考分片保活与末尾空 `choices` 的 `usage` 分片；对无异常静默 EOF 缺失 `finish_reason` 抛出 `ChatStreamInterruptedError`（`stream_completed=False`）拒绝把残缺文本判为成功，并将 `OpenAIError` / `httpx.HTTPError` / `JSONDecodeError` / `UnicodeDecodeError` 统一收口为带脱敏 `transport` 的 `CompletionProviderError`。
- **审查与验证**：经 Medium 级 `~/.agents/skills/codex-review/run-review.sh` 两轮审查（第 1 轮 1 项 Important + 1 项 Nit 均根因修复并补真实 `AsyncOpenAI` + `httpx.MockTransport` SSE 集成测试，第 2 轮 `No issues found.`）。复验通过：`ruff check src tests`、`mypy`（201 文件）、受影响 7 组 pytest **145 passed**（含 `test_repo_guardrails.py`，此前全量 `pytest` **1,153 passed, 1 skipped**，仅 1 项 `main` 存量 `tests/test_web_search.py::_fake_deliver` 缺 `on_progress`）、`.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol`，`valid`，`trace-055649545ea142978e5d60823e0f9f36`）及云端上线后真实 `deepseek-v4.1-flash`（`api.megaseek.dev`）流式补全实测（`status_code=200`, `chunk_count=4`, `finish_reason=stop`, `stream_completed=true`）。
- **日报多批上游临时限流/断流自动退避重试**：
  - 针对多批日报在第三方网关偶发 `HTTP 429`（`Too many requests right now`）或流中途 `upstream stream error (server_error)` 即整体中断的问题，在 [completion.py](../src/trivae/query/completion.py) 抽出跨 Provider 共享配额终态错误码 `QUOTA_TERMINAL_ERROR_CODES`（供 [chatgpt_responses.py](../src/trivae/query/runtime/chatgpt_responses.py) 与 [contracts.py](../src/trivae/digest/contracts.py) 共用），在 [contracts.py](../src/trivae/digest/contracts.py) 与 [generator.py](../src/trivae/digest/generator.py) 增加通用指数退避重试（默认 `5s → 15s → 30s`，优先尊重 `Retry-After` 数值头并向进度条上报重试提示），仅对临时 `429` / `5xx` / 中途断流重试，对鉴权、余额不足、配额耗尽（含 `usage_limit_reached`）与 `stops_inference=True` 立即失败不等待。
  - **省略日报人为 `max_tokens` 上限**：云端 9/9 批全部完成后，最后综合阶段（26 候选）因 `deepseek-v4.1-flash` 思考耗尽 16,384 上限触发 `finish_reason=length`；在 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 支持 `max_tokens_override="omit"`，由 [bootstrap/digest.py](../src/trivae/bootstrap/digest.py) 对日报各阶段省略 `max_tokens`，交由各模型原生输出上限控制（与 `chatgpt-plan` 一致）。
  - 经 Medium 级 Codex Review 均 `No issues found.` 通过；`ruff`、`mypy`（201 文件）、`pytest`（1,155 passed + 96 passed）与云端真实 26 候选综合实测通过。无数据库或配置迁移；回滚方式：`git revert` 本提交并恢复云端受影响应用文件备份后重启服务。

## 2026-12-23 · Mac 云端入口支持一次激活后浏览器持久化免密直开

- **需求与改动**：
  - [cloud.mjs](../scripts/macos/cloud.mjs)：保留 `http://trivae.localhost:18710` 严格来源+端口隔离（`localStorage` + `X-Trivae-Session`，永不写入/接受本地 Cookie）及 `Host` / `Origin` / `Sec-Fetch-Site` 校验，将单次内存会话升级为 `0600` 原子落盘的 `~/.config/trivae/cloud/sessions.json`（含 365 天服务端过期校验、最多 16 个浏览器会话、多标签与 `/digests` 直开支持、登出仅撤销当前浏览器并跨标签 `storage` 同步重载销毁内存对话状态，落盘失败返回 503 JSON 并保留原会话）。
  - [AdminConsole.vue](../web/src/components/admin/AdminConsole.vue)：`checkAuth()` 失败时清空旧 `authStatus`、`handleLogout()` 捕获登出失败并展示错误提示而不丢失当前登录态；同步更新 [cloud.test.mjs](../scripts/macos/cloud.test.mjs)、[AdminConsole.test.ts](../web/tests/AdminConsole.test.ts) 与 [cloud-access.md](guides/cloud-access.md)，并将本机 `Trivae 云端.app` 改为打开系统默认浏览器而非写死 Chrome。
- **审查与验证**：经 Medium 级 `~/.agents/skills/codex-review/run-review.sh` 两轮独立审查（第 1 轮 2 项 Important + 2 项 Nit 均逐一根因修复，第 2 轮 `No issues found.`）。复验通过：`node --test scripts/macos/cloud.test.mjs`、真实 Chrome 跨端口隔离与双标签登出集成验证（`REAL_CHROME_CLOUD_GATEWAY_PASS`）、`pnpm -C web lint && test && build`（**119 passed**）、`uv run pytest -q tests/test_repo_guardrails.py`（3 passed）与 `.agents/skills/verify-trivae/verify-web.sh --only admin-overview`（`BROWSER_E2E_PASS`，桌面截图目检通过）。无数据库结构变更；回滚方式：`git revert` 本提交，恢复 Mac 侧 `~/.config/trivae/cloud/cloud.mjs` 备份、清理 `sessions.json` 并重载 LaunchAgent，同时恢复云端 `web/dist` 备份。

## 2026-12-23 · 第三方 OpenAI 兼容模型配置升级（解耦 `data/models.yaml`、`/models` 自动拉取、保存前测试与 `reasoning_effort=null` 修复）

- **需求与改动**：
  - **第三方兼容修复**：在 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py)、[provider_models.py](../src/trivae/query/runtime/provider_models.py) 与 [model_completion.py](../src/trivae/query/runtime/model_completion.py) 中仅当模型存在明确推理档位时才发送 `reasoning_effort`，避免向第三方 OpenAI 兼容网关发送 `"reasoning_effort": null`。
  - **解耦用户模型目录**：在 [models.py](../src/trivae/config/models.py)、[settings.py](../src/trivae/config/settings.py)、[runtime_control.py](../src/trivae/config/runtime_control.py)、[runtime_manager.py](../src/trivae/bootstrap/runtime_manager.py)、[application.py](../src/trivae/bootstrap/application.py)、[digest.py](../src/trivae/bootstrap/digest.py)、[memory_cli.py](../src/trivae/interfaces/memory_cli.py) 与 Web 路由中将默认模型目录解耦至数据库同级 `data/models.yaml`（`ModelCatalog.source_path` 绑定密钥同级解析）；[admin_models.py](../src/trivae/interfaces/web/admin_models.py) 仅在最终原子提交时由只读模板按需迁移已引用密钥并落盘 `data/models.yaml`（失败全量清理临时文件与新密钥，拒绝默认写路径指向仓库模板，显式软链接按解析后真实路径原子更新）。
  - **常见 AI 应用配置体验**：新增 [admin_model_probe.py](../src/trivae/interfaces/web/admin_model_probe.py) 提供 `POST /api/admin/models/discover`（拉取 OpenAI 兼容 `/models` 或 ChatGPT 订阅列表）、`POST /api/admin/models/check` 草稿预检（支持脱敏 HTTP 401/403/404/429 分类提示，换地址禁止复用旧密钥）及新增留空配置名自动生成唯一 ID；更新 [AdminModelsTab.vue](../web/src/components/admin/AdminModelsTab.vue)、[admin.ts](../web/src/api/admin.ts)、[admin.css](../web/src/styles/admin.css)、[README.md](../README.md) 与 [configuration.md](guides/configuration.md)，并绑定请求序列与草稿签名防止过期响应或修改凭据后的状态残留。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep` 两轮独立审查（第 1 轮 4 项 Important + 2 项 Nit、第 2 轮 2 项终轮回归边界均已逐一根因修复并补回归）。最终验证通过：`ruff check src tests`、`mypy`（201 文件）、受影响 6 组 pytest 回归 **126 passed**（此前全量 `pytest` **1,151 passed, 1 skipped**，仅 1 项 `main` 存量 `tests/test_web_search.py::_fake_deliver` 缺 `on_progress`）、`pnpm -C web lint && test && build`（**118 passed**）、`.agents/skills/verify-trivae/verify-web.sh --only admin-models` 与编辑器桌面/移动端截图目检（`overflow=0`）及 `.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol`，`valid`，`tools=["lexical_search", "get_message_context"]`，`trace-58b996085f634945b8dfb593474b9d2d`）。无数据库结构变更；回滚方式：`git revert` 本提交并恢复云端旧版应用文件与 `web/dist`（若上线后已在 `data/models.yaml` 新增模型或分群绑定，回滚旧版前需将 `data/models.yaml` 与 `.trivae-keys/` 同步回旧版读取位置或清理对应分群 `model_id`）。

## 2026-12-23 · 日报生成实时进度条与耗时展示

- **改动内容**：在 [generator.py](../src/trivae/digest/generator.py) 与 [bootstrap/digest.py](../src/trivae/bootstrap/digest.py) 新增可选 `on_progress` 回调（上报读取快照、逐批阅读当前群名/批次、已复用批次数、综合候选整理、排版落盘与发信阶段）；[admin_digest.py](../src/trivae/interfaces/web/admin_digest.py) 在 `GET /api/admin/digests/status` 的 `job.progress` 中暴露实时进度并在任务结束时清空；[DigestView.vue](../web/src/components/digest/DigestView.vue) 与 [style.css](../web/src/style.css) 渲染百分比进度条（外部/启动期走滑动动画）、当前群与批次/复用进度及 1 秒跳动耗时。
- **验证**：`ruff check src tests`、`mypy`（200 文件）、全量 `pytest -q`（**1,149 passed, 1 skipped**）、`pnpm -C web lint && test && build`（**116 passed**）及隔离 `/digests` 桌面/移动端进度条截图目检通过。无数据库迁移；回滚方式：`git revert` 本提交并恢复云端旧版应用文件与 `web/dist` 备份。

## 2026-12-23 · 日报体验与筛选升级（可编辑阅读偏好、两档群优先级、跨群汇总速递、预览续跑与顶部降噪）

- **需求与根因**：此前日报存在 4 类体验痛点：(1) 缺少可编辑阅读偏好与负面清单，普通群冷门软件/游戏个案排查与求职焦虑吐槽容易混入；(2) 全链路按 QQ 群号排序，无法将高干货群置顶并分级筛选；(3) 通知型入口（如多家公司内推链接）被迫逐条单卡展示，无法跨群合卡；(4) 预览失败缺少前端续跑入口，且 `/digests` 加载时默认展开全部历史报错记录。
- **落地内容**：
  - **控制面与两档优先级**：[runtime_control.py](../src/trivae/config/runtime_control.py)、[admin_routes.py](../src/trivae/interfaces/web/admin_routes.py) 与 [admin_ops.py](../src/trivae/interfaces/web/admin_ops.py) 新增 `digest.preferences`（纯文本阅读偏好，上限 4000 字）与分群两档 `onebot.groups[*].digest_priority`（`priority` / `normal`），并提供 `priority_digest_session_ids()`；后台 [AdminGroupsTab.vue](../web/src/components/admin/AdminGroupsTab.vue) / [AdminGroupRow.vue](../web/src/components/admin/AdminGroupRow.vue) 新增对齐的「重点关注」热更新切换列。
  - **日报引擎与通用合卡**：抽出 [prompts.py](../src/trivae/digest/prompts.py)、[validation.py](../src/trivae/digest/validation.py) 与共享分类函数 `classify_digest_item`（[contracts.py](../src/trivae/digest/contracts.py)）。重点关注群优先分批精读，普通群始终按严审门槛过滤，并支持在综合阶段将同类通知/入口清单跨群合并为单张紧凑汇总卡（显式 `merged=true`，普通条目仍严禁跨群，所有条目均强制原文连续摘录核验）；[generator.py](../src/trivae/digest/generator.py) 与 [render.py](../src/trivae/digest/render.py) 按「重点关注群 → 跨群汇总速递 → 普通群」确定性排序，且 `report.json` 仅保留实际被引用的重点群、公开只读接口 [digest_routes.py](../src/trivae/interfaces/web/digest_routes.py) 不暴露完整重点群配置集合。
  - **预览续跑、进度统计与页面降噪**：[sqlite_digest.py](../src/trivae/data/storage/sqlite_digest.py)、[admin_digest.py](../src/trivae/interfaces/web/admin_digest.py) 与 [validation.py](../src/trivae/digest/validation.py) 补齐 `preview_meta.json` 持久化、无需 SMTP/正式锁的预览断点续跑、与续跑共用校验真源的已完成批次数统计（含 `stage_verified` 标记与旧版批内作用域复验）及 `POST /api/admin/digests/{run_id}/dismiss` 忽略失败任务；[DigestView.vue](../web/src/components/digest/DigestView.vue) 默认收起历史任务报错面板改为单行待处理提示条、新增内联「阅读偏好」编辑区、`white-space: pre-line` 清单换行与跨群合卡全群追问。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep` 两轮审查（第 1 轮 4 项 Important + 2 项 Nit 全部根因修复；第 2 轮发现 `count_completed_batches` 在旧版续跑与首批跨批引用失败两类边界偏差，已按批内作用域复验修复并补回归）。最终复验通过：`ruff check src tests`、`mypy`（200 文件）、全量 `pytest -q`（**1,147 passed, 1 skipped**）、`pnpm -C web lint && test && build`（**116 passed**）、`.agents/skills/verify-trivae/verify-web.sh --only admin-groups`（桌面/移动 2 张截图目检无偏移溢出）与隔离 `/digests` 桌面/移动端 3 态截图目检（`overflow=0`）。无数据库迁移；回滚方式：`git revert` 本提交并恢复云端旧版应用文件与 `web/dist` 备份。

## 2026-12-23 · 修复 `chatgpt-plan` 长流式 `keepalive` 报错与日报断点续跑修订漂移/过时任务守卫

- **根因排查（云端日报连续失败）**：
  1. 云端以 `gpt-6.3-astra` 运行近 24 小时预览（`preview-20261223-003903-238741`）在前 8 批全部成功后，第 9 批耗时 31s 收到服务端 SSE 保活帧 `{"type": "keepalive"}`，[chatgpt_responses.py](../src/trivae/query/runtime/chatgpt_responses.py) 将其送入 OpenAI SDK 严格判别联合导致 `MALFORMED_STREAM` 中断。
  2. 正式日报断点续跑在 [generator.py](../src/trivae/digest/generator.py) 对比包含全局 `canonical_revision` 的 `inventory.json`，在 OneBot 持续采集新消息的云端环境下，全局修订秒级递增必然触发「日报数据快照已经变化」；同时旧版对同一天已被替代的历史失败记录、跨日待发邮件及已落后水位的旧任务未统一拦截，造成前端显示多个误导性「继续生成」。
- **修复内容**：
  - [chatgpt_responses.py](../src/trivae/query/runtime/chatgpt_responses.py)：新增严格 `_KeepaliveEvent`（`extra="forbid"`，仅接受 `type="keepalive"` 及可选非负整 `sequence_number`），校验通过后跳过并计入 `observation["keepalive_events"]`；非法载荷仍报 `MALFORMED_STREAM`，仅心跳无 `response.completed` 仍报 `STREAM_INTERRUPTED`。
  - [contracts.py](../src/trivae/digest/contracts.py)、[sqlite_digest.py](../src/trivae/data/storage/sqlite_digest.py)、[generator.py](../src/trivae/digest/generator.py)、[bootstrap/digest.py](../src/trivae/bootstrap/digest.py)：`DigestSnapshot` 与 `inventory.json` 持久化 `after_revision`，`read_digest_snapshot` 新增 `through_revision` 上界锁定，续跑按原快照修订读取并保留原水位（新消息不丢失，窗口内补录/变动仍严格拒绝）；抽出单一真源 `non_resumable_reason` + `read_saved_inventory_bounds`，在 Web（[admin_digest.py](../src/trivae/interfaces/web/admin_digest.py)）与 CLI 统一拦截跨日待发互斥、同日新运行/已发送替代、水位漂移与缺失/损坏清单；[DigestView.vue](../web/src/components/digest/DigestView.vue) 的「待处理」徽章仅计入真实可执行 `can_resume || can_send` 的任务。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep` 两轮审查（第 1 轮 2 项 Important + 1 项 Nit 全部根因修复并补回归，第 2 轮 `No issues found.`）。复验通过：`ruff check src tests`、`mypy`（198 文件）、全量 `pytest -q --tb=short -rs`（**1,141 passed, 1 skipped**）、`pnpm -C web lint && test && build`（**116 passed**）、`.agents/skills/verify-trivae/verify-agent.sh --model gpt-6.3-astra`（`valid`，15,203ms，`trace-e0a0c8ad740545b49ace3773f3b46e07`）及隔离 `/digests` 桌面/移动端 Chrome 截图目检（`overflow=0`、`1 待处理`）。无数据库迁移；回滚方式：`git revert` 本提交并恢复云端旧版应用文件与 `web/dist` 备份（旧版不识别新增 `after_revision` 字段，回滚后相关中断任务需重新生成）。

## 2026-12-23 · 日常运维能力集中到 Web UI（日报任务中心、向量重建/续建、模型测试/删除、Trace 导出与导入诊断）

- **需求与设计**：将日常仍需在终端触发的高频运维操作集中到 Web UI（长期记忆蒸馏按用户要求暂缓），同时保持 CLI 与 Web 共享单一真相源与跨进程互斥边界。
- **落地内容**：
  - **每日日报任务中心**：在 [bootstrap/digest.py](../src/trivae/bootstrap/digest.py) 抽出 CLI 与 Web 共用的 `resume_and_deliver_report`、`deliver_existing_report`、`probe_digest_lock_busy` 及 `run_daily_digest(..., scheduled=...)` 定时放行检查；在 [runtime_control.py](../src/trivae/config/runtime_control.py) / [runtime_control_store.py](../src/trivae/config/runtime_control_store.py) 新增向后兼容的 `digest.schedule_paused`；新增 [admin_digest.py](../src/trivae/interfaces/web/admin_digest.py)（`/api/admin/digests/status|preview|run|{run_id}/resume|{run_id}/send`，严格隔离 `.env.digest` 不回落 `.env.alert`，预览不占正式交付锁，复用 `_report_day` 对齐日期口径）与 [DigestView.vue](../web/src/components/digest/DigestView.vue) 日报控制栏（一键预览、正式生成发信、应用层定时放行开关、自动轮询区分本地/外部任务与前后快照变化、中断续跑与补发邮件）。
  - **向量索引重建/续建与跨进程写锁**：新增 [semantic/lock.py](../src/trivae/retrieval/semantic/lock.py) 在 [builder.py](../src/trivae/retrieval/semantic/builder.py) 入口统一 CLI/定时任务/Web 写互斥；[admin_ops.py](../src/trivae/interfaces/web/admin_ops.py) 的 `SemanticUpdateRunner` 扩展 `update`/`rebuild`/`resume` 三模式且全部在 `read_snapshot()` 内构建+校验（同步修正 `reused_chunk_count`/`embedding_count` 统计字段）；[AdminOverviewTab.vue](../web/src/components/admin/AdminOverviewTab.vue) 新增断点续建、带二次确认的全量重建、外部构建互斥禁用以及日报/掉线巡检/联网检索状态摘要。
  - **模型配置、Trace 导出与导入诊断**：[admin_models.py](../src/trivae/interfaces/web/admin_models.py) 与 [admin_routes.py](../src/trivae/interfaces/web/admin_routes.py) 支持单模型连接测试（`POST /api/admin/models/check` 可选 `profile_id`）、带共享 `models_catalog_lock` 目录锁与引用保护（含旧部署无凭据 `TRIVAE_MODEL_ID` 与单群覆盖）的模型删除及无引用密钥清理、`GET /api/admin/traces/{trace_id}/export` 文本导出与 `GET /api/admin/imports/diagnostics` 历史导入批次诊断；同步更新 [AdminModelsTab.vue](../web/src/components/admin/AdminModelsTab.vue)、[AdminTracesTab.vue](../web/src/components/admin/AdminTracesTab.vue)（`fetch` + `Blob` 下载兼容 Mac 代理）、[AdminSetupTab.vue](../web/src/components/admin/AdminSetupTab.vue)、[PROJECT_STATUS.md](PROJECT_STATUS.md) 与 [daily-digest.md](guides/daily-digest.md)。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep` 两轮审查（第 1 轮 8 项 Important + 2 项 Nit + 1 项 Pre-existing，第 2 轮 2 项 Important + 1 项 Nit），全部逐一根因修复并补齐回归测试（[test_admin_ops_consolidation.py](../tests/test_admin_ops_consolidation.py)、[DigestView.test.ts](../web/tests/DigestView.test.ts)、[AdminConsole.test.ts](../web/tests/AdminConsole.test.ts)）。最终复验通过：`ruff check src tests`、`mypy`（198 文件）、全量 `pytest -q --tb=short -rs`（**1,133 passed, 1 skipped**）、`pnpm -C web lint && test && build`（**115 passed**）、全范围 Chrome E2E `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，15 张截图目检通过）及隔离 `/digests`（桌面+移动端）与 `/admin?tab=setup` 导入诊断截图目检（`overflow=0`）。无数据库迁移；回滚方式：`git revert` 本提交并恢复云端旧版应用文件、`web/dist` 及 `config/models.yaml` + `.trivae-keys` 备份。

## 2026-12-22 · 后台每日日报模型独立配置与 ChatGPT 订阅账号一键热切换

- **需求与设计**：解决此前每日日报模型写死在 systemd `--model` 参数、且 ChatGPT 订阅多账号切换需在终端跑 CLI 并重启桥接/进程的问题，在 `/admin?tab=models` 统一整合每日日报模型配置与 ChatGPT 订阅账号管理（同时支持本机直连与 Mac 反向桥接）。
- **落地内容**：
  - **每日日报模型独立配置**：在 [runtime_control.py](../src/trivae/config/runtime_control.py)、[models.py](../src/trivae/config/models.py) 与 [admin_models.py](../src/trivae/interfaces/web/admin_models.py) 新增 `channels.digest_model_id`（未指定时跟随网页模型并从 `models.yaml` 省略 `null` 键保持旧版兼容）；[bootstrap/digest.py](../src/trivae/bootstrap/digest.py) 改为按 `CLI --model` → `channels.digest_model_id` → `channels.web_model_id` → `defaults.web` 解析；移除 [trivae-daily-digest.service](../deploy/systemd/trivae-daily-digest.service) 的 `--model deepseek-flash` 硬编码；[AdminOverviewTab.vue](../web/src/components/admin/AdminOverviewTab.vue) 与 [AdminModelsTab.vue](../web/src/components/admin/AdminModelsTab.vue) 新增每日日报模型选择器、生效摘要与标签。
  - **Web 后台 ChatGPT 订阅账号管理与无感热切**：
    - [chatgpt.py](../src/trivae/auth/chatgpt.py) 新增持久化单调 `auth_generation` 与非阻塞 `async_select_account`（复用 `async_locked` 防止与令牌刷新并发死锁）；
    - [chatgpt_bridge.py](../scripts/macos/chatgpt_bridge.py) 新增 `/auth/status`、`/auth/select`、`/auth/login`（异步唤起 Mac 系统浏览器授权）与 `/auth/logout`（严格校验 JSON，非空非法 JSON 统一返回 400），`/health` 暴露持久化 `auth_generation` 与 `active_account`，`/v1/models` 返回绑定账号并由 `/v1/responses` 按 `X-Trivae-Account-Id` 保证在途多轮查询不跨账号混用凭据；
    - [chatgpt_bridge.py](../src/trivae/auth/chatgpt_bridge.py) 与 [chatgpt_responses.py](../src/trivae/query/runtime/chatgpt_responses.py) 补齐桥接账号管理客户端、`chatgpt_auth_epoch()` 与请求头账号透传；[runtime_manager.py](../src/trivae/bootstrap/runtime_manager.py) 与 [application.py](../src/trivae/bootstrap/application.py) 引入 `lease_runtime_and_orchestrator` 在途租借与安全延迟关闭，并将 `chatgpt_auth_epoch()` 纳入 `chatgpt-plan` 缓存键（无页面轮询、同号重登及桥接重启均可自动换新）；
    - [admin_chatgpt.py](../src/trivae/interfaces/web/admin_chatgpt.py) 与 [AdminModelsTab.vue](../web/src/components/admin/AdminModelsTab.vue) 接入管理门禁保护的 `/api/admin/chatgpt/accounts*` 路由与「ChatGPT 订阅账号」卡片（展示状态、一键切换、登录新账号、重新登录与退出；轮询区分桥接离线/失败/明确完成；切号或暂时退出保留未保存模型/推理草稿及原始 `formRevision` 避免绕过 409）。
  - 同步更新 [configuration.md](guides/configuration.md)、[cloud-access.md](guides/cloud-access.md) 与 [daily-digest.md](guides/daily-digest.md)。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep` 两轮审查（第 1 轮 7 项 Important、第 2 轮 4 项 Important），全部 11 项问题逐一修复并补充对应回归测试（真实文件锁异步并发、在途租借延迟关闭、无轮询/同号重登/桥接重启代际失效、多轮查询跨轮账号固定、非法 JSON 400、登录轮询离线报错、表单草稿与 409 版本号及推理强度保留）。最终复验通过：`ruff check src tests scripts/macos/chatgpt_bridge.py`、`mypy`（196 文件）、全量 `pytest -q --tb=short -rs`（**1,126 passed, 1 skipped**）、`pnpm -C web lint && test && build`（**112 passed**）、`node --test scripts/macos/cloud.test.mjs`、Chrome E2E（`admin-overview,admin-models`，3 张桌面/移动端截图目检通过）及 `.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`valid`，3,899ms，`trace-21c78b4c552a4e17b31563f627553735`）。无数据库迁移；回滚方式：`git revert` 本提交，恢复云端应用文件、`web/dist`、`config/models.yaml`（或移除 `channels.digest_model_id`）、systemd unit 与 Mac 侧 `chatgpt_bridge.py` 备份并重启对应服务。

## 2026-12-22 · 后台「群聊与权限」界面信息架构与防跳动重构

- **方案设计（`/codex-plan --mode propose`）**：与 Codex 独立盲写方案对照后，核实「实时采集 / 参与日报 / @ 回复」在后端三者相互独立（日报以排除名单读取本地新增与 QCE 导入消息），确立纯前端重构方向：不破坏 QCE 导入契约，同时从布局源头彻底消除开关切换引起的错位与跳动。
- **落地内容**：
  - **页面信息架构重整**（[AdminGroupsTab.vue](../web/src/components/admin/AdminGroupsTab.vue)、[admin.css](../web/src/styles/admin.css)）：顶部收口为单行全局状态摘要与按需展开的三分组策略面板；活跃纳管群默认置顶且单群保存不重排列表；筛选器精简为「全部 / 已开采集 / 有效日报 / 已设回复 / 未启用」，其中「有效日报」仅计入已开采集或有本地记录且未排除的群；表格容器改用 `v-show` 保活行实例防零匹配丢草稿，并基于 `@container (max-width: 620px)` 在中窄桌面与移动端自动切换为清晰分行的卡片布局。
  - **单群零跳动对齐与即时交互**（[AdminGroupRow.vue](../web/src/components/admin/AdminGroupRow.vue)）：桌面端表头与数据行共用固定 CSS Grid 列轨道；「实时采集」「参与日报」与非白名单「@ 回复」改为统一单群串行写队列的乐观自动保存（失败按字段回滚并保留错误信息）；未开采集且无本地记录群的日报开关展示柔和「待机」态（仍支持全部 4 种组合自由切换）；切入「指定成员」自动展开详情表单并在点击「保存设置」时与白名单原子提交（切离时清理隐藏名单草稿，详情保存中锁定回复模式防竞态）；低频模型/限额配置与完整统计下沉至详情区并展示真实继承值。
  - **测试与 E2E 回归**（[AdminConsole.test.ts](../web/tests/AdminConsole.test.ts)、[browser_e2e.mjs](../.agents/skills/verify-trivae/scripts/browser_e2e.mjs)）：补齐自动保存/串行排队/失败回滚/空搜索保草稿/白名单原子提交/隐藏草稿清理单测，E2E 新增精确 PATCH 响应等待、桌面/移动端开关切换 `≤1px` 布局稳定断言及 `940px`/`1024px` 按钮防裁切断言。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep` 两轮审查，修复第 1 轮 4 项 Important + 2 项 Nit 及第 2 轮 2 项 Important 并补充对应单测；复验通过：`pnpm -C web lint && test && build`（15 文件 **111 passed**）、`uv run pytest -q tests/test_repo_guardrails.py`（3 passed）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，桌面/移动端截图目检通过）。无后端或数据库变更；回滚方式：`git revert` 本提交并恢复云端 `web/dist` 备份。

## 2026-12-22 · 日报按群开关、共享规则收口与 Map/Reduce 职责解耦

- **方案前置审核（`/codex-plan --mode review`）**：采纳全部 3 条意见——收紧 [scheduler.py](../src/trivae/memory/scheduler.py) 显式采集策略判定避免仅配日报开关误伤记忆范围、共享返回清洗文本的 `strip_media_placeholders`、Map/Reduce 首版不额外扩展不可引用的父消息。
- **落地内容**：
  - **共享原语收口**：在 [model.py](../src/trivae/data/model.py) 新增单一真源 `strip_media_placeholders` 供 [generator.py](../src/trivae/digest/generator.py) 与 [episodes.py](../src/trivae/memory/episodes.py) 共用；在 [runtime_control_store.py](../src/trivae/config/runtime_control_store.py) 新增 `read_control_config_readonly` 供 `memory` 与 `digest` 共用（不建空控制库）。
  - **参与日报的群开关**：在 [runtime_control.py](../src/trivae/config/runtime_control.py) `GroupControlRule` 新增 `digest_enabled: bool | None = None`（默认开启）与 `excluded_digest_session_ids`；[sqlite_digest.py](../src/trivae/data/storage/sqlite_digest.py) 在首期与增量 SQL 查询中直接排除已关闭群；[admin_ops.py](../src/trivae/interfaces/web/admin_ops.py)、[admin_routes.py](../src/trivae/interfaces/web/admin_routes.py) 与前端 [AdminGroupsTab.vue](../web/src/components/admin/AdminGroupsTab.vue) / [AdminGroupRow.vue](../web/src/components/admin/AdminGroupRow.vue) / [admin.css](../web/src/styles/admin.css) 新增「参与日报」开关与筛选芯片。
  - **Map / Reduce 解耦**：[generator.py](../src/trivae/digest/generator.py) 多批首轮阅读改为轻量海选召回指令，单批终稿与最终综合保留完整 400–800 字成稿写作指令；同步更新 [daily-digest.md](guides/daily-digest.md)。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep`（`gpt-6.3-astra`）主审报告 `Found 0 Important, 2 Nit, 1 Pre-existing.`（无需复检），已采纳全部 2 项 Nit（`AdminGroupRow` 将 `null` 按默认开启还原、精简 Map/Reduce 测试不再依赖文案关键字）；验证通过：`ruff check src tests`、`mypy`（195 文件）、全量 `pytest`（**1,122 passed, 1 skipped**）、`pnpm -C web lint && test && build`（111 passed）与 `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，15 张桌面/移动端截图逐张目检通过）。按用户要求在云端上线后将 `1039179741`（cs61abc）加入采集与日报、关闭 `152349548` 与 `1006782423` 的日报，并保持 `trivae-daily-digest.timer` 暂停。无数据库迁移；回滚方式：`git revert` 本提交并恢复云端对应应用文件与 `web/dist` 备份。

## 2026-12-22 · 日报无损省 Token 优化（元数据压缩、占位过滤与分阶段思考控制）

- **根因排查（云端真实 Trace 统计）**：云端 43 小时窗口（21,126 条消息）输入字符中，旧版每条消息的元数据头（`[mN 时间 昵称 msg=... offset=0]`）占 **81.5%**（126.7 万/155.4 万），纯媒体占位消息（`[图片]`/`[表情]`/`[语音]` 等）占 **19.3%**；同时 `deepseek-flash` 默认思考导致输出 Token 中 **75.7%** 消耗在 `reasoning_tokens`（单批 ~6.2k 思考 Token）。
- **无损改造**：
  - **纯媒体占位与孤立前情过滤**：在 [generator.py](../src/trivae/digest/generator.py) 的 `make_excerpts` 跳过无人回复的纯媒体占位消息，并复用 [tool_records.py](../src/trivae/query/evidence/tool_records.py) 的 `reply_key` 统一过滤、分页与渲染的回复容器身份（隔离不同合并转发内的重复来源 ID）；仅保留被本期有效新增消息直接回复的旧前情及其完整转发树，杜绝孤立 `ctx` 批次触发模型请求。
  - **批内紧凑格式与逐字节预算一致**：按日分组（`=== YYYY-MM-DD ===`）、同分钟省略 `HH:MM`、去掉全量冗余 `msg=` 与 `offset=0`、同批回复直连短句柄 `->mN`（全批扫描构建句柄映射，支持同时间戳无 `seq` 场景下父消息后置并精确回填预算），使 `make_batches` 与 `_render_batch_text` 逐字节一致；同步精简综合阶段 `source_excerpts` 的冗余空字段。云端 24 小时快照（13,313 条）仿真显示批数由 **25 批降至 10 批**、紧凑总字符由 99.5 万降至 37.4 万（-62.4%）。
  - **分阶段思考控制**：在 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 暴露 `fast_completion_reasoning_effort()`（对 `deepseek-flash` 返回 `"none"`，其余模型保持自身配置），在 [bootstrap/digest.py](../src/trivae/bootstrap/digest.py) 与 [generator.py](../src/trivae/digest/generator.py) 对多批首轮阅读关闭思考，而单批终稿、最终综合及校验失败第 2 次纠错重试保留模型默认思考档位兜底质量；同步更新 [daily-digest.md](guides/daily-digest.md)。
- **审查与验证**：经 Medium 级 `~/.agents/skills/codex-review/run-review.sh`（`gpt-6.3-astra`）两轮审查，第 1 轮发现 2 项 Important（跨转发容器回复键碰撞、跨期纯媒体回复残留孤立旧前情）与 1 项 Nit（同批父消息排序靠后丢失回复指向），全部根因修复并补齐 3 项回归测试；第 2 轮复检 `No issues found.`。验证通过：`ruff check src tests`、`mypy`（195 文件）、全量 `pytest`（**1,119 passed, 1 skipped**）、`.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`valid`，2,588ms，`trace-c8408802f9604134b70a28009845249c`）及云端 `deepseek-flash` `reasoning_effort="none"` 真实探测（`finish_reason=stop`, `reasoning_tokens=0`）。按用户要求云端 `trivae-daily-digest.timer` 当前保持停用。无数据库迁移；回滚方式：`git revert` 本提交并恢复云端 `.bak` 备份文件。

## 2026-12-22 · 收口 `hybrid_search` 时间衰减跨度并对齐降级口径

- **根因**：[hybrid.py](../src/trivae/retrieval/hybrid.py) 原配置 `DEFAULT_RECENCY_HALF_LIFE_DAYS = 14.0` 与 `RECENCY_DECAY_FLOOR = 0.25`（4 倍跨度）与 `RRF_K = 60` 的窄分差（单路 #1 `1/61` 相对 #40 `1/100` 仅 1.64 倍、双路 #1 仅 3.28 倍）严重失配，导致 15 天前单路 #1 与 53 天前双路 #1 均会被今天第 40 名擦边消息反超，且语义降级叠加时间衰减时返回未衰减 BM25 分数与 `fts5_bm25 (semantic_degraded)` 描述，与实际排序不一致。
- **修复**：
  - 将 `DEFAULT_RECENCY_HALF_LIFE_DAYS` 调整为 `30.0`、`RECENCY_DECAY_FLOOR` 提高至 `0.70`，保持同等相关性下新讨论优先，同时确保 90 天前双路 #1 与 1 年前单路高排旧答案不被今天第 40 名尾噪淹没；`details` 同步记录 `recency_decay_floor`、`lexical_ordering` 与 `semantic_ordering`。
  - 对齐正常融合与语义降级在启用/关闭时间衰减 4 种组合下的 `score`、`score_type`（`rrf_recency` / `rrf` / `fts5_bm25`）与 `metadata.ordering`（以 `lexical_rank` / `semantic_rank` 描述 RRF 输入）。
  - 在 [test_memory.py](../tests/test_memory.py) 更新曲线与降级单测，新增 `test_hybrid_recency_preserves_strong_old_answer_over_fresh_tail_noise` 回归。
- **审查与验证**：经 Medium 级 `~/.agents/skills/codex-review/run-review.sh`（`gpt-6.3-astra`）主审报告 `Found 0 Important, 1 Nit, 0 Pre-existing.`，已采纳 Nit 修正 `ordering` 并保留分支排序来源；验证通过：`ruff check src tests`、`mypy`（195 文件）、全量 `pytest`（1,112 passed + 修正新单测时间戳后受影响 4 个测试文件 41 passed）。真实模型冒烟 `.agents/skills/verify-trivae/verify-agent.sh` 未通过外部环境检查（`deepseek-flash` 返回 `APIStatusError`、`gpt-6.3-astra`/`gpt-6.2-sol` 返回 `AUTH_REQUIRED`，均未进入工具调用）。回滚方式：`git revert` 本提交并恢复云端旧版 `src/trivae/retrieval/hybrid.py`（无数据库或配置变更）。

## 2026-12-22 · NapCat 登录二维码主动刷新、过期遮罩提示与补采跨群随机间隔

- **根因排查（今早 `07:03` 掉线与 `09:11` 扫码刷新卡死）**：
  1. `07:03:47` 腾讯下发 `[KickedOffLine]` 登录态失效通知（断线前近 10 小时 Trivae 零主动 QQ API 调用，`replied=0`），属云主机 IP + 协议端长期挂机的常规安全巡检；
  2. `09:11:50` 扫到 `09:09:53` 生成的临期码后在 `09:11:53` 触发 `ErrType: 1 ErrCode: 10`。核查 `napcat.mjs` 确认 NapCat 仅在无人扫码过期（`ErrCode: 3`）时自动调用 `getQRCodePicture()`，遇 `ErrCode: 10` 后停更 `/app/napcat/cache/qrcode.png`，而 Trivae 原刷新按钮仅只读重拉旧图。
- **修补内容**：
  - **主动刷新二维码**：在 [system_status.py](../src/trivae/interfaces/web/system_status.py) 新增 `refresh_onebot_qrcode`（单飞锁防连点，校验回环地址后通过 NapCat 本机 WebUI `/api/auth/login` + `/api/QQLogin/RefreshQRcode` 触发重生并轮询确认新 PNG 落盘，未落盘显式报 `QR_REFRESH_STALE`）；在 [routes.py](../src/trivae/interfaces/web/routes.py) 与 [admin_routes.py](../src/trivae/interfaces/web/admin_routes.py) 新增 `POST /api/system/onebot-qrcode/refresh` 与 `POST /api/admin/onebot-qrcode/refresh`（沿用原本地/管理员鉴权与在线 `409` 护栏）。
  - **前端有效期倒计时与过期遮罩**：在 [SystemStatusBar.vue](../web/src/components/sidebar/SystemStatusBar.vue)、[AdminOverviewTab.vue](../web/src/components/admin/AdminOverviewTab.vue) 与对应样式补充 115 秒倒计时、过期半透明遮罩与一键重新生成按钮，并显式展示刷新失败提示。
  - **补采降突发节奏**：在 [onebot_backfill.py](../src/trivae/interfaces/onebot_backfill.py) 将重连补采初始延迟调整为 `3.0 + [0, 3.0]s` 随机抖动，并在跨群拉取间增加 `1.5 + [0, 1.5]s` 随机间隔（单测显式设 `0.0` 时零延迟）。
- **验证**：用户指定小改跳过 Codex Review；本地通过 `ruff check src tests`、`mypy`（195 文件）、`pytest -q --tb=short -rs`（1,112 passed, 1 skipped）、`pnpm -C web lint && test && build`（111 passed）与 `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，15 张截图目检无异常）。回滚方式：`git revert` 本提交并恢复云端对应应用文件与 `web/dist` 备份。

## 2026-12-22 · 修复云端定时晚报 DeepSeek 输出上限、JSON 未转义引号与单批校验失败中断

- **根因排查（云端 `2026-12-21` 首期晚报失败）**：
  1. `trivae-daily-digest.service` 于 `2026-12-21 22:00` 准时触发，但 [bootstrap/digest.py](../src/trivae/bootstrap/digest.py) 调用 `complete_text_with_observation(prompt)` 未传 `max_tokens_override`，默认落回短补全上限 `DEFAULT_COMPLETION_MAX_TOKENS = 2048`，`deepseek-flash` 思考过程耗尽全部 2,048 Token 致正文为空并触发 `finish_reason=length`。
  2. 补跑推进至第 9 批时复现 DeepSeek 在字符串值内输出未转义双引号致 `JSONDecodeError`，以及单批 500+ 条消息偶发引用编号错位直接中止整期 20+ 批任务。
- **修复内容**：
  - [bootstrap/digest.py](../src/trivae/bootstrap/digest.py)：日报 completion 显式传入 `max_tokens_override=runtime.max_output_tokens`。
  - [digest/generator.py](../src/trivae/digest/generator.py)：`parse_items` / `parse_synthesis` 复用 [json_repair.py](../src/trivae/query/json_repair.py) 的 `repair_unescaped_json_quotes`；`_complete` 在结构或引用校验失败时保留原 prompt 前缀（复用 Prompt Cache）带错误原因纠错重试一次，Provider 网络/HTTP 异常与长度截断不重试；显式 `resume` 按 `parse_items` 重新校验历史响应，同时兼容旧版 Trace 并避免复用失败批。同步 [daily-digest.md](guides/daily-digest.md)。
- **审查与验证**：三批改动（`4c960fb3`、`02c9323f`、`6f495a44`）分别经 Medium 级 `~/.agents/skills/codex-review/run-review.sh` 审查并修复所有发现；验证通过：`ruff check src tests`、`mypy`（195 文件）、`pytest -q`（1,110 passed, 1 skipped）。已部署至云端（备份保留于 `/opt/trivae/backups/digest.py.bak-before-4c960fb3` 与 `/opt/trivae/backups/generator.py.bak-before-6f495a44`），`trivae-web` 与 `trivae-onebot` 均正常在线。云端补跑 `20261222-003136-1bc54fd0` 连续通过 1–15/25 批，在第 16 批因 DeepSeek API `HTTP 402`（余额不足）中止，待充值后即可触发补发。回滚方式：`git revert` 上述提交并恢复云端对应 `.bak` 文件（无数据库或配置变更）。

## 2026-12-21 · 晚报与全端对话保留真实群友昵称并做 `@昵称` 视觉标注

- **真实发言人统一口径**：在 [contracts.py](../src/trivae/digest/contracts.py) 新增 `normalize_speaker_name` 与 `DigestExcerpt.speaker_display` 作为单一真源，移除 [generator.py](../src/trivae/digest/generator.py) 旧版 `群友1/群友2` 首次昵称缓存（同用户改名与缺失昵称均按单条消息自身昵称一致呈现，缺失统一显示“未知发言人”，不暴露内部 `sender_user_id`）；同步更新 [daily-digest.md](guides/daily-digest.md)。
- **全端确定性 `@昵称` 徽章标注**：在晚报邮件 HTML/纯文本（[render.py](../src/trivae/digest/render.py)）、网页日报前台（[digest_routes.py](../src/trivae/interfaces/web/digest_routes.py)、[DigestView.vue](../web/src/components/digest/DigestView.vue)）与网页对话（[markdown.ts](../web/src/utils/markdown.ts)、[AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue)）统一仅对已核验来源中的真实发言人渲染 `@昵称` 徽章（先切分后转义防 XSS，跳过反引号代码片段并严守左右边界防邮箱与 `@Alice_dev`/`@张三丰` 前缀撞名），同时在 [prompt.py](../src/trivae/query/runtime/prompt.py) 引导网页与 QQ 机器人统一用 `@昵称` 清晰标注发言人。
- **审查与验证**：经 Medium 级 `~/.agents/skills/codex-review/run-review.sh` 两轮审查，修复第 1 轮 3 项 Important（右边界前缀撞名、日报代码片段排除、同用户改名/缺昵称统一口径）与 1 项 Nit（文档同步）并补齐前后端回归测试；验证通过：`ruff`、`mypy`（195 文件）、`pytest`（1,104 passed, 1 skipped）、`pnpm -C web lint && test && build`（110 passed）、`.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`valid`，2,128ms，tools=`["lexical_search", "get_message_context"]`，`trace-5f6efe98f6624196831fb042f3d7f03b`）与桌面/移动端 `/digests` 截图目检。回滚方式：`git revert` 并恢复云端备份的旧版 `src/trivae` 与 `web/dist`（无数据库变更）。

## 2026-12-21 · 接入 TinyFish + FxTwitter 联网检索、双源引用与 URL 强校验、前台日报页及云端定时晚报

- **停用云端后台记忆蒸馏（可逆）**：在阿里云云主机停用并禁用 `trivae-memory-distill.timer`，将 `/opt/trivae/data/trivae.memory.sqlite3` 备份移至 `trivae.memory.sqlite3.disabled.bak`，保留代码以便按需恢复；实测云主机直连 `api.search.tinyfish.ai`、`api.fetch.tinyfish.ai` 与 `api.fxtwitter.com` 均无需代理。
- **联网搜索与网页抓取**：新增 [web_search/](../src/trivae/web_search/__init__.py)（TinyFish Search/Fetch 客户端、公开 http(s) 与非私网 SSRF 校验、X/Twitter 单推 `fxtwitter` 免费快通道、独立惰性 SQLite `link_digests` 缓存 [cache.py](../src/trivae/web_search/cache.py)）与 [capabilities/web_search.py](../src/trivae/capabilities/web_search.py) / [web_tools.py](../src/trivae/query/runtime/web_tools.py)（`invoke_async=True` 全异步执行）。仅配置 `TINYFISH_API_KEY` 且请求开启联网时才注入 `web_search` / `web_fetch`，不影响纯群聊查询与离线评测隔离。
- **双源引用 `[wN-K]` 与防幻觉 URL 强校验**：在 [web_evidence.py](../src/trivae/query/evidence/web_evidence.py)、[inline_citations.py](../src/trivae/query/evidence/inline_citations.py)、[markdown_answer.py](../src/trivae/query/evidence/markdown_answer.py)、[finalization.py](../src/trivae/query/evidence/finalization.py) 与 [calibration_evidence.py](../src/trivae/query/calibration_evidence.py) 统一扩展 `[wN-K]` 网页句柄、UTF-8 精确字节预算截断与严格 URL 校验（拒绝编造、篡改查询/锚点或超长未核验外链，降级恢复安全剥离并保留 `[[cite:N]]`）；联网模式下放行未引用综合建议段，纯群聊模式强引用契约保持不变。前端新增对话框 `联网` 开关、`SourceSidePanel` 网页来源卡（`isHttpUrl` 防护）及正文可信外链渲染，QQ 机器人（[onebot_reply.py](../src/trivae/interfaces/onebot_reply.py)）同步启用联网能力。
- **前台每日精选日报与云端定时晚报**：复用既有 `src/trivae/digest/` 引擎，新增只读接口 [digest_routes.py](../src/trivae/interfaces/web/digest_routes.py)（`GET /api/digests`、`GET /api/digests/{run_id}`，空态不建库、防路径穿越、发言人匿名化）与前端 `/digests` 视图 [DigestView.vue](../web/src/components/digest/DigestView.vue)（置顶资源链接、分类筛选、原话折叠、浏览器前进/后退历史同步、一键带上下文追问）；新增 [trivae-daily-digest.service](../deploy/systemd/trivae-daily-digest.service) / [trivae-daily-digest.timer](../deploy/systemd/trivae-daily-digest.timer)（每日 22:00 Asia/Shanghai，`--scheduled-hour 22` 区分跨日补跑与当晚名额，配合 `--model deepseek-flash` 与邮件推送）。
- **独立审查与验证**：经前置只读审计修复 6 项 Important + 2 项 Nit，再经 Medium 级 `~/.agents/skills/codex-review/run-review.sh`（`gpt-6.3-astra`）两轮审查（第 1 轮 5 项 Important + 1 项 Nit、第 2 轮 1 项终轮响应契约收紧）全部根因修复并补齐回归测试；验证通过：`ruff check src tests`、`mypy`（195 文件）、`pytest -q`（1,103 passed, 1 skipped）、`pnpm -C web lint && test && build`（108 passed）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS` + 新增 `/digests` 与 `联网` 开关桌面/移动端 5 态截图目检）、`.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`valid`）及真实 TinyFish + `deepseek-flash` 联网冒烟（`valid`，自主调用 `web_search` 与 `web_fetch` 并绑定 5 条已核验网页来源）。回滚方式：`git revert` 本次提交，恢复云端备份的旧版 `src/trivae` 与 `web/dist`，停用 `trivae-daily-digest.timer/service` 并执行 `systemctl daemon-reload`（无 Canonical/Digest 表结构变更）。

## 2026-12-16 · 分群 O(1) 统计消除后台 13 秒卡顿 & 记忆蒸馏升级水位线增量与按字数合批

- **根因排查（云端 126.7 万行实测）**：后台群聊统计 `GET /api/admin/groups/stats` 总耗时 13.1 秒，拆解后今日新增仅 1.7ms、独立 `MIN/MAX` 仅 0.2ms、向量块统计 215ms，唯一瓶颈是全会话 `COUNT(*)` 在 1.7GB 内存云主机冷盘重扫 126.7 万条索引页（12.9s）。另外凌晨 `03:30` 首轮记忆蒸馏按群硬限 6 段、每段单独调模型（5 群 30 次调用消耗 143k 输入 + 30.6k 输出 Token，并在第 6 群触发 DeepSeek `HTTP 402`），且 `--days 2` 每天重复扫描前天讨论。
- **后台群聊统计 O(1) 化**：在 [sqlite_forward.py](../src/trivae/data/storage/sqlite_forward.py) 新增派生表 `session_message_counts` 与 `session_message_counts_revision`，复用现有 `messages` / `chat_sessions` 触发器原子维护分群计数，建表前检测表缺失并在首次升级/失步/丢表时单次 `GROUP BY` 回填；[admin_ops.py](../src/trivae/interfaces/web/admin_ops.py) 在同 WAL 快照校验对齐后改用 `session_message_counts` + 独立 `MIN/MAX` B-Tree 端点定位 + 今日增量范围扫描，失步自动回退实时统计。
- **记忆蒸馏升级（水位线增量 + 精确字数合批 + 跨群轮询预算）**：
  - 在 [store.py](../src/trivae/memory/store.py) / [readonly.py](../src/trivae/memory/readonly.py) 新增 `memory_session_watermarks`（复合游标 `(timestamp, seq, internal_message_id)` 单调推进）与 `memory_completed_batches`（记录跨批拆分单元的已完成子批次，确保固定预算下不重复死循环、不丢弃短尾段）；
  - 在 [episodes.py](../src/trivae/memory/episodes.py) 抽取 `render_episode_section` / `format_batch_transcript` 单一渲染真源，[pack_episode_batches](../src/trivae/memory/episodes.py) 按实际渲染长度严守 `--max-batch-chars`（默认 18,000 字）并在单段超限时按消息边界拆分；
  - 新增 [validation.py](../src/trivae/memory/validation.py) 与 [scheduler.py](../src/trivae/memory/scheduler.py)：无水位群首次锚定扫描边界、静默窗口按 `gap_minutes` 整簇保留未结束讨论、纯水群 0 调用推进水位、跨群轮询共享 `--max-batches`（默认 10 批）总预算、全量校验拒收或 JSON 异常不推水位并中止同群后续批、供应商中断保留已完成批次的卡片/水位与运行记录；同步更新 [trivae-memory-distill.service](../deploy/systemd/trivae-memory-distill.service)。
- **审查与验证**：经 High 级 `~/.agents/skills/codex-review/run-review.sh --deep`（`gpt-6.3-astra`）两轮审查，第 1 轮 6 项 Important + 1 项 Nit 与第 2 轮 2 项终轮跨批续跑残余缺陷（合并转发树与超限拆分短尾段在固定预算下的子进度持久化）全部根因修复并补齐回归测试；验证通过：`ruff check src tests`、`mypy`（188 文件）、`pytest -q`（1,095 passed, 1 skipped）及 `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS` + 截图目检通过）。回滚方式：撤销本批提交并恢复云端旧版应用文件与 `trivae-memory-distill.service`；`session_message_counts` 为可丢弃派生表且回滚后版本失步会自动回退实时 `COUNT(*)`，`memory_session_watermarks` / `memory_completed_batches` 仅位于独立派生记忆库，不影响 Canonical Store。

## 2026-12-15 · 长期记忆蒸馏、按天激进衰减、`search_memory` 与管理后台/定时任务

- **核心与检索（M1–M2）**：新增独立派生记忆子系统 [memory/](../src/trivae/memory/__init__.py)（零外挂，独立 `trivae.memory.sqlite3`，与 Canonical 只读解耦）：包含按静默间隔与成本上限切段去噪（[episodes.py](../src/trivae/memory/episodes.py)）、匿名化 LLM 四选一（`skip/create/update/supersede`）蒸馏与代码级安检门（[distiller.py](../src/trivae/memory/distiller.py)）、`BEGIN IMMEDIATE` 原子事务存储/回滚/按天保鲜过期（[store.py](../src/trivae/memory/store.py)、[readonly.py](../src/trivae/memory/readonly.py)，`dynamic` 21 天、`practice/discussion` 60 天、`glossary/rule` 永不过期）。在 [hybrid.py](../src/trivae/retrieval/hybrid.py) RRF 融合中增加 14 天半衰期按天时效衰减（底线权重 `0.25`，显式指定历史时间窗时自动关闭）；新增 [search_memory.py](../src/trivae/capabilities/search_memory.py) 与 [memory_tool.py](../src/trivae/query/runtime/memory_tool.py) 接入查询链路（仅记忆库已存在且无受限时间范围时自动暴露，严格按 `ExecutionScope` 群隔离并复用 `[sN-K]` 引用校验）。
- **管理后台与自动调度（M3）**：新增后台记忆接口 [admin_memory.py](../src/trivae/interfaces/web/admin_memory.py)（列表/详情全程只读不建空库、返回真实 `total`、过期清理、状态切换与回滚）、Vue 管理标签页 [AdminMemoryTab.vue](../web/src/components/admin/AdminMemoryTab.vue)、全群增量蒸馏命令 `trivae memory distill-all`（只读解析 `runtime_config` 复用 `effective_ingest_group_ids()`、排除非群聊并加文件锁）及每日定时任务 [trivae-memory-distill.timer](../deploy/systemd/trivae-memory-distill.timer) / [trivae-memory-distill.service](../deploy/systemd/trivae-memory-distill.service)。
- **试跑与审查**：在隔离 scratch 记忆库上以只读方式对 `Agent开发交流群` 最近 7 天 1,975 条真实消息试跑（`deepseek-flash`）：61 段候选择优处理 8 段，产出 16 张新建卡片 + 2 次自动合并更新 + 0 拒收（41,352 输入 / 18,941 输出 Token）。M1–M2 与 M3 分别经 `~/.agents/skills/codex-review/run-review.sh`（默认模型已切为 `gpt-6.3-astra`）两轮审查，全部 Important 与 Nit 均根因修复并补齐回归测试（含跨连接 `BEGIN IMMEDIATE` 锁互斥与带目标草稿归档后禁发布）。
- **验证通过**：`ruff check src tests`、`mypy`（186 文件）、`pytest -q`（1,092 passed, 1 skipped）、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（102 passed）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，外加 `/admin?tab=memory` 桌面/移动端 Chrome 实测截图目检 `overflow=0`）与 `.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`valid`，3,270ms）。无 Canonical 表结构变更；回滚撤销本批代码、停用 `trivae-memory-distill.timer` 并保留派生库备份即可。

## 2026-12-14 · 修复 Mac 桥接进程不感知系统代理动态变化

- 根因：Mac 侧 [chatgpt_bridge.py](../scripts/macos/chatgpt_bridge.py) 由 LaunchAgent 常驻启动，在 `lifespan` 一次性创建的 `httpx.AsyncClient` 与 `ChatGPTAuthManager` 仅在启动瞬间读取系统代理。若桥接进程早于代理软件启动（或中途开关系统代理），关闭虚拟网卡（TUN）模式后请求仍走直连导致超时。
- 修复：在每次 `/v1/models` 与 `/v1/responses` 请求前比对 `urllib.request.getproxies()` 快照；仅在系统代理发生变化时重建 `upstream_client` 与 `ChatGPTAuthManager`（保留已固定 `account_id`，并按在途请求计数安全关闭旧客户端），并同步更新本机 `~/.config/trivae/cloud/scripts/macos/chatgpt_bridge.py` 且重启桥接进程（旧版保留为 `.bak` 供回滚）。
- 验证通过：`uv run --no-sync ruff check scripts/macos/chatgpt_bridge.py tests/test_model_configuration.py`、`uv run --no-sync mypy`（176 文件）、`NO_PROXY='*' no_proxy='*' uv run --no-sync pytest -q tests/test_model_configuration.py`（14 通过）；在关闭虚拟网卡、仅开系统代理（`127.0.0.1:7897`）环境下，本机 Unix Socket 与云端 `http://127.0.0.1:18715/v1/models` 均实测返回 9 个模型（含 `gpt-6.3-astra`）。

## 2026-12-14 · Mac 反向桥接 ChatGPT 订阅、对话框内联选模与后台配置显式化

- 为解决云端无法直连 OpenAI 端点的问题，新增本机回环桥接：Mac 侧 [chatgpt_bridge.py](../scripts/macos/chatgpt_bridge.py) 预绑定 `0600` 私有 Unix Socket、复用单一 `ChatGPTAuthManager` 固定账号并用 `aiter_bytes()` 透明解压上游 SSE；[cloud.mjs](../scripts/macos/cloud.mjs) 启动独立 SSH `-R` 通道映射至云端 `127.0.0.1:18715`（与网页 `-L` 隧道隔离）。云端配置 `TRIVAE_CHATGPT_BRIDGE_URL`（严格校验显式回环 HTTP 原点）后强制走无凭证桥接、不触碰云端本地 OAuth 凭证库，断连统一返回 `CHATGPT_BRIDGE_OFFLINE`，不影响 DeepSeek 与 QQ 机器人。详见[云端入口与桥接](guides/cloud-access.md#mac-反向桥接-chatgpt-订阅模型)。
- 新增 `GET /api/models` 与 `QueryStreamRequest` 单次对话 `model_profile_id` / `reasoning_effort` 覆盖（严格校验 `selectable` 与支持档位，独立于 QQ 通道）。对话界面新增 [ModelPicker.vue](../web/src/components/composer/ModelPicker.vue) 内联浮层，点击模型即选模型与推理强度，不再直接跳后台，同时兼容旧环境变量模型的真实显示。
- 改版 [AdminModelsTab.vue](../web/src/components/admin/AdminModelsTab.vue)：顶部展示当前生效的网页模型、QQ 机器人模型与引用复核状态，移除「使用模型默认值 / 使用服务默认值」黑盒文案改为显式真实档位与开/关，且仅在用户显式修改时写入覆盖值、不误把环境继承值冻结进 `models.yaml`。
- High 独立审查 `~/.agents/skills/codex-review/run-review.sh --deep -m gpt-6.2-sol` 第 1 轮指出 10 项 Important 与 2 项 Nit，第 2 轮复检指出 2 项终轮回归（`/health` 须同步检查已绑定账号状态、未改推理强度时不得将环境继承值写入 `models.yaml`），全部根因修复并补齐回归测试与验证。
- 验证通过：`uv run --no-sync ruff check src tests scripts/macos/chatgpt_bridge.py`、`uv run --no-sync mypy`（176 文件）、`NO_PROXY='*' no_proxy='*' uv run --no-sync pytest -q --tb=short -rs`（1,083 通过，跳过 1 项可选 launchd）、`node --test scripts/macos/cloud.test.mjs`、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（101 通过）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，含桌面/移动端模型浮层共 15 张截图目检通过）及 `.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`valid`，4,384ms）。无数据库迁移；回滚需同步恢复云端 `src/trivae`、`web/dist`、`config/models.yaml` 与桥接环境变量 drop-in，以及 Mac 侧 `cloud.mjs` 和 LaunchAgent plist 备份。

## 2026-12-14 · 检索反馈、无损时间戳压缩与 API 推理档位配置

- 在既有 6 题固定证据快照上做控制变量实验（不改线上库、主冻结库或正式评测结果）：`deepseek-flash` 的 `low`/`high` × 原格式/无损紧凑格式 2×2 对照显示，紧凑时间戳可在零丢引用前提下减少约 18.1% 实际输入 Token，`high` 在中小上下文题目补齐可见细节并消除数字冲突；但在大上下文题目上，同模型的分块证据筛选（P1）虽将召回率拉到 92%–100%，端到端覆盖仍受限于单次综合能力；而本机 `gpt-6.3-astra`（`medium`）在未做分块脚手架的原格式长上下文上一次即可保留具体实践对比、跨小时单人观点演变与 116 条有效引用（0 丢弃、0 数量冲突）。据此放弃在主链路引入多阶段 Map-Reduce 或分块胶水层，仅落地模型无关的检索反馈、无损压缩与模型/推理档位灵活度四项底座改动。
- 落地四项改动：1）多词词法/混合搜索零命中时返回最多 6 个词的独立命中计数 `zero_hit_term_counts`；2）跨次检索重叠消息按消息身份（`seen_messages`）输出 `new_messages` 与 `reused_messages`；3）时间线在同 `session/date` 同分钟行将时间戳无损缩写为 `:SS`（保留完整作者与编号）；4）API 模型新增可配置 `reasoning_effort`（`deepseek-flash` 支持 `low`/`high`/`max`，经 `models.yaml`、`TRIVAE_REASONING_EFFORT` 及 `/admin` 生效），`ModelControlConfig` 与 `/admin` 模型配置页拆分 `api_reasoning_effort` 与既有 ChatGPT `reasoning_effort` 防止升级串扰，同时在 `config/models.yaml` 登记 `selectable: false` 的 `gpt-6.3-astra`。同步[系统架构](architecture/overview.md)与[配置指南](guides/configuration.md)。
- High 独立审查 `~/.agents/skills/codex-review/run-review.sh --deep -m gpt-6.2-sol` 第 1 轮指出 5 项 Important 与 1 项 Nit（热切缓存键漏 `settings.reasoning_effort`、混合通道与旧 ChatGPT 档位串扰、`TRIVAE_REASONING_EFFORT` 阻断同进程未登记模型/传统入口、长消息扩读重叠计数、`models.yaml` 回滚兼容与型号大小写校验不一致），全部复现修复并补回归测试；第 2 轮 `--round 2 --focus` 复检 `No issues found.`。
- 验证通过：`uv run --no-sync ruff check src tests`、`uv run --no-sync mypy`（175 文件）、`NO_PROXY='*' no_proxy='*' uv run --no-sync pytest -q --tb=short -rs`（1,080 通过，跳过 1 项可选 launchd）、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（99 通过）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，13 张桌面/移动端截图逐张目检通过）、`.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`valid`，2,806ms）与 `--model gpt-6.3-astra`（`valid`，17,580ms）。无数据库迁移；回滚需同步恢复应用代码（`src/trivae`、`web/dist`）与发版前备份的 `config/models.yaml`，重启 Web/OneBot 并复核就绪状态。

## 2026-12-14 · 诊断报告权限与空白回执

- 发布集成审查中复现了默认文件权限使同机其他用户可读诊断报告，以及已计费的空白响应未入缓存、两条相同输入重复请求。排他创建的评测 JSON 文件权限限制为所有者读写。裁判先保存回执，再校验正文。无效响应仍报失败，同键只计一次费用。
- `uv run --no-sync pytest -q tests/test_eval_evidence.py tests/test_model_configuration.py` 复核文件权限、空白和缺失正文、重复在线请求及离线回放。使用替身模拟供应商返回，不向真实账户注入异常。

## 2026-12-14 · 引文数字复查与回答对照

- 原裁判漏掉一处年份跨度差异。`eval diagnose` 复用受限回读，增加同单位数字差异提示。六题原缓存复查只提示该处，混合 SQL 一题留空，移除新增字段后报告与原结果一致。只供人工复查。
- 隔离重放消息工具并核对返回与可见集合。尝试按发言者扩展邻居会增加上下文。固定五题投影、低推理强度，仅替换末条合成提示，原版与两个候选分别有 3、1、2 题通过严格校验，后一候选另有一题截断。未改业务提示、压缩策略或引用校验。固定输入实验不代表端到端质量。
- 额外按时间与问句特征筛到一例真实留出题。日历上界正好等于提问时刻时，旧工具拒绝，修复后与合法对照同样返回 10 条。两版隔离真实查询均交付，工具错误从 2 次降至 0 次，新版耗时和用量均上升。单样本仅验证边界。
- `uv run --no-sync ruff check src tests`、`uv run --no-sync mypy`、`uv run --no-sync pytest -q tests/test_eval_evidence.py` 通过。历史时窗修改后已通过隔离真实模型冒烟。

## 2026-12-14 · 历史查询边界与证据核对

- 复现日历范围比授权窗口多一毫秒时查询失败、未来消息可从无日期工具进入、合并转发子项查不到、显式分组与单条编号冲突及错配 Trace 被接受。日历取交集，历史 Case 缺必要截止时间时提前拒绝。复用只读消息回读，核对请求、结果和快照身份。
- 并发同键裁判改为请求前互斥并原子发布，重复缓存按键计费一次。模拟额度耗尽和写入中断，保留失败状态与已完成结果。六题原缓存重放未改变 40 项分布，未调用新裁判。见[诊断边界](evaluation/overview.md#用真实提问定位遗漏)。

## 2026-12-13 · 真实提问的消息路径与回答核对

- `eval run` 按 Case 时点解释自然日，记录消息返回、实际投影、完整正文和引用。新增 `eval diagnose` 在隔离快照上核对分组依据，可选逐题裁判与缓存。保留原有题库。用法见[评测指南](evaluation/overview.md#用真实提问定位遗漏)。
- 在私有重建文本快照上运行 6 题，40 项中自动判完整 18、部分 16、遗漏 6。业务 619,251 tokens，裁判 25,672 tokens。本轮按空闲价估算 0.3762 元，离线复核新增费用为零。消息工具返回与投影 ID 均通过离线重放，SQL 抽样和快照缺失单列。单轮未衡量稳定性，未复现历史向量索引。
- `uv run --no-sync ruff check src tests`、`uv run --no-sync mypy`、`uv run --no-sync pytest -q`、隔离真实模型冒烟、`eval run` 和缓存复核通过。本地验证分支，尚未独立审查和发布。

## 2026-12-13 · 检索扫描与向量索引增量写入

- 合成单群内取 4 条邻居，SQLite 进度回调每 100 条指令采样。3,000 条历史从约 30,300 步降到 300 步，12,000 条历史也是约 300 步。转发缺口按同一版本及群和时间范围共享一次解析。[混合检索计时](architecture/overview.md#trace-与质量诊断)进入内部 Trace。
- [增量索引](architecture/semantic-incremental-index.md)保留全部持久字段相同的原行。真实 sqlite-vec、三维确定性替身、测试配置连续追加 3 条，旧版与新版的元数据和向量成对增删次数分别为 10 条历史 18 → 2，103 条 167 → 7，500 条 802 → 2。103 条样例更新后、连接关闭前的向量库 WAL 从 193,672 降至 74,192 字节。仅合成对照，未测线上延迟。对照全量重建的元数据、向量字节、候选及回读原文。复现有限 K 在同分时因物理顺序选错块，增加同分边界复核与跨群、时间窗测试。
- `uv run ruff check src tests`、`uv run mypy`、`NO_PROXY='*' no_proxy='*' uv run pytest -q --tb=short -rs` 复验通过 1,053 项，跳过可选 launchd。隔离合成群聊 `.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash` 初验和复验均经词法搜索、上下文回读成功引用目标回复。未运行检索消融。无库迁移，回滚时恢复原应用文件并重启服务。
- High 独立审查 `run-review.sh --deep -m gpt-6.2-sol` 提出两项非阻断意见。复现并修复跨群并发挤掉进行中转发扫描、旧索引的零向量在同分重排时挤掉有效结果，补充扫描失败重试和余弦距离检查。

## 2026-12-13 · 上下文复用与工具输入计量

- 只读云端已结束的 32 份文本日志，未读消息库。DeepSeek 主循环 113 次用量，缓存 1,194,880 / 1,906,560，首轮 89.95%，后续 58.91%，加权 62.67%。另有 11 次校准命中 6,400 / 93,814。83 对相邻轮的可见历史除末条动态提示外一致。不能把新增证据都当成可缓存内容，也不能由日志断定提供方内部缓存策略。
- 修前 SDK 发出 637 字节却按 197 个估算 Token 结算。工具结果改为按同一份紧凑 JSON 计量与发送。时间线直接从有界记录生成，移除逐消息复制整个容器、反复解析和排序。复用校验消息身份、内容、已读长度和格式，修复等长改文错误复用与缩短预览后不命中。编号按位置回读并核对可见性。两种模型都把当轮提示放在末尾。详见[现行契约](architecture/overview.md)。
- 对照 `d3e273a7`，本地临时脚本 `uv run --no-sync python "$p/bench.py"`，5 次中位数，5,000 条合成词法命中，128,000 估算 Token 上限。投影 590.69 → 55.54 ms，tracemalloc 峰值 13,842 → 5,946 KiB，首轮展示 2,769 → 2,770 条。按相同单次上限重复投影，第二次展示 2,769 → 4,822 条，含 2,770 条旧编号引用。单条末位编号定位 606.5 → 0.32 微秒，只计记录内查找。16,000 上限下投影 351.73 → 42.52 ms。临时 `diff.py` 固定种子 13，80 组词法命中和邻居 × 4 档预算 × 2 种详情，校验字节数、可见编号、回复和省略计数。640 组均未少展示命中，119 组展示更多消息，3 组 1,600 预算下优先展示更长命中预览，各少 6 条普通邻居。
- 临时 `pair.py` 固定合成工具返回 50 和 51 条，其中 50 条重叠。前两轮由 ScriptedModel 发起，真实 deepseek-flash 仅负责收尾，因脚本没有推理历史，双方均关闭此次收尾的 thinking。首次新旧输入 7,395 / 8,616，缓存有冷热差异。反序复测用等长 A/B 标记区分请求，旧版 → 新版总输入 8,618 → 7,397，均命中 3,584，命中率 41.59% → 48.45%，未命中 5,034 → 3,813。四次均正确引用唯一例外。一次旁证写作 `[m1-1 … m1-50]` 未绑定，已复现并按显式端点校验，隐藏编号仍拒绝。单题不代表总体准确率或线上提速。
- `uv run ruff check src tests`、`uv run mypy`、`NO_PROXY='*' no_proxy='*' uv run pytest -q --tb=short -rs` 通过 1,043 项，跳过可选 launchd。前端 lint、98 项测试、构建与 `verify-web.sh` 通过，逐张核对 13 张图。`verify-agent.sh --model deepseek-flash` 调用两次 lexical_search 和 get_message_context，绑定目标回复。gpt-6.2-sol 与 gpt-plus 冒烟未进入工具轮，排除本机代理解析问题后，新旧 gpt-6.2-sol 都返回 subscription_sharing_usage_limit_exceeded，协议由模拟 HTTP 回归覆盖。未改配置、依赖与数据库，可回退到上一版应用文件。
- Medium 独立审查 `~/.agents/skills/codex-review/run-review.sh -m gpt-6.2-sol --focus …` 无新增问题。复核两条存量意见，正式工具的 `meta` 不含手工构造的 `content_page`，600 预算下只有时间线提示从第 383 个字符偏移继续。多页共享同一原消息编号，逐页证据保留偏移，来源查看按权限回读整条原文。回读失败时摘要仍只显示首个引用摘录。补充[分页回归](../tests/test_message_content_pages.py)。四份合成收尾答案重放均绑定直接证据和两条端点。5,000 条已展示消息取末尾 20 个编号，`finalize_answer` 七次中位 30.44 → 0.89 ms。

## 2026-12-12 · 定时向量校验按变更执行

- 定时更新原先在写入前后都核对全库，按范围用 IN 子查询删除时 vec0 也遍历所有向量编号。隔离库 EXPLAIN 和 SQL 跟踪复现。新增[定时校验策略](architecture/semantic-incremental-index.md#自动导入与运维)，逐个编号删除和复核，按增删维护块数，定时器仍每 15 分钟运行。每日北京时间 03:00 后首轮、首次、重建和中断恢复全检。
- 真实 sqlite-vec 测试覆盖定时 SQL、空轮、变更与全量重建一致性、损坏回滚、并发新消息、跨日和进程强停。复现并修正空索引校验受查询限制、重建全检失败仍可见的问题，补充分轮 SQL 跟踪。运行 `uv run ruff check src tests`、`uv run mypy`、`NO_PROXY='*' no_proxy='*' uv run pytest -q --tb=short -rs`（1,038 通过，跳过可选 launchd）、隔离 `verify-agent.sh --model deepseek-flash` 和临时单元 `systemd-analyze verify` 均通过。回滚移除 validation.conf 并重载 systemd，恢复原应用文件即可。全量转发统计和变更时间段重切仍可能耗时。

## 2026-12-12 · 定时向量索引与查询争用磁盘

- 21:45–21:48 定时索引历时 205 秒，期间一条查询已记录 122 秒，单次词法检索占 61.3 秒，未记录终态。同期十分钟磁盘等待占 29.37%，Web 服务累计 I/O 停顿约 76 秒。未确认用户是否取消查询，也不能把全部耗时归给索引。
- 在隔离的 32,768 条合成数据、1,024 维 vec0、16 MiB SQLite 缓存且关闭 mmap 的相同条件下，用 SQLite CLI `.stats` 检查配对 SQL。按主键交集计数取代随机点查，单次耗时 12.395 → 0.085 秒，缓存未命中 14,433,218 → 635 次。此为单步验证，不能推断云端查询耗时。补充[索引资源配置](architecture/semantic-incremental-index.md#自动导入与运维)，不更改定时器或数据库结构。
- 128 条数据上的回归修前触发 135 条 SQL，修后通过，等量错位的两表仍按实际缺失、孤立数量拒绝增量发布。`uv run ruff check src tests`、`uv run mypy`、`NO_PROXY='*' no_proxy='*' uv run pytest -q --tb=short -rs`（1,025 通过、1 项可选跳过）及云端临时单元 `systemd-analyze verify` 通过。隔离 `verify-agent.sh --model deepseek-flash` 调用两次词法检索，成功引用提问与目标回复。回滚时恢复原索引模块及服务配置。

## 2026-12-12 · Mac 云端入口与工具失败巡检

- 后台会话签名随进程重建，公网账号由反代独立校验。为有 SSH 运维权限的 Mac 提供[本机入口与巡检](guides/cloud-access.md)，保留公网鉴权。Chrome 实测匿名、重复登录链接与退出后的会话均被拒绝，后台登录成功。云端文本日志首次扫描 28 份，9 份有工具失败，去重后 10 次。未读线上消息库。
- 一次回读把已展示的消息编号放入 `message_id`，工具按库中 ID 查找失败，换字段后成功。现在两个字段共用可见性检查，非法编号进入可恢复的参数错误路径。已验证缺失的真实 ID 仍返回 `MESSAGE_NOT_FOUND`。尚无证据表明该次失败降低了最终答案质量。
- `uv run ruff check src tests scripts/trace_failures.py scripts/macos/trace_watch.py`、`uv run mypy`、`NO_PROXY='*' no_proxy='*' uv run pytest -q --tb=short -rs`（1,024 通过，1 跳过）、`node --test scripts/macos/cloud.test.mjs`、前端 lint、98 项测试、构建和 `verify-web.sh` 通过，逐张核对 13 张截图。隔离 `verify-agent.sh --model deepseek-flash` 复验调用词法查询和消息回读，绑定目标回复和两条干扰消息。字段误用由 SDK 回归测试验证。无迁移，应用可回退到上一版本。
- 主审后复现并修复同名主机跨端口携带 Cookie、默认导出覆盖事件文件、截断日志阻塞整批扫描。以标签页同源请求头授权，Chrome 验证另一端口收不到凭据，重新加载与注销正常。导出文件分开保存，巡检单列读错的日志并保留重查进度。同步消息回读参数说明。

## 2026-12-12 · 首次使用与网页导入

- 提供本机 Compose 入口，持久化模型配置与数据。首次使用页复用模型设置和群权限，管理员可导入单个 QCE 文件并在目标群核对来源。文件导入沿用共享解析、互斥和消息去重，单独报告索引失败。
- 未指定启动群时默认不采集，已有明确规则继续生效。公开示例使用合成身份，移除未被读取的旧回放文件。升级前检查 [群聊配置](guides/configuration.md#qq-群和权限)。
- 隔离容器中验证首次设置、重复导入、示例群切换和持久化。后台测试覆盖权限、文件限制、同名增量、部分成功与索引重试。真实模型在隔离合成群聊中检索并回读原话。
- `NO_PROXY='*' no_proxy='*' uv run pytest -q` 通过 1,021 项，跳过 1 项。代理覆盖仅限测试进程。`uv run ruff check src tests deploy/container.py`、`uv run mypy`、前端 lint、98 项测试和构建通过。运行 `verify-web.sh` 并逐张核对 13 张截图，`verify-agent.sh --model deepseek-flash` 通过。

## 2026-12-12 · 讨论检索上线与后续发布约定

- 北京时间 19:18，`git merge --ff-only 545144ba` 并推送 `main`，用 `git archive 545144ba src/trivae` 发布后端。部署前比对 `a03e8d4a` 的 164 个文件，确认定时索引已结束且 Web 无活动连接。服务端预检、切换后 167 个文件和原版本备份均通过 SHA-256 校验。未更换依赖、网页静态文件或线上配置，未操作线上库。
- 发布后 Web、OneBot 与定时器均正常，机器人在线。向量索引有新增消息待处理，索引标识匹配，无最近错误。旧版源码和回滚脚本仅在服务器保留。
- 根据用户授权，将已验收的可上线改动由 Codex 自动发布写入[项目约定](../AGENTS.md)。`uv run pytest -q tests/test_repo_guardrails.py` 通过 3 项，`git diff --check` 与 `~/.agents/skills/codex-review/run-review.sh --deep -m gpt-6.2-sol` 通过。仅改项目指令和日志无需再次重启服务。

## 2026-12-12 · 讨论检索补搜、长文与作品网址

- 调用方漏搜版本号、模型只看短预览、网址依赖模型重抄，三处都能单独复现。讨论模式按同轮同范围补齐明确的名称和版本词。默认索引保留近邻参与者的补充和回复，用余量展开长评并列出网址。已引用讨论消息中的原网址可随引用补入正文。精确查询、模型配置、校准策略和正式评测保持原样。校准的证据索引与回读、引用共用预算裁剪后的可见消息集合。范围与限制见[现行契约](architecture/overview.md#让检索方式服从问题)。
- 临时脚本 `uv run --no-sync python "$p/check.py" old` 与 `new` 在隔离的 `EvaluationWorkspace` 中比较 `7cc3a12a` 和工作树。相同 675 条合成群聊和名称检索下，展示消息 554 → 172 条，其中预设闲聊 519 → 135 条，估算证据 13,361 → 5,356 tokens。找回仅含版本号的导航站和长评结尾，保留色板网址、透明背景限制和跨段回复。另用 925 条合成消息，固定同轮搜 GPT、Astra 和最近 200 条。新版在 GPT 那一路补搜 6.3，作品网址可见数 1 → 2，长评结尾恢复，三次展示的预设闲聊合计 735 → 339 条（含重复）。未接触线上库、主冻结库或现行评测结果。
- 真实模型 `deepseek-flash` 在合成题两次都给出两条网址。首轮 本地记录 的末段归错了字体问题的发言人。修正合成数据中指错消息的回复后，本地记录 两次搜索、两次回读，三条限制归属正确，末句对未讨论内容仍有过度概括。两次输入有差异，不能据此推断准确率。标准隔离冒烟 `.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash` 最后一次调用 `lexical_search` 和 `get_message_context`，本地记录 有效绑定提问和回复，同时引用了三条旁支。
- `uv run ruff check src tests`、`uv run mypy`、`git diff --check` 和 `uv run pytest -q tests/test_repo_guardrails.py` 通过。`uv run pytest -q --tb=short -rs` 通过 1,016 项，跳过可选 launchd 测试。`pnpm -C web lint && pnpm -C web test && pnpm -C web build` 通过 97 项测试，`.agents/skills/verify-trivae/verify-web.sh` 通过，逐张复核 13 张截图。无数据库迁移，回滚可用 `git revert <本次提交>`。
- High 独立审查复现并修复隐藏编号可被引用、无效请求占用补搜词、复合名称漏搜、多篇长文未用完预算和 Markdown 标点破坏自动链接。`~/.agents/skills/codex-review/run-review.sh --deep -m gpt-6.2-sol` 主审及 `--round 2 --focus` 复检后，修复无效混合请求仍可能抢占补搜词的问题，新增空语义问题、空关键词回归并重跑验证。存量问题另记，回复数量标记可能包含本次所选日期之外的回复，实际返回的回复仍受范围约束。

## 2026-12-12 · 讨论检索改动前后的同题对照

- 核对两次同题、无历史上下文的 `deepseek-flash` Trace 和网页回答。两次请求相隔约 106 分钟，群聊仍在增加。耗时 71.3 → 29.9 秒，工具调用 4 轮 11 次 → 1 轮 3 次。网页去重命中 220 → 228 条，引用 29 → 28 条，正文网址 4 → 0 个。两次均因一节缺来源降级，保留了回答。单例不代表整体质量。
- 新版按当天搜产品通称和名称，另取最近 200 条，没单搜版本号或回读长文。三次返回累计展示 3,160 条（含重复和前后文），没有因预算丢整条消息。[默认索引预览](../src/trivae/query/evidence/transcript.py)仍会截短长文。网页引用中有完整发布页地址，正文没给链接，另有评价漏掉同一人的转折、引用与判断不符。普通 Trace 截短记录，无法逐条确认未引用的作品是否进入模型输入。
- `uv run --no-sync python` 临时合成库复现了只含版本号的作品帖超出邻域时漏搜、长文末尾链接需补读，以及同一条短链接消息写出或省略网址均通过[引用校验](../src/trivae/query/evidence/finalization.py)。`uv run --no-sync pytest -q tests/test_discussion_retrieval.py tests/test_lexical_retrieval.py tests/test_capabilities.py tests/test_evidence.py --tb=short` 通过 95 项。隔离冒烟 `.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash` 调用 `lexical_search` 和 `get_message_context`，本地记录 正确引用提问和回复。本次只记录排查结果。

## 2026-12-12 · 分开搜索命中与前后文的容量

- 修前 9 个用例复现命中占满返回容量、跨人回答和前文遗漏等问题。[讨论检索](architecture/overview.md#让检索方式服从问题)改为批读同群前后文和明确回复，移除同人、60 秒、两条的补读限制。确认过宽的窗口会让按时间裁剪遗漏后段对话，改为优先保留命中和明确回复，再从各命中向外扩。长回复串可单独裁剪，避免连同提问被全部省略。收起固定网站和固定页长的检索指令。校准和评测保持原状，未部署。
- 临时 SQLite 中 22,975 条合成消息，164 处命中。显式查 100 条并读后两条，模型可见的补充从 0 条恢复到 100 条。讨论模式放宽窗口后曾只剩 61 条补充，修正压缩顺序后恢复到 164 条。另用不同发言人、跨日回复、1,400 条回复挤占单条提问做回归。这些是检索与可见性检查，不代表最终回答质量。
- 独立主审 `run-review.sh --deep -m gpt-6.2-sol` 提出 3 项重要问题和 1 项建议，新增 5 个用例修前均失败，修复后 `--round 2` 复检通过。现优先保留命中与明确回复的正文、被回复原消息、各语义命中段的独立原文和转发容器内最近邻。100 条合成命中的句尾限定语恢复到 100 条。另用随机窗口逐条核对 100 组相邻消息。1,000 个短命中压力样例中，单次 128k 预算可见 1,000 条补充，16k 保底容量只能看到 984 条命中、0 条补充，需按范围细查。
- `uv run ruff check src tests`、`uv run mypy`、`git diff --check` 通过，`uv run pytest -q --tb=short -rs` 986 通过、1 项可选 launchd 冒烟跳过。`.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash` 两轮隔离冒烟均通过。初验 本地记录 调用 `lexical_search`、`get_message_context`。修复后 本地记录 两次调用 `lexical_search`，正确绑定远距离回复，来源同时包含两条无关消息。冒烟只核实目标回复和链路，不能证明引用都恰当。无数据迁移，可单独 revert 本次提交。

## 2026-12-12 · 讨论检索和回答体验

- [检索工具](architecture/overview.md#让检索方式服从问题)可以首轮按北京时间查指定话题。名称与版本可分开查，保留滚动归档窗口。讨论模式为同群同一人一分钟内的后文留出空间，每个普通命中最多补两条，命中和补充可分别引用。查原话默认沿用精确检索。简化回答结构，优先说明做了什么、结果、转折、不同看法及出处。没有更改校准、评测或线上部署。
- 初始 9 个[合成回归](../tests/test_discussion_retrieval.py)有 8 个失败，修复后扩至 16 个，覆盖满页、跨批次、同秒连发、时间边界、额外消息去重和截断。另用临时合成库让 `deepseek-flash` 查“今天新出的星帆 8.7 群里都在聊什么呀？”。两次都找到被插话打断的转折和导出失败的例子。第二次分清了演示视频和亲测，但把“说话”理解成了声音。单条样例不代表整体效果。
- 用临时合成库重建 22,975 条消息，164 条命中各有一条跨插话补充。精确搜索取 100 条、后文窗口为 2 时展示 100 条命中和 0 条补充。讨论模式取 100 条时为 100 和 100，默认检索量时为 164 和 164。对照只检查工具返回给模型的消息，不代表真实群聊的覆盖率。
- `run-review.sh --deep -m gpt-6.2-sol` 主审提出三项重要问题和一项建议，四个失败用例均已复现并修复。讨论模式先缩短索引预览再裁掉上下文，同轮多路检索共享余额，转发复用索引的作者正文提取规则，两种讨论检索都允许补读不同类型的后文。使用相同参数追加 `--round 2 --focus` 复查，未发现遗留问题或新回归。
- `uv run ruff check src tests`、`uv run mypy`、`uv run pytest -q --tb=short -rs` 通过（969 通过，1 跳过）。`pnpm -C web lint && pnpm -C web test && pnpm -C web build` 通过 97 项，`.agents/skills/verify-trivae/verify-web.sh` 通过，逐张核对 13 张桌面及移动端截图。`uv run pytest -q tests/test_repo_guardrails.py` 通过 3 项。
- `.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash` 通过。模型 `deepseek-flash` 调用 `lexical_search`、`get_message_context`，本地记录 返回有效回答，引用包含目标回复和三条干扰消息。修复后重跑 本地记录 只引用目标回复和原消息。无数据库迁移，回滚时撤销本次提交。

## 2026-12-12 · 群聊讨论回答质量排查

- 对照单次 Trace 和网页来源，发现摘要漏掉同一发言者 4 秒后的转折。首节缺少引用，回答以 `completed_degraded` 保留。全程约 71 秒，其中未限日期的两次检索约 48 秒。无法据此推断整体召回率。
- `uv run --no-sync python` 临时合成库复现了[上下文容量限制](../src/trivae/retrieval/context.py)。101 条命中取 100 条时，`context_after=2` 仍没有邻居，单独调用 `get_message_context` 取后 1 条可补回转折。给概括性判断绑定单条有效来源即可通过结构校验，语义支持度需另查。
- `uv run --no-sync pytest -q tests/test_lexical_retrieval.py tests/test_capabilities.py tests/test_evidence.py tests/test_repo_guardrails.py --tb=short` 通过 66 项。`.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash` 通过，使用 `lexical_search` 和 `get_message_context`，绑定了目标回复及 5 条合成干扰消息。后续对照可分别检查关键转折是否保留、引用是否切题。本次只记录排查结果。

## 2026-12-12 · 云端向量索引调度

- 近四轮增量更新耗时 71–115 秒，将 [systemd 定时器](../deploy/systemd/trivae-semantic-update.timer) 从每两小时改为每 15 分钟，沿用原有 oneshot 服务。云端临时文件通过 `systemd-analyze verify`，`systemd-analyze calendar --iterations=5` 确认跨小时仍间隔 15 分钟。
- 仅重启定时器，补跑成功，Web 和 OneBot 均正常。回滚时恢复旧版定时器并重新加载服务配置。

## 2026-12-12 · 对话入口、模型配置与 QQ 群管理

- 复现了环境模型与可选列表不符、群目录仅列本地且等待统计、切换后台丢草稿、查询详情残留旧结果。网页和 QQ 从 YAML 选择，后台按文件版本保存模型与通道，密钥另存。群目录从接收端的反向 WS 同步，分群只保存已改项，采集与 @ 回复互不覆盖。保留旧版显式选择直到首次保存通道。
- 临时 SQLite 库 100 个合成群、50 万条消息，FastAPI TestClient 请求 `/api/admin/groups` 预热后各 7 次，含消息统计与轻量目录的中位耗时分别为 23.07 ms 和 1.10 ms。未计入 QQ 网络和浏览器渲染，未访问真实群聊。另用回环 HTTP、模拟 NapCat 反向 WS 和独立控制库验证 100 个群、暂停与断开。通过两个本机模拟 Chat Completions 服务配置核对网页、QQ 与分群的实际请求型号和凭据。真实接收端需与 Web 同步升级并共用控制库。
- `uv run ruff check src tests`、`uv run mypy`、`uv run pytest -q --tb=short`（953 通过、1 跳过）、`uv run pytest -q tests/test_repo_guardrails.py`（3 通过）、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（97 通过）和 `.agents/skills/verify-trivae/verify-web.sh` 通过，逐张核对 13 张 Chrome 截图。隔离的 `verify-agent.sh --model deepseek-flash` 通过，本地记录 调用 `lexical_search` 和 `get_message_context` 并绑定原消息及回复，收尾标记为 `degraded`。
- `run-review.sh --deep -m gpt-6.2-sol` 主审发现 3 项重要问题和 1 项文档建议。已复现并修复升级前的显式选型失效、离开会话后慢请求改写后台地址、浏览器夹具继承用户模型的问题，并补充回滚构建步骤。使用相同参数追加 `--round 2 --focus` 复核这四项，无遗留问题。
- 回滚可先切回原有单群模型，撤销本次提交，还原升级前的模型文件，运行 `pnpm -C web build` 后重启 Web 和 OneBot。未迁移消息库。旧版本对仅修改采集且未指定回复模式的群按关闭回复处理。

## 2026-12-12 · 精简 Agent 指令，按变更范围验证并审查根因

- [项目入口](../AGENTS.md)保留核心约束，[verify-trivae](../.agents/skills/verify-trivae/SKILL.md)集中维护验证命令和适用范围，浏览器验收以脚本实际输出为准。[审查准则](../REVIEW.md)要求用触发路径检查规则归属、异常出口、重复逻辑和防复发证据。全局技能与审查脚本由本机维护，未纳入项目版本控制。
- `uv run ruff check src tests`、`uv run mypy src`、`uv run mypy`、`uv run pytest -q -rs`（943 passed, 1 skipped）、`uv run pytest -q tests/test_repo_guardrails.py`（3 passed）均退出 0。7 个技能通过 `quick_validate.py`，审查脚本通过 `bash -n`。临时仓库以模拟 CLI 验证空工作区跳过、缺少 REVIEW 或无效基线返回 2、未跟踪文件触发只读 `--deep` 主审、`--base HEAD --round 2 --focus` 传参、复检缺少说明返回 2、第三轮返回 3。实际调用 `run-review.sh --deep -m gpt-6.2-sol` 检查审查内容。按主审建议补上 CI 验证，使用 PyYAML 核对触发事件和步骤，保留与 CI 同范围的 `uv run mypy`。回滚项目用 `git revert <commit>`，全局配置从本机改前备份单独恢复。

## 2026-12-12 · 收紧空结果与校准校验，合并配置与运行时重复路径

- 新增回归在旧实现上 5 项失败。[SQL 统计](../src/trivae/retrieval/sql.py)用 SQLGlot 解析 SQLite 查询结构，保留混合列、分组和有命中的过滤统计作为事实。两类空结论都禁止通过宽松恢复夹带断言。JSON 修复复用标准库解码字符串，拒绝吞并缺逗号的对象字段。
- 校准预检从同一份证据索引读取作者与回复关系，移除用词正则，拒绝空操作和重复修改。配置保存和局部更新共用事务，运行时统一预算默认值、取消与错误处理，单次模型调用归入 provider_models。未修改 Prompt 模板。适配器行数上限从 1179 降到 930。
- 主审复现 `COUNT(1)` 和单个未转义引号的回归。补测后 SQL 支持字面量参数，JSON 允许单个漏转义、保留内嵌配置示例和相邻数组元素。离线对照 105 组中英文合成样例，`78679665` 正确还原 93 组，当前 105 组全部还原。复检发现相邻限制项各有漏转义时可能合并，已用原始输入复现、修正并补测。临时 SQLite 库 4 个连接各写 15 次，版本 1–60 连续，各连接可见 60 组配置。
- `uv run ruff check src tests`、`uv run mypy src`（162 文件）、`uv run mypy`（164 文件）、`uv run pytest -q -rs`（943 passed, 1 skipped）、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（92 passed）均退出 0。A/B 两组仅运行 `_verify_arm_wiring`，均通过。`.agents/skills/verify-trivae/verify-web.sh` 退出 0，逐张检查 11 张截图。`.agents/skills/verify-trivae/verify-agent.sh` 退出 0，`gpt-6.2-sol` 调用 lexical_search 和 get_message_context，最终回答 valid，本地记录。回滚用 `git revert <commit>` 后 `uv sync`，无数据迁移。

## 2026-12-12 · 清理重复的回答处理逻辑与失效的评测自检

- [空检索判定](../src/trivae/query/evidence/zero_result.py)统一供运行时提示、空白恢复和最终校验使用。严格校验与恢复复用解码结果，检索投影与校准共用回复定位键，流式输出按分片处理空白并共用一份正文缓存。保留原提示词和引用校验。与 `e4132ac4` 离线对照，5,184 组双工具状态与 2,500 组随机分片输出一致。
- [A/B 脚本](../scripts/run_eval_v2_e2e_ab.py)候选组自检曾调用已删除的流式 JSON 修复函数而报 `AttributeError`，现直接检查最终回答。两组 `_verify_arm_wiring` 在独立进程通过，未跑付费评测。[静态检查](../pyproject.toml)增加 Ruff 未用参数、循环闭包、重复分支、异常处理等规则，查询包启用 mypy 不可达检查，默认 mypy 纳入两份评测脚本。
- `uv run ruff check src tests`、`uv run mypy src`（162 文件）、`uv run mypy`（164 文件）、`uv run pytest -q -rs`（925 passed, 1 skipped）、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（92 passed）均退出 0。首次全量测试发现仍有调用方传入 `QueryStreamAdapter(trace_id=...)`，保留该入参并移除无用存储。修正后台截图过早的问题后 `.agents/skills/verify-trivae/verify-web.sh` 退出 0，11 张截图复看通过。`.agents/skills/verify-trivae/verify-agent.sh` 退出 0，`gpt-6.2-sol` 使用 `lexical_search`、`get_message_context` 绑定原消息和回复，本地记录。回滚用 `git revert <commit>`，无数据迁移。

## 2026-12-11 · 原生 Markdown + 行内引用主回答契约（去 JSON 外壳）、默认检索工具面收口与 SQLite WAL 上限护栏

- **需求背景**：云端实时 Trace 暴露出两类结构病因：① 本地记录中 `deepseek-flash` 在 `json_object` 模式下吐出嵌套 4 层 `{"claims": [...]}` 且未闭合括号的畸形 JSON，流式解析器 `AnswerArtifactDeltaParser` 抛 `ANSWER_DELTA_PARSE_ERROR` 穿透 observer 反向杀死已完成运行并丢弃 961 条证据；② 本地记录 中默认工具面同时暴露重叠的 `lexical_search`、`semantic_search`、`hybrid_search`，导致模型手拆 `lexical_search + semantic_search` 并行绕开 `hybrid_search` RRF 融合；另核实云端 `trivae.sqlite3-wal` 保留历史迁移留下的 516MB 稀疏高水位（活跃仅 1,078 页）。
- **改动落地**：
  - **主回答切换原生 Markdown + 行内 `[mN-K]`/`[sN-K]` 契约**：新增 [markdown_answer.py](../src/trivae/query/evidence/markdown_answer.py)（CommonMark 代码围栏感知的 `###` 切块、超 3600 字符或 >20 引用自动按空行/行边界细分并保住标题前缀不拆孤立块、`is_structured_answer_envelope` 精确区分旧 JSON 信封与正文开头的配置片段）；在 [finalization.py](../src/trivae/query/evidence/finalization.py) 与 [recovery.py](../src/trivae/query/evidence/recovery.py) 接入原生 Markdown 严格校验（每节需绑定合法引用，完整/不完整空检索由 Host 确定性归类 `no_result`/`insufficient_evidence`，伪造引用仍严格拦截并剥离）；在 [streaming.py](../src/trivae/query/streaming.py) 与 [collector.py](../src/trivae/observability/collector.py) 删除 460 行逐字符 JSON 流状态机与 `AnswerDeltaParseError` 旁路，改为首尾去空白的直通正文流；在 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py)、[chatgpt_responses.py](../src/trivae/query/runtime/chatgpt_responses.py)、[runtime_hooks.py](../src/trivae/query/runtime/runtime_hooks.py)、[prompt.py](../src/trivae/query/runtime/prompt.py) 与 [calibration_evidence.py](../src/trivae/query/calibration_evidence.py) 移除主 Agent 及空白恢复的 `json_object` 模式（校准 JSON patch 仍保留 `json_mode=True` 与 `json_repair.py`）。
  - **默认检索工具面正交收口与 WAL 上限**：在 [contracts.py](../src/trivae/query/contracts.py) 与 [onebot_group_reply.py](../src/trivae/interfaces/onebot_group_reply.py) 将默认搜索工具面收口为 `lexical_search` + `hybrid_search`（底层 `semantic_search` 保留注册供 CLI 与评测消融显式指定）；在 [sqlite_pragmas.py](../src/trivae/data/storage/sqlite_pragmas.py) 为可写连接设置 `PRAGMA journal_size_limit = 67108864`（64MB）；同步更新 [PROJECT_STATUS.md](PROJECT_STATUS.md)、[overview.md](architecture/overview.md)、[getting-started.md](guides/getting-started.md) 及 [fixture_server.py](../.agents/skills/verify-trivae/scripts/fixture_server.py)。
- **验证与审查**：
  - 经 2 轮独立 Codex `--deep` 审查闭环修复 7 项真问题（第 1 轮 4 Important + 1 Nit：无引用事实章节不可静默通过 strict 校验并同步消除校准误降级、超 4000 字单节自动拆块并包装 `AnswerContractError`、正文以 JSON 配置开头不误判旧信封、Responses 传输记录同步 `json_mode`；第 2 轮 2 Important：长连续列表预留 `[[cite:N]]` 展开余量且不拆孤立标题、`"kind"` 前缀仅匹配 `no_result`/`insufficient_evidence` 不误杀 K8s `{"kind":"Deployment"}`）。
  - 最终验证：`uv run ruff check src tests`（退出 `0`）、`uv run mypy src`（162 文件，退出 `0`）、`uv run pytest -q`（**924 passed, 1 skipped**，退出 `0`）、`pnpm -C web test && pnpm -C web build`（**92 passed**，退出 `0`）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，退出 `0`；`--negative-control` 按预期失败退出 `1`）、`.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol`，`9.5s`，`valid`，本地记录，退出 `0`）与 `--model deepseek-flash`（`3.9s`，本地记录，退出 `0`）。
- **回滚说明**：回退该提交并重启 Web 和 OneBot，无数据库结构变化。

## 2026-12-11 · 增量向量索引 WAL 快照隔离、热尾撤回容忍、`hybrid_search` 显式降级与 `/admin` 索引状态纠偏

- **需求背景**：云端实时 Trace（本地记录）与 `trivae-semantic-update.service` 日志暴露出四项根因：① 7×24 实时 OneBot 写入导致 2 分钟 CPU 增量向量更新每次都因 `canonical_revision` 推进而回滚失败（连续 5 次退出码 1）；② 仅发生在未索引热尾的新消息撤回（`UPDATE recalled=1`）因 `lag_revisions != lag_message_count` 击穿 `lagging_tail` 容忍；③ `hybrid_search` 在语义路报 `SEMANTIC_INDEX_STALE`/`NOT_READY` 时直接抛错丢弃已算出的 FTS5 词法结果；④ `/admin` 总览卡片把主库「最近入库」放进「向量索引状态」卡片、隐藏外部定时任务 `last_error`，且前后端状态枚举漂移（前端判断 `'ready'` 而后端返回 `'completed'`）。
- **改动落地**：
  - **WAL 只读快照隔离与 CLI 同快照校验**：将可重入 `read_snapshot` 下沉至 [sqlite_pragmas.py](../src/trivae/data/storage/sqlite_pragmas.py) 供 [sqlite_lexical_read.py](../src/trivae/data/storage/sqlite_lexical_read.py)、[sqlite_forward.py](../src/trivae/data/storage/sqlite_forward.py) 与 [sqlite_read.py](../src/trivae/data/storage/sqlite_read.py) 共用，并在 [structured.py](../src/trivae/retrieval/structured.py) 与 [application.py](../src/trivae/bootstrap/application.py) 暴露 `read_snapshot()`；[builder.py](../src/trivae/retrieval/semantic/builder.py) 的 `update()` 与 [semantic.py](../src/trivae/interfaces/cli/semantic.py) 的 `trivae semantic update` 共享同一 WAL 只读快照，允许 OneBot 并发写入同时把索引原子推进并校验到固定快照水位，再于快照外读取实时 `status`。
  - **精确热尾不变量与 `hybrid_search` 显式降级**：在 [sqlite_forward.py](../src/trivae/data/storage/sqlite_forward.py) 新增 `read_session_change_min_timestamps`，[retrieval.py](../src/trivae/retrieval/semantic/retrieval.py) 在快照内校验所有变更（含新消息撤回）的旧/新时间戳均严格晚于各群已索引尾端且无整群改名；[hybrid.py](../src/trivae/retrieval/hybrid.py) 在语义路抛 `SemanticIndexStale`/`SemanticIndexUnavailable` 时保留 FTS5 词法结果并显式标为 `partial` + `known_gaps` + `semantic_degraded`（`semantic_search` 仍保持显式报错不静默降级）。
  - **状态投影与前端纠偏**：[contracts.py](../src/trivae/retrieval/semantic/contracts.py) 的 `from_state` 在 `building` 进行中不再被新消息覆盖为 `stale`；[system_status.py](../src/trivae/interfaces/web/system_status.py) 透出 `semantic.updated_at`；[contracts.ts](../web/src/types/contracts.ts)、[AdminOverviewTab.vue](../web/src/components/admin/AdminOverviewTab.vue) 与 [SystemStatusBar.vue](../web/src/components/sidebar/SystemStatusBar.vue) 收紧状态联合类型修复 `'ready' → 'completed'`，将「最近入库」迁回「今日入库消息」卡片，并在向量卡片与运维行显式展示同步时间、构建进度与外部定时任务 `last_error`。
- **验证与审查**：
  - 经 2 轮独立 Codex `--deep` 审查闭环修复 4 项真问题：① `trivae semantic update` 在释放快照后校验实时 HEAD 误报 `SEMANTIC_INDEX_STALE`；② `/admin` 把外部 `building`/`failed` 态的 `updated_at` 误标成「最近同步于」；③ 构建期间有新消息入库时 `from_state` 把 `building` 覆盖成 `stale`；④ 将「构建始于」改为随批推进准确的「构建进度更新 / 最近进度」。
  - 最终验证：`uv run ruff check src tests`（退出 `0`）、`uv run mypy src`（161 文件，退出 `0`）、`uv run pytest -q`（**934 passed, 1 skipped**，退出 `0`）、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（**92 passed**，退出 `0`）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，11 张截图视觉自审，退出 `0`）与 `.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol`，`11.3s`，本地记录，退出 `0`）。
- **回滚说明**：回退该提交并重新构建前端，无数据库结构变化。

## 2026-12-11 · 统一北京时间呈现、通用化去“评测腔” Prompt、默认关闭二次 Calibration 与 QQ 群短句直发

- **需求背景**：云端真实 Trace 暴露出四类体验问题——无关挑衅提问（如「乐子吧你是」）未拒答并泄露系统 Prompt 与硬编码 `JoyeBot` 设定、回答频繁输出 `UTC` 时间、`SYSTEM_PROMPT` 过严排斥非技术事件/闲聊总结且叠满“评测腔”免责话术、以及每次查询默认额外跑 1.5–2.8s 的二次大模型校准（Calibration）。按第一性原理统一核心，不给 QQ 通道打补丁。
- **改动落地**：
  - **面向模型统一北京时间（UTC+8）**：在 [contracts.py](../src/trivae/capabilities/contracts.py) 新增 `BEIJING_TIMEZONE` 与 `format_timestamp_beijing(include_ms=...)`；更新 [transcript.py](../src/trivae/query/evidence/transcript.py)（紧凑聊天记录头改为 `=== <session> | <YYYY-MM-DD> 北京时间 ===`，`project_resolved_time_range_for_model` 保留毫秒精度投影时间窗且保持翻页 `next_cursor` 校验令牌原样）、[calibration_evidence.py](../src/trivae/query/calibration_evidence.py)（证据包与空白恢复统一固定使用北京时间，涵盖 `resolved_time_range=None` 的起止边界投影）与 [conversation.py](../src/trivae/interfaces/web/conversation.py)（划词追问锚点时间）。
  - **精简统一 `SYSTEM_PROMPT`**：更新 [prompt.py](../src/trivae/query/runtime/prompt.py)，增加明确的范围拒答与禁止泄露系统提示词/内部规则约束；去掉硬编码 `JoyeBot` 与“非技术闲聊一刀切丢弃”规定，改为按提问意图自适应（技术/资源提炼干货、开放时间概览如实总结事件与讨论脉络）并默认北京时间自然表达；同步微调 `CALIBRATION_AUDIT_PROMPT`。
  - **默认关闭二次 Calibration（保留空白恢复与后台热切换）**：在 [settings.py](../src/trivae/config/settings.py) 将 `TRIVAE_ANSWER_CALIBRATION_ENABLED` 默认值改为 `false`；在 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 将 DeepSeek 纯空白终态恢复解耦至 `_supports_provider_completion`，不受校准关闭影响；同步更新 [AdminModelsTab.vue](../web/src/components/admin/AdminModelsTab.vue)、[PROJECT_STATUS.md](PROJECT_STATUS.md)、[configuration.md](guides/configuration.md) 与 [overview.md](architecture/overview.md)。
  - **QQ 群薄展示层短句直发**：在 [onebot_text.py](../src/trivae/interfaces/onebot_text.py) 新增 `is_short_plain_reply`（单行且 ≤120 字），在 [onebot_group_reply.py](../src/trivae/interfaces/onebot_group_reply.py) 对简短拒答/短回复直接发送 `send_group_msg`（`@提问者`），多行或长总结继续走 `send_group_forward_msg` 合并转发卡片；同步更新 [test_evidence.py](../tests/test_evidence.py)、[test_forward_evidence.py](../tests/test_forward_evidence.py)、[test_query_execution_core.py](../tests/test_query_execution_core.py)、[test_chatgpt_query.py](../tests/test_chatgpt_query.py) 与 [test_onebot_ingestion.py](../tests/test_onebot_ingestion.py)。
- **验证与审查**：
  - 经 2 轮独立 Codex `--deep` 审查闭环修复 3 项真问题：① `project_resolved_time_range_for_model` 保留毫秒精度避免 `[start, end)` 排他上界遗漏最新消息；② `build_empty_output_recovery_prompt` 与 `calibration_evidence.py` 统一投影北京时间并移除历史非北京偏移改写；③ 补齐 `resolved_time_range=None` 空库边界的北京时间投影，同步 `overview.md` 架构图标签。
  - 最终验证：`uv run ruff check src tests`（退出 `0`）、`uv run mypy src`（161 文件，退出 `0`）、全量 `uv run pytest -q`（**932 passed, 1 skipped**，退出 `0`）、`pnpm -C web test && pnpm -C web build`（**90 passed** + 构建通过，退出 `0`）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，11 张桌面/移动端截图逐张看图自审通过，退出 `0`）、`.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol`，`10.9s`，本地记录，退出 `0`）、`.agents/skills/verify-trivae/verify-agent.sh --model deepseek-flash`（`3.4s`，本地记录，退出 `0`），以及 `deepseek-flash` 隔离库真实拒答冒烟（「乐子吧你是」→ `0` 次工具调用、无 Prompt 泄露、单句礼貌拒答且命中 `is_short_plain_reply=True`）。
- **回滚说明**：单提交执行 `git revert <commit>` 并重跑 `pnpm -C web build` 即可完整回滚，无数据库 schema 变更；仅需恢复二次校准时可在 `/admin` 模型配置中切换为「强制开启」或设置 `TRIVAE_ANSWER_CALIBRATION_ENABLED=true`。

## 2026-12-11 · 统一管理后台（/admin）：动态模型热切换、分群权限与防刷护栏、Trace 思考/工具监控与运维面板

- **需求背景**：此前模型切换、群聊采集白名单、群聊 `@小号` 回复开关与私聊白名单均写死在启动环境变量中需重启服务生效，群聊权限不支持“仅自己 / 指定白名单 / 全员”细粒度控制，且缺少统一翻查 Web 与 QQ 全部查询思考过程/工具调用、分群入库滞后及手动触发补采/索引更新的管理后台。
- **改动落地**：
  - **伴生控制面存储与动态模型热重载**：新增 [runtime_control.py](../src/trivae/config/runtime_control.py)、[runtime_control_store.py](../src/trivae/config/runtime_control_store.py)（伴生 SQLite `<db_name>.control.sqlite3`，WAL 模式，与主库解耦防写锁争用；支持 `BEGIN IMMEDIATE` 原子合并配置、`PRAGMA data_version` 跨进程自动刷新、每日回复配额原子计数与 500 条循环系统事件流）及 [runtime_manager.py](../src/trivae/bootstrap/runtime_manager.py)（接入 [application.py](../src/trivae/bootstrap/application.py)，支持 Web / QQ 机器人 / 单群独立模型、最大工具轮数、推理档位与 Calibration 热切换，保留注入式测试 runtime 契约）。
  - **OneBot 实时热重载与细粒度权限**：更新 [onebot.py](../src/trivae/data/ingestion/onebot.py)、[onebot_reply.py](../src/trivae/interfaces/onebot_reply.py)、[onebot_group_reply.py](../src/trivae/interfaces/onebot_group_reply.py)、[onebot_backfill.py](../src/trivae/interfaces/onebot_backfill.py) 与 [onebot_cli.py](../src/trivae/interfaces/onebot_cli.py)：支持按群实时开关采集（缺省 `ingest_enabled=None` 继承启动白名单，不因改回复策略误开采集）、群内 `@小号` 四档权限（`off` / `admins_only` / `allowlist` / `everyone`）、管理员 QQ 号、单群/单人每日回复上限、单群冷却秒数、全局回复熔断开关、结构化 `request_id` 渠道归属及需 Token 鉴权的手动补采接口 `POST /admin/backfill`。
  - **Trace 透视、分群入库看板与 Admin HTTP API**：新增 [admin_reader.py](../src/trivae/observability/admin_reader.py)（只读检索伴生 Trace 库，按 Web/QQ 群/QQ 私聊筛选，关联 `conversation_messages.process_projection_json` 展示公开思考摘要、工具调用入参/结果/耗时、Token 与 Prompt Cache 命中率，严禁将引用核验失败的候选正文标成最终回复）、[admin_ops.py](../src/trivae/interfaces/web/admin_ops.py)（复用 `idx_messages_session_time` 与 `semantic_chunks_session_time` 覆盖索引聚合分群入库与向量同步水位，提供独立工作线程隔离 `create_application` 的单实例后台向量增量更新、手动补采与 SMTP 测试发信）、[admin_auth.py](../src/trivae/interfaces/web/admin_auth.py)（未配 `TRIVAE_ADMIN_PASSWORD` 时仅允许本机直连，对非回环监听或含 `X-Forwarded-For`/`X-Real-IP`/`Forwarded`/`X-Forwarded-Host`/非回环 `Host` 的反代请求 fail-closed 返回 `403`；配置口令后强制 HMAC 签名 HttpOnly Cookie / Bearer 鉴权）及 [admin_routes.py](../src/trivae/interfaces/web/admin_routes.py)（挂载于 [routes.py](../src/trivae/interfaces/web/routes.py) 与 [server.py](../src/trivae/interfaces/web/server.py) `/admin` SPA 回退）。
  - **暖白纸感管理后台前端**：新增 [admin.ts](../web/src/types/admin.ts)、[admin.ts (API)](../web/src/api/admin.ts)、[admin.css](../web/src/styles/admin.css) 及 [AdminConsole.vue](../web/src/components/admin/AdminConsole.vue)（总览与运维含 NapCat 扫码/手动补采/熔断/索引更新/测试邮件、模型配置、群聊与权限、思考与工具监控、用量与事件日志 5 大视图），接入 [App.vue](../web/src/App.vue) 与 [url.ts](../web/src/utils/url.ts)；同步扩展 [browser_e2e.mjs](../.agents/skills/verify-trivae/scripts/browser_e2e.mjs) 与 [verify-web.sh](../.agents/skills/verify-trivae/verify-web.sh)（隔离宿主邮件配置 `TRIVAE_ADMIN_DISABLE_MAIL_ENV_FILES=1`）并新增 [test_admin_control_plane.py](../tests/test_admin_control_plane.py) 与 [AdminConsole.test.ts](../web/tests/AdminConsole.test.ts)。
- **验证与审查**：
  - 经 2 轮独立 Codex `--deep` 审查闭环收敛：第 1 轮修复 9 项（反代免密拦截、`ingest_enabled=None` 防止部分 PATCH 误开白名单外采集、`update_config` 事务内原子合并防并发丢失、后台向量更新独立线程构造 Application、`SemanticUpdateRunner` 锁重入死锁、Vue `type="number"` 数字输入 `.trim()` 报错、禁止未通过引用核验的候选正文伪装最终回复、关联 `process_projection_json` 展示公开思考摘要、`verify-web.sh` 隔离宿主邮件配置）；第 2 轮复检再补齐 5 项收敛（`Authorization: Basic` 反代拦截、提交后失效配置缓存消除 `data_version` 竞态、前端仅在显式改动采集开关时下发 `ingest_enabled`、`verify-web.sh` 清空宿主 `TRIVAE_SMTP_*`/`TRIVAE_MAIL_*`、`text_truncated` 摘要截断标记）。公网反代部署务必配置 `TRIVAE_ADMIN_PASSWORD`。
  - 最终验证：`uv run ruff check src tests`（退出 `0`）、`uv run mypy src`（161 文件，退出 `0`）、全量 `uv run pytest -q`（**932 passed, 1 skipped**，退出 `0`）、`pnpm -C web lint && pnpm -C web test && pnpm -C web build`（**90 passed**，退出 `0`）、`.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，11 张桌面/移动端截图逐张看图自审修正状态灯/工具计数/中文索引文案/窄屏筛选栏与邮箱隔离）与 `.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol`，`15.4s`，本地记录，绑定 `qq:100:reply`/`qq:100:anchor`，退出 `0`）。
  - **部署验收**：同步后端与前端，启用独立管理口令。重启接收端和 Web，核对后台鉴权与连接状态。
- **回滚说明**：回退前后端版本，保留伴生控制库与管理口令。

## 2026-12-11 · OneBot 11 群聊 @小号 与私聊合并转发问答

- **需求背景**：支持在白名单 QQ 群内由任意成员 `@小号` 提问（限定仅检索当前群），以及在白名单私聊直接提问（全库可查），统一以 Joye Bot 风格的 QQ 合并转发卡片返回最终回答（去除行内 `[[cite:N]]` 标记，不额外附带引用消息节点，折叠态不占屏）。
- **改动落地**：
  - 新增 [onebot_group_reply.py](../src/trivae/interfaces/onebot_group_reply.py)（`OneBotGroupReplyHandler`）：识别标准消息段与 CQ 码中的 `@小号`（排除 `@全体成员`、空提问与机器人自身），保持消息正常入库并跳过重复重放；限定 `ExecutionScope(allowed_session_ids=("qq:<group_id>",))` 且仅开放消息检索能力（屏蔽会读取跨群全局备注/活跃时间的 `find_members`/`get_schema`/`execute_sql`）；支持同群单并发锁、15 秒成功发卡冷却及 WS 断连即时取消在途任务。
  - 新增 [onebot_text.py](../src/trivae/interfaces/onebot_text.py) 并更新 [onebot_reply.py](../src/trivae/interfaces/onebot_reply.py) 与 [onebot_cli.py](../src/trivae/interfaces/onebot_cli.py)：沉淀共享 `format_qq_plain_text` / `split_forward_answer_chunks` / `build_forward_nodes`（合并转发卡片仅包含 `Trivae` 最终回答气泡、不包含用户原提问；在保护行内代码、CommonMark ` ``` `/`~~~` 代码围栏与含括号原始 URL 的前提下剥离 Markdown 标题/加粗/斜体/列表/引用/反引号并转为 `【标题】`、`• ` 与柔化中文引号 `“...、...”`，彻底去除 `[[cite:N]]`）；私聊白名单回复升级为 `send_private_forward_msg`（通过 `OneBotWsActionClient` 校验回执并在断连时取消在途任务释放锁，忙碌提示仍走短文本 `send_private_msg`）；新增 `--reply-group-id` / `TRIVAE_ONEBOT_REPLY_GROUP_IDS` 独立群回复白名单；WS `echo` 路由后让出一次事件循环防回执与断连同 tick 竞态。
  - 补充 [test_onebot_ingestion.py](../tests/test_onebot_ingestion.py) 7 项测试覆盖群聊 `@小号` 与私聊合并转发、入库、CQ 码、范围与工具白名单隔离、`[[cite:N]]` 与 Markdown/代码围栏/含括号 URL/直角引号排版清理、并发/冷却/忙碌提示/发卡失败、WS 断连重连及 CLI/环境变量解析。
- **验证与审查**：
  - 群聊合并转发经 2 轮独立 Codex 审查闭环修复 3 项问题（群聊工具白名单隔离、WS 断连按连接释放锁与仅成功发卡进冷却、`echo` 后 `await asyncio.sleep(0)`）；私聊合并转发升级经第 1 轮审查一次性收敛 `No issues found.`；QQ 纯文本排版优化经 2 轮 Codex 审查闭环修复 4 项问题（行内代码通配符保护、CommonMark ` ``` `/`~~~`/嵌套围栏识别防误切注释、含括号 Markdown 链接扫描器、URL 尾贴直角引号清理）。
  - 最终验证：`uv run ruff check src tests`（退出 `0`）、`uv run mypy src`（154 文件，退出 `0`）、`uv run pytest -q`（**925 passed, 1 skipped**，退出 `0`）。
- **回滚说明**：移除 `--reply-group-id` / `TRIVAE_ONEBOT_REPLY_GROUP_IDS` 或 `TRIVAE_ONEBOT_REPLY_PRIVATE_USER_IDS` 并重启 OneBot 服务可立即关闭对应通道；代码层执行 `git revert <commit>` 即可完整回滚，无数据库 schema 变更。

## 2026-12-11 · WebUI 实时运行状态条、断线扫码、掉线邮件告警与重连自动补漏

- **需求背景**：云端运行 NapCat + `trivae-onebot` 时，此前无法在 WebUI 直观看到实时采集是否在线、今日新增条数及最近入库时间，QQ 小号掉线后难以免 SSH 扫码重连，且断线空窗期会漏收群消息。
- **改动落地**：
  - **后端状态聚合与安全扫码 API**：新增 [system_status.py](../src/trivae/interfaces/web/system_status.py) 并接入 [routes.py](../src/trivae/interfaces/web/routes.py) 与 [server.py](../src/trivae/interfaces/web/server.py)，提供 `GET /api/system/status`（复用时间索引返回 `today_message_count`、`latest_message_timestamp_ms`、语义滞后条数及本机回环 OneBot `/healthz` 探活）与 `GET /api/system/onebot-qrcode`（支持本机路径或只读 Docker 容器 PNG，校验 PNG 魔数与 ≤2MB，在线态返回 `409 ONEBOT_ALREADY_ONLINE`，非回环监听返回 `403 QR_LOCAL_ONLY`）。
  - **OneBot 重连自动补漏与心跳在线态追踪**：新增 [onebot_backfill.py](../src/trivae/interfaces/onebot_backfill.py) 并在 [onebot.py](../src/trivae/data/ingestion/onebot.py) / [onebot_cli.py](../src/trivae/interfaces/onebot_cli.py) 接入 Reverse WS `echo` 响应路由与 `meta_event` 心跳 `bot_online` 状态追踪；WS 建连前与同连接首次收到离线心跳时冻结各群基线水位 `capture_group_baselines`，通过 NapCat `get_group_msg_history`（向前翻页 `reverse_order=True`、`parse_mult_msg=True`、受控回溯上限 48h / 每群 500 条）自动补录离线空窗期消息并同步增量 FTS5。
  - **掉线防抖邮件告警**：新增 [onebot_monitor.py](../src/trivae/interfaces/onebot_monitor.py) 并注册 `trivae onebot check-health` 子命令，直接复用 [mail.py](../src/trivae/digest/mail.py) SMTP 通道，支持持续断线阈值防抖（默认 15 分钟仅发一次告警，上线后发恢复通知并重置状态）。
  - **WebUI 左下角状态条与扫码弹层**：新增 [SystemStatusBar.vue](../web/src/components/sidebar/SystemStatusBar.vue) 并接入 [App.vue](../web/src/App.vue)、[client.ts](../web/src/api/client.ts)、[contracts.ts](../web/src/types/contracts.ts) 与 [style.css](../web/src/style.css)，融入暖杂志风侧栏底部；在线显示实时状态与今日新增，断线时侧栏与顶栏同步高亮提醒，点开弹层查看 4 项运行状态与最新二维码（5 秒自动检测重连上线）；同步在 [verify-web.sh](../.agents/skills/verify-trivae/verify-web.sh)、[fixture_server.py](../.agents/skills/verify-trivae/scripts/fixture_server.py) 与 [browser_e2e.mjs](../.agents/skills/verify-trivae/scripts/browser_e2e.mjs) 隔离宿主 `TRIVAE_ONEBOT_*` 配置并补充状态弹窗截图校验。
  - **部署**：启用采集状态检查、扫码重连和定时邮件巡检，告警收件人与凭据由本机配置提供。
- **验证与审查**：
  - 离线校验：`uv run ruff check src tests`、`uv run mypy src`（152 文件）、全量 `uv run pytest -q`（**917 passed, 1 skipped**，后补测定向 38 passed 含 `test_repo_guardrails.py`）、`pnpm -C web test`（**88 passed**）、`pnpm -C web build` 与 `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`，6 张桌面/移动端/弹窗截图看图自审打磨中文索引文案与日期格式）全绿退出 `0`。
  - 经 2 轮独立 Codex `--deep` 审查闭环修复 7 项问题：非回环禁用二维码端点（`403 QR_LOCAL_ONLY`）、WS 建连前与同连接离线心跳冻结补采水位防实时消息竞态、NapCat 翻页方向修正为 `reverse_order=True`、心跳 `status.online=false` 离线感知并保持 `ignored` 契约、新群首次补采严守 `max_lookback_hours`、`verify-web.sh` 隔离宿主 OneBot 环境变量。
  - 实机验证重连补采、状态接口和在线态二维码保护。SMTP 接受告警邮件不代表收件箱到达。
- **回滚说明**：停用巡检定时器，恢复上一版服务与状态配置。

## 2026-12-11 · 前端暖白纸感极简重构与对话归档功能

- **改动落地**：
  - **暖白纸感视觉与阅读流重构**：重写 [style.css](../web/src/style.css) 与核心页面组件（[App.vue](../web/src/App.vue)、[ChatComposer.vue](../web/src/components/composer/ChatComposer.vue)、[AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue)、[SourcesBlock.vue](../web/src/components/chat/SourcesBlock.vue)、[SourceSidePanel.vue](../web/src/components/chat/SourceSidePanel.vue)），采用暖宣纸底色 + 亚麻石侧栏 + 深墨正文字体 + 松墨绿点缀；新对话空态改为问候语 + 输入框 + 3 个高频快捷提示胶囊（「近 24 小时有价值的讨论」「最近一周的精华讨论」「近期分享的资源与链接」）居中排布；彻底移除「本地工作空间」「群聊知识助手」「划选回答内容可引用追问」「基于 XXX 的聊天记录」「追问此节」浮标及每轮重复头像标题栏，保留静默划词引用追问。
  - **顶栏范围下拉与默认即用**：用 [ScopeSwitcher.vue](../web/src/components/sidebar/ScopeSwitcher.vue) 替代原左侧上下割裂的 `SourceScopeSidebar`，支持搜索群聊与一键切换；打开首页自动进入上次选择范围（默认「全部群聊」），不再停留在不可输入的未选空态；侧栏 [ConversationSidebar.vue](../web/src/components/sidebar/ConversationSidebar.vue) 全部留给「新建对话 + 搜索 + 单行标题历史列表 + 底部已归档入口」。
  - **对话归档端到端闭环**：在 [sqlite.py](../src/trivae/conversation/sqlite.py)、[sqlite_queries.py](../src/trivae/conversation/sqlite_queries.py)、[application.py](../src/trivae/bootstrap/application.py) 及 [routes.py](../src/trivae/interfaces/web/routes.py) 新增 nullable `archived_at` 兼容迁移、`GET /api/conversations?archived=true` 过滤与 `PATCH /api/conversations/{id}` 归档切换；前端支持一键静默归档 + 4 秒悬浮「撤销」提示（置于 `main[inert]` 外以兼容移动端）、`···` 菜单重命名/删除与「已归档」列表查看恢复；同步更新 [browser_e2e.mjs](../.agents/skills/verify-trivae/scripts/browser_e2e.mjs) 适配顶栏范围下拉。
- **审查与验证**：
  - 经 2 轮 Codex `--deep` 独立审查闭环修复 5 项真实缺陷：生成中归档保留后台流式缓冲且落库不覆盖 `archived_at`、结束摘要携带 `archived_at` 时不回插普通列表、范围下拉与行菜单在 capture 阶段消费 Esc 且不影响侧栏/来源抽屉 Esc 关闭、移动端撤销提示移出 `main[inert]`。
  - 最终全量验证：`uv run ruff check src tests`、`uv run mypy src`（149 文件）、`uv run pytest`、`pnpm -C web lint`、`pnpm -C web test`（85 passed）、`pnpm -C web build` 与 `.agents/skills/verify-trivae/verify-web.sh`（桌面/移动端 5 张截图逐张看图自审）全部通过。
- **回滚说明**：`git revert <commit>` 即可回退全部代码；SQLite `archived_at` 为可空新增列，回滚后旧版代码仍可正常读写既有会话数据（仅不再隐藏已归档对话）。

## 2026-12-11 · 精简 verify-trivae 验收体系并固化看图自审与默认真实模型冒烟

- **改动落地**：
  - **删除冗余脚本与静态地图**：移除与常规 `pytest` 重复的 `verify.sh` 及 8 份静态手写 `features/*.md` 清单，重写 [.agents/skills/verify-trivae/SKILL.md](../.agents/skills/verify-trivae/SKILL.md) 聚焦两类不可替代的真实端到端闭环。
  - **浏览器 E2E 多态/双视口截图与看图自审**：升级 [browser_e2e.mjs](../.agents/skills/verify-trivae/scripts/browser_e2e.mjs)，补齐桌面（`1280×850`）与移动端（`390×844`）无横向溢出断言、移动端来源抽屉（`role="dialog"`）回读验证及 5 张关键态截图输出，在 [AGENTS.md](../AGENTS.md) 固化“改 `web/` 必跑 `verify-web.sh` 并逐张读图自审修正”闭环。
  - **真实大模型冒烟开箱即用**：重构 [verify-agent.sh](../.agents/skills/verify-trivae/verify-agent.sh) 与 [real_agent_smoke.py](../.agents/skills/verify-trivae/scripts/real_agent_smoke.py)，移除人工授权门禁与硬编码 `deepseek` 限制，默认复用本机 `.env` / `config/models.yaml` / OAuth 查询模型（可选 `--model <profile>`）在隔离合成库上跑有限轮次冒烟（≤6 模型轮次、≤4 工具轮次、清除实验性 `run_tool_evidence_budget` 覆盖以免未知 context window 模型触发 `ToolResultBudgetError`，并修正原提问的悬空指代）；同步 [AGENTS.md](../AGENTS.md)、[REVIEW.md](../REVIEW.md) 与 [PROJECT_STATUS.md](PROJECT_STATUS.md)（用户明确本次跳过 `codex-review`）。
- **验证输出**：
  - `.agents/skills/verify-trivae/verify-web.sh` 退出 `0`（`BROWSER_E2E_PASS`，5 张桌面/移动端截图逐张看图自审无遮挡、无溢出）；`verify-web.sh --negative-control` 按预期失败（退出 `1`）。
  - `.agents/skills/verify-trivae/verify-agent.sh`（`gpt-6.2-sol`，`13.8s`，`tools=["lexical_search", "get_message_context"]`，本地记录）与 `--model deepseek-flash`（`7.0s`，本地记录）均退出 `0` 并绑定 `qq:100:reply`。
  - `uv run ruff check src tests`、`uv run mypy src`（149 文件）与 `uv run pytest -q tests/test_repo_guardrails.py`（3 passed）均退出 `0`。
- **回滚说明**：单提交 `git revert <commit>` 即可完整恢复原 `verify-trivae` 文件与 `AGENTS.md`/`REVIEW.md` 条文，无运行时数据或 schema 影响。

## 2026-12-10 · 公网 Basic Auth 反代与低配服务器线上慢查询/失败根因修复

- **问题根因**：一次线上查询在 197 秒后以 `TRUSTED_METADATA_UNAVAILABLE` 失败。
  1. **OneBot 合并转发未适配 + 空正文引用崩溃**：NapCat/OneBot 11 将合并转发子节点放在 `forward.data.content` 而非 `data.messages`，导致 JoyeBot 精华合并转发被判为未展开且根正文被置空；叠加群内空消息段（`message: []`），模型引用后在 [finalization.py](../src/trivae/query/evidence/finalization.py) 触发 `canonical message excerpt is empty` 导致整篇已生成回答作废。
  2. **词法就绪全表扫 FTS5 与并发写丢缓存（`85.5s`）**：[sqlite_lexical_read.py](../src/trivae/data/storage/sqlite_lexical_read.py) 冷启动执行 `SELECT COUNT(*) FROM messages_fts`（云端实测 `31.4s`）+ `COUNT(*) FROM messages`（`7.8s`），期间 `trivae-onebot` 写入使 `PRAGMA data_version` 递增导致缓存未落盘，同次 `lexical_search` 连跑两遍。
  3. **Trace 与消息写入抢锁 + 百万行缺索引写锁阻塞（`70s+` `TRACE.APPEND_FAILED` & `ConversationPersistenceError`）**：[observability/sqlite.py](../src/trivae/observability/sqlite.py) 将 `traces`/`trace_events` 与主库共用 `trivae.sqlite3`；[onebot.py](../src/trivae/data/ingestion/onebot.py) 每条消息在 `BEGIN IMMEDIATE` 写事务内查 `MAX(source_record_index) FROM message_sources WHERE source_id = ?`，因缺少以 `source_id` 打头的覆盖索引导致全扫 117 万行（热盘 `104.8ms` / 冷盘 `23s`）；同时默认 `mmap_size=1GB` 在 2C2G 上将 `trivae-onebot` 推至 `716MB` RSS 与 `781MB` Swap。
  4. **转发覆盖率全库冷扫并发失败（`15.0s` `EXECUTION_ERROR`）**：[sqlite_read.py](../src/trivae/data/storage/sqlite_read.py) 的 `forward_content_gaps(scope)` 未按 `scope` 下推且未包单快照事务，每次 `canonical_revision` 变动都重扫全库转发并在并发入库时报错。
- **改动落地**：
  - [onebot_segments.py](../src/trivae/data/ingestion/onebot_segments.py)、[qq_forward.py](../src/trivae/data/ingestion/qq_forward.py)、[sqlite_lexical.py](../src/trivae/data/storage/sqlite_lexical.py)、[onebot.py](../src/trivae/data/ingestion/onebot.py)：递归归一化 OneBot `forward.data.content` 为标准 `messages` 树（并向后兼容已落盘旧记录），增量同步新增与 `enriched` 补齐的转发子消息至 `forwarded_messages`/`messages_fts`/`messages_han_fts`；[finalization.py](../src/trivae/query/evidence/finalization.py) 为合法无正文消息生成确定性只读摘要（`[未展开合并转发]`/`[已撤回消息]`/`[空消息]`）。
  - [sqlite_lexical_read.py](../src/trivae/data/storage/sqlite_lexical_read.py)、[sqlite_read.py](../src/trivae/data/storage/sqlite_read.py)：冷校验改查 `messages_fts_docsize` 与触发器维护的 `canonical_message_count`，修复并发写后缓存丢失并跨线程共享已验证指纹；`forward_content_gaps(scope)` 按群/时间范围走索引单快照查询，全局 `_read_forward_inventory` 包裹 `_read_snapshot`。
  - [observability/sqlite.py](../src/trivae/observability/sqlite.py)、[application.py](../src/trivae/bootstrap/application.py)、[sqlite.py](../src/trivae/data/storage/sqlite.py)、[sqlite_pragmas.py](../src/trivae/data/storage/sqlite_pragmas.py)：运行期 Trace 解耦至伴生库 `<db_name>.traces.sqlite3`（保留旧库只读兼容），新增 `idx_message_sources_source_record(source_id, source_record_index)` 覆盖索引，新增 `TRIVAE_SQLITE_MMAP_BYTES` / `TRIVAE_SQLITE_CACHE_KB` 内存上限环境变量（含显式 `0` 生效）。
  - **运维**：调整反向代理的流式响应、SQLite 内存预算和消息来源索引，补齐转发子消息。
- **验证与审查**：
  - 离线校验：`uv run ruff check src tests`、`uv run mypy src`（149 文件）与全量 `uv run pytest -q`（**912 passed, 1 skipped**，含新增 4 项故障回归与 `EXPLAIN QUERY PLAN` 索引护栏）均退出 `0`；经 2 轮 Codex `--deep` 独立审查闭环修复旧版 `data.content` 补齐、伴生 Trace 文件名防撞、零值 PRAGMA 与嵌套转发 `seq` 同步（为兼容既有本地库及 864k 冻结评测快照，刻意维持 `qq-forward-occurrence-v1` 不强制全库重建）。
  - 线上同题实测从 197 秒报错改善到 21.33 秒成功，词法检索从 85.5 秒降至 110 毫秒，产出 49 条可验证引用。
- **回滚说明**：恢复旧版源码和配置。若回退到不支持部分转发格式的版本，需要重建对应的检索索引。

## 2026-12-10 · OpenAI 兼容在线 Embedding API 与低配服务器全栈上云

- **需求背景**：为脱离本机 Mac 休眠限制并在低配服务器（免装 PyTorch / `sentence-transformers`）上保留完整 `sqlite-vec` 语义检索、混合检索与 24 小时 OneBot 实时入库，新增标准 OpenAI `/embeddings` HTTP Provider 并完成云端全栈部署。
- **改动落地**：
  - 新增 [embedding_api.py](../src/trivae/retrieval/semantic/embedding_api.py)（`OpenAICompatibleEmbeddingProvider` + `create_embedding_provider`），与 [embedding.py](../src/trivae/retrieval/semantic/embedding.py) 共享文本校验、query instruction 拼接与 float64 L2 归一化；支持 `TRIVAE_EMBEDDING_PROVIDER=openai-compatible`、`TRIVAE_EMBEDDING_BASE_URL`、`TRIVAE_EMBEDDING_KEY`、`TRIVAE_EMBEDDING_MODEL`、`TRIVAE_EMBEDDING_DIMENSION`、`TRIVAE_EMBEDDING_IDENTITY_PROVIDER`（允许在实测向量空间一致的前提下显式复用既有 `Qwen/Qwen3-Embedding-0.6B` 派生库）；HTTP 错误仅暴露状态码与受限 `error.type`/`error.code`，不回显响应正文或密钥。
  - 接入 [application.py](../src/trivae/bootstrap/application.py)、[import_indexes.py](../src/trivae/bootstrap/import_indexes.py)（语义待办懒加载 `.env` 局部字典）、[semantic.py](../src/trivae/interfaces/cli/semantic.py)（非侵入读取 `.env` 装配 provider）、[semantic/\_\_init\_\_.py](../src/trivae/retrieval/semantic/__init__.py) 与 [retrieval/\_\_init\_\_.py](../src/trivae/retrieval/__init__.py)；补充 [test_semantic_retrieval.py](../tests/test_semantic_retrieval.py) 4 项单测并修复 [test_onebot_ingestion.py](../tests/test_onebot_ingestion.py) 中 `test_cli_requires_explicit_token` 的 `os.environ` 隔离。
  - **云端部署**：使用轻量运行环境和在线向量服务，启用 Web、OneBot 和定时增量索引。
- **验证与审查**：
  - 硅基流动 `Qwen/Qwen3-Embedding-0.6B` 与本机模型交叉验证余弦相似度：Doc `0.999813`、Query `0.999852`（退出 `0`）；本机真实增量 `trivae semantic update`（1,029 条 / 116 块 / 2.8s API）与 `trivae semantic smoke`（912ms）退出 `0`。
  - 离线校验：`uv run ruff check src tests`（退出 `0`）、`uv run mypy src`（149 文件，退出 `0`）、`uv run pytest -q tests/test_auto_import.py tests/test_semantic_retrieval.py tests/test_import_index_updates.py tests/test_repo_guardrails.py tests/test_onebot_ingestion.py`（**66 passed**，退出 `0`；此前全量 `907 passed, 1 skipped`）；2 轮 Codex 独立审查收敛至 `No issues found.`。
  - 云端验证通过，接收端在线，Web 就绪，语义检索冒烟成功。
- **回滚说明**：切回原有嵌入服务配置与匹配的索引，并恢复旧版应用。

## 2026-12-10 · OneBot 11 实时群聊入库、词法增量同步与向量热尾容忍

- **需求背景**：在保留现有大号 QCE 历史导入与多源检索架构的前提下，新增与协议端解耦的 OneBot 11 实时入库链路，供 QQ 小号常驻群聊持续沉淀新消息并即时可搜；同时解决实时新消息到来后 `semantic_search` / `hybrid_search` 立刻报 `SemanticIndexStale` 的问题（暂不做多租户个人画像隔离）。
- **改动落地**：
  - **OneBot 11 归一化与实时入库**：新增 [onebot_segments.py](../src/trivae/data/ingestion/onebot_segments.py) 与 [onebot.py](../src/trivae/data/ingestion/onebot.py)，支持标准 OneBot 11 数组消息段与 CQ 码字符串、`group_recall` 撤回同步、群白名单强校验、`onebot:<message_id>` 防撞命名空间与双向回复链对齐；与 QCE 历史库共用 `chat_sessions` / `users`（按已落库消息与 `qq:uid:*` 确定性合并发送者身份并保留既有群名与备注）。
  - **词法 FTS5 同事务增量同步与 O(1) 就绪缓存**：在 [sqlite_lexical.py](../src/trivae/data/storage/sqlite_lexical.py) 新增 `sync_lexical_inserted_message` / `sync_lexical_metadata_revision`，写入消息或撤回时在同事务内同步更新 `messages_fts`、`messages_han_fts` 与水位；在 [sqlite_lexical_read.py](../src/trivae/data/storage/sqlite_lexical_read.py) 新增 `_is_verified_incremental_advance`，同 schema 下词法水位与触发器计数同步单调推进时免重跑三表全量 `COUNT(*)`。
  - **向量库纯末尾热尾容忍与 `trivae semantic update`**：在 [sqlite_forward.py](../src/trivae/data/storage/sqlite_forward.py)、[sqlite_read.py](../src/trivae/data/storage/sqlite_read.py)、[structured.py](../src/trivae/retrieval/structured.py)、[contracts.py](../src/trivae/retrieval/semantic/contracts.py)、[index.py](../src/trivae/retrieval/semantic/index.py)、[retrieval.py](../src/trivae/retrieval/semantic/retrieval.py) 与 [hybrid.py](../src/trivae/retrieval/hybrid.py) 中，基于 `canonical_message_changes` 与各群已索引 chunk 最大 `end_timestamp` 严格验证变更全为严格晚于索引尾端的纯 `INSERT`：满足时允许 `semantic_search` / `hybrid_search` 以 `partial` + `known_gaps=("semantic_index_lagging_tail",)` 继续融合历史向量与实时 FTS5，任何原地修改、删行、转发补齐或向旧区间补录迟到消息仍显式报 `SEMANTIC_INDEX_STALE`；在 [application.py](../src/trivae/bootstrap/application.py)、[parser.py](../src/trivae/interfaces/cli/parser.py) 与 [semantic.py](../src/trivae/interfaces/cli/semantic.py) 暴露 `trivae semantic update` 增量更新入口。
  - **接收端与 CLI**：新增 [onebot_cli.py](../src/trivae/interfaces/onebot_cli.py) 并在 [parser.py](../src/trivae/interfaces/cli/parser.py) / [\_\_init\_\_.py](../src/trivae/interfaces/cli/__init__.py) 注册 `trivae onebot serve`，提供强制鉴权（`--token` / `TRIVAE_ONEBOT_TOKEN`）的 Reverse WebSocket（`/onebot/v11/ws`，拒浏览器 `Origin`）、HTTP POST（`/onebot/v11/events`，支持 Bearer 与 `X-Signature`）及 `/healthz`；SQLite 写锁争用时 HTTP 返回 `503`、WS 记错并保活不断连。
  - **测试与审查**：新增 [test_onebot_ingestion.py](../tests/test_onebot_ingestion.py)（10 项测试）并更新 [test_semantic_retrieval.py](../tests/test_semantic_retrieval.py) 与 [test_cli.py](../tests/test_cli.py)；OneBot 入库与热尾容忍各经 2 轮独立 Codex `--deep` 审查收敛至 `0 Important`。
- **验证与回滚**：`uv run ruff check src tests`、`uv run mypy src`（147 源文件）、`uv run pytest -q`（**903 passed, 1 skipped**）均退出 `0`。工作区含既有未提交改动（`config/models.yaml`、`docs/PROJECT_STATUS.md`、`docs/guides/configuration.md`、`tests/test_dotenv.py`、`tests/test_model_configuration.py`），暂未自动提交；回滚本任务时先停 `trivae onebot serve`，删除新增 4 文件（`onebot.py`、`onebot_segments.py`、`onebot_cli.py`、`test_onebot_ingestion.py`），并仅还原本任务修改的 12 个文件（`sqlite_lexical.py`、`sqlite_lexical_read.py`、`sqlite_forward.py`、`sqlite_read.py`、`structured.py`、`semantic/contracts.py`、`semantic/index.py`、`semantic/retrieval.py`、`hybrid.py`、`application.py`、`cli/__init__.py`、`cli/parser.py`、`cli/semantic.py`、`test_semantic_retrieval.py`、`test_cli.py`、`DEVLOG.md`），无 schema 破坏性变更。

## 2026-12-09 · 精简阅读提示与「复制回答和命中的消息」

- **需求背景**：
  1. 回答底部「阅读提示」长期展示 `部分工具只返回了部分结果`、`检索未覆盖全部相关消息`、`部分转发正文缺失` 等防御性免责提示，干扰阅读，用户希望改为展示检索命中数、引用来源数、时间范围及真正必要的错误/不足提示；
  2. 需要支持在复制回答的同时一并复制命中的来源消息完整正文，便于直接粘贴给其他大模型详细解释。
- **改动落地**：
  - **后端投影与批量原文读取**：[streaming.py](../src/trivae/query/streaming.py) 与 [process.py](../src/trivae/conversation/process.py) 按 `(session_id, internal_message_id)` 跨轮去重检索命中消息（`search_hit_messages`）并保留 `hit_items`/`total_hits`/`retrieved_count`；[projection.py](../src/trivae/interfaces/web/projection.py) 与 [streaming.py](../src/trivae/interfaces/web/streaming.py) 投影 `resolved_time_range`、`retrieval_coverage` 与 `retrieval_windows`；[conversation.py](../src/trivae/interfaces/web/conversation.py) 与 [routes.py](../src/trivae/interfaces/web/routes.py) 新增 `GET /api/conversations/{conversation_id}/messages/{ordinal}/sources/messages` 批量在 trusted scope 内读取引用来源的完整 canonical 正文（异常单条回退摘录）。
  - **前端阅读提示与一键复制回答+消息**：[presentation.ts](../web/src/utils/presentation.ts)、[markdown.ts](../web/src/utils/markdown.ts)、[chat.ts](../web/src/stores/chat.ts)、[contracts.ts](../web/src/types/contracts.ts)、[client.ts](../web/src/api/client.ts)、[AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue)、[App.vue](../web/src/App.vue) 与 [style.css](../web/src/style.css) 过滤防御性覆盖/转发提示（原始字段仍在 [TraceFooter.vue](../web/src/components/chat/TraceFooter.vue) 保留），改用 Host 去重命中数、时间窗覆盖、单侧/多窗/检索 `query` 时间范围与真实报错；新增「复制回答和命中的消息」按钮（保留行内 `[N]` 与段落末尾 `（来源：[N]）`，仅存在截断摘录时按需单次拉取完整正文并缓存）。
  - 补充 [test_web_server.py](../tests/test_web_server.py)、[test_web_streaming_contract.py](../tests/test_web_streaming_contract.py)、[AssistantTurn.test.ts](../web/tests/AssistantTurn.test.ts) 与 [chatStore.test.ts](../web/tests/chatStore.test.ts) 回归测试。
- **验证与审查**：`uv run ruff check src tests`、`uv run mypy src`（144 源文件）、`pnpm -C web test`（**83 passed**）、`pnpm -C web build`、`uv run pytest -q`（**893 passed, 1 skipped**）与 `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`）全绿退出 `0`；2 轮 Codex 审查闭环修复块尾来源保留、语义/多轮检索按消息去重、分页窗口覆盖汇总、同窗筛选去重与单侧/搜索时间窗展示。

## 2026-12-09 · 分栏来源上下文、统一引用角标、划词引用追问与可读性升级

- **问题根因**（源自实机问答 Trace 本地记录 及 UI 实测）：
  1. 宽泛主题回答按原帖流水账平铺 8 个重叠大节、中后段压成 250+ 字文字墙与行内 `①②③④`，且虚线下划线原话与绿色圆形角标混用，阅读负担重；
  2. 点击来源以全屏遮罩 `<dialog>` 盖住主回答，且卡片同时展示摘录与需二次点击展开的完整原文，视觉重复；命中 QQ 合并转发子消息（如 JoyeBot 长回答）时，仅返回转发容器内消息，看不到外层群聊是谁 `@bot` 提问触发的；
  3. 缺少针对回答局部观点的轻量引用追问与原始消息锚点下钻入口。
- **改动落地**：
  - **右侧分栏单来源聚焦检视器与外层转发上下文**：新增 [SourceSidePanel.vue](../web/src/components/chat/SourceSidePanel.vue) 并在 [App.vue](../web/src/App.vue)、[SourcesBlock.vue](../web/src/components/chat/SourcesBlock.vue)、[style.css](../web/src/style.css) 落地桌面端左右分栏（中等视口自动临时收起左导航、窄屏回退抽屉）；点开即自动拉取完整群聊上下文，命中原消息深色高亮、未命中上下文浅色弱化、消除摘录与原文重复，转发技术溯源收进折叠 `<details>`；[conversation.py](../src/trivae/interfaces/web/conversation.py) 与 [projection.py](../src/trivae/interfaces/web/projection.py) 为合并转发子消息补充同 `scope` 下的外层群聊前后邻居（`outer_before` / `outer_after`）。
  - **统一引用角标与划词/分块引用追问**：[markdown.ts](../web/src/utils/markdown.ts) 移除偶发触发的虚线下划线引用，统一渲染为低干扰上标角标，并新增用户追问引用块拆分；[AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue)、[ChatComposer.vue](../web/src/components/composer/ChatComposer.vue)、[chat.ts](../web/src/stores/chat.ts) 支持划词浮层「引用追问」、分块「追问此节」、输入框引用条/一键快捷追问及失败重试保留引用；[contracts.py](../src/trivae/interfaces/web/contracts.py)、[conversation.py](../src/trivae/interfaces/web/conversation.py)、[streaming.py](../src/trivae/interfaces/web/streaming.py) 与 [contracts.py](../src/trivae/query/contracts.py) 由后端从持久化 `answer_artifact` 解析可信消息锚点（含转发 `outer root_message_id` 与平台消息 ID 回复能力标记）注入当轮 runtime 探索提示而不污染落库正文；[contracts.py](../src/trivae/conversation/contracts.py) 剥离历史上下文中的 `[[cite:N]]`。
  - **首轮回答结构收紧与 E2E 同步**：[prompt.py](../src/trivae/query/runtime/prompt.py) 明确多主题问题采用「2–3 句总览 + 3–5 个跨帖合并主题块 + 讲透要点、去碎片与文字墙」；同步更新 [browser_e2e.mjs](../.agents/skills/verify-trivae/scripts/browser_e2e.mjs) 校验分栏不遮挡与自动原文加载，补齐前后端单测。
- **验证与审查**：`uv run ruff check src tests`、`uv run mypy src`（144 源文件）、`uv run pytest -q`（**891 passed, 1 skipped**）、`pnpm -C web test`（**78 passed**）、`pnpm -C web build` 与 `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`）全绿退出 `0`；2 轮 Codex `--deep` 审查闭环修复跨段划选来源收集、重试丢 quote 与无平台 ID 转发子消息禁用 `include_replies=true` 共 4 项问题。

## 2026-12-09 · 实用性优先检索与总结、校准去阻塞及前端核验提示

- **问题根因**（源自实机长周报 Trace 本地记录）：
  1. 3,901 条消息的大时间窗中，主 Agent 仅以 `limit=20–25` 盲抽 146 条（3.7%、耗用 6.4% 证据预算），且搜到 3 篇 bot 日报仅展开 1 篇，导致高价值项目/链接与深度讨论被水群淹没、输出沦为两句话报菜名；
  2. 独立校准在 `deepseek-flash` `reasoning_effort="low"` 下单次飙出 `8,140` reasoning tokens（非流式阻塞 `38.3s`，占总耗时 65%）；
  3. 前端「正在核验」状态仅挂在回答顶部头像旁，长文本滚到底部后完全不可见，输入框仍显示「正在检索与整理」，体感如卡死。
- **改动落地**：
  - [prompt.py](../src/trivae/query/runtime/prompt.py)、[calibration_patch.py](../src/trivae/query/calibration_patch.py)、[orchestrator.py](../src/trivae/query/orchestrator.py)：大时间窗总结改为高信号全窗检索（`lexical_search(keyword="https")` 匹配 FTS5 exact ASCII token 捞取全部外链 + `get_recent_messages(min_chars=80, limit=400–600)` 过滤短水群直达长讨论/日报 + 单轮并行 `get_message_context` 读完整正文）；将「实用价值、讲清是什么/干什么、逐字保留可点击 URL、宁缺毋滥过滤水群、JoyeBot 问答与日报作为一级干货完整保留」设为综合首要目标，并移除把 `JoyeBot` 标为风险来源的静态告警；进一步收紧多主题回答的信息架构（开篇总览 + 3–6 个互斥主题分节、禁止按原帖平铺重复）与 Markdown 排版契约（`###` 标题 + `\n` + `- ` 要点列表，禁止 0 换行文字墙），`CALIBRATION_AUDIT_PROMPT` 聚焦硬伤保底并明令保留细节、Markdown 结构、JoyeBot 干货与链接；`answer_shape` 新增 `content_block_newline_counts` 便于在 Trace 中直接观测排版退化。
  - [structured.py](../src/trivae/retrieval/structured.py)、[sqlite_read_helpers.py](../src/trivae/data/storage/sqlite_read_helpers.py)、[contracts.py](../src/trivae/capabilities/contracts.py)、[recent_messages.py](../src/trivae/capabilities/recent_messages.py)、[openai_tools.py](../src/trivae/query/runtime/openai_tools.py)、[tool_records.py](../src/trivae/query/evidence/tool_records.py)：为 `get_recent_messages` 新增可选 `min_chars` 字符下限过滤（含 cursor 延续一致性），支持在密集大窗口跳过短水群直接覆盖全部长分享、深度讨论与日报；同步修复 `_group_recent_records` 仅按时间边界分组导致同窗无筛选探查与 `min_chars=80` 扫描混算触发 `COVERAGE_MISMATCH` 的根因，改为按 `(start_timestamp, end_timestamp, frozenset(session_ids), frozenset(sender_user_ids), min_chars)` 分组。
  - 新增 [inline_citations.py](../src/trivae/query/evidence/inline_citations.py) 并接入 [finalization.py](../src/trivae/query/evidence/finalization.py)、[calibration_evidence.py](../src/trivae/query/calibration_evidence.py)：确定性将正文内已验证 handle（`[mN-K]` / `（mN-K、mN-K2）`）编译为权威全局序号 `[[cite:N]]` 并剥离未绑定内部编号（彻底杜绝正文中裸露 `m3-5`），校准前自动还原回 run-local handle。
  - [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py)、[calibration.py](../src/trivae/query/calibration.py)、[types.py](../src/trivae/query/evidence/types.py)：`deepseek-flash` 校准阶段切换为 `reasoning_effort="none"`（实测校准由 `38.3s` 降至 `4.66s`），默认校准超时由 `90s` 收紧至 `25s`，单消息 `MAX_SOURCE_URLS` 由 `12` 提升至 `32`。
  - [markdown.ts](../web/src/utils/markdown.ts)、[AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue)、[ChatComposer.vue](../web/src/components/composer/ChatComposer.vue)、[App.vue](../web/src/App.vue)、[style.css](../web/src/style.css)：将紧跟原话的 `[[cite:N]]` 渲染为可直接点击弹窗看原消息的柔和虚线原话按钮（`.inline-quote-cite`），其余渲染为极简行内角标（`.inline-cite-badge`），段内来源已全数行内绑定时自动收起段尾冗余 `[44]..[50]` 按钮；流式期隐藏未编译 handle、复制正文自动清除 `[[cite:N]]`；在正文底部与输入框同步展示校准状态，并优化 `.answer-blocks` 分块留白、章节标题分隔线与列表层次。
  - 同步补充/更新 [test_agent_runtime.py](../tests/test_agent_runtime.py)、[test_evaluation_platform.py](../tests/test_evaluation_platform.py)、[test_recent_messages.py](../tests/test_recent_messages.py)、[test_temporal_overview_coverage.py](../tests/test_temporal_overview_coverage.py)、[test_evidence.py](../tests/test_evidence.py)、[test_observability.py](../tests/test_observability.py)、[AssistantTurn.test.ts](../web/tests/AssistantTurn.test.ts) 与 [ChatComposer.test.ts](../web/tests/ChatComposer.test.ts)。
- **离线验证**：`uv run ruff check src tests`、`uv run mypy src`（144 源文件）、`uv run pytest -q`（**889 passed, 1 skipped**）、`pnpm -C web test`（**75 passed**）与 `pnpm -C web build` 均退出 `0`；2 轮 Codex 审查闭环。

## 2026-12-09 · 全栈性能与 Web UI 体验重构（Wave 1–4：`feat/ux-100x-overhaul`）

- **Wave 1（异步事件循环解耦、SQLite 索引/PRAGMA、预热与前端样式瘦身）**：
  - 新增 [sqlite_pragmas.py](../src/trivae/data/storage/sqlite_pragmas.py)：统一配置 `busy_timeout=10000`、`synchronous=NORMAL`、`temp_store=MEMORY`、`cache_size=-65536`、`mmap_size=1GB` 与线程隔离只读连接池 `ThreadLocalReadConnectionPool`（通过 `threading.local` 绑定 `_ThreadConnectionHandle` 在工作线程退出时确定性关闭回收连接）。
  - [sqlite.py](../src/trivae/data/storage/sqlite.py)、[sqlite_forward.py](../src/trivae/data/storage/sqlite_forward.py)、[sqlite_read.py](../src/trivae/data/storage/sqlite_read.py)：新增 `idx_messages_time` 与转发根部分索引 `idx_messages_forward_roots`、移除重复索引 `idx_messages_session_source_id`；通过 `_ensure_trigger` 避免无变更启动重建触发器；在 4 个修订触发器中原子维护 `canonical_message_count` 及连续水位校验键 `canonical_message_count_revision`（防回滚旧版本写入后读到过期计数）。
  - [openai_tools.py](../src/trivae/query/runtime/openai_tools.py)、[contracts.py](../src/trivae/query/runtime/contracts.py)、[collector.py](../src/trivae/observability/collector.py)、[routes.py](../src/trivae/interfaces/web/routes.py)、[server.py](../src/trivae/interfaces/web/server.py)、[streaming.py](../src/trivae/interfaces/web/streaming.py)、[application.py](../src/trivae/bootstrap/application.py)：同步检索/embedding 工具经 `asyncio.to_thread` 下沉工作线程并以 `tool_execution_lock` 保持同轮预算结算确定性；`TraceCollector` 在 `query.completed/failed/aborted` 后封口丢弃滞后后台事件；`TraceStore`/`ConversationStore`/`SentenceTransformer` 补齐线程安全锁与 `local_files_only=True` 后台预热；`/assets/` 启用 immutable 缓存；修复 [runtime_projection.py](../src/trivae/query/runtime/runtime_projection.py) 对 SDK `output_tokens_details.reasoning_tokens` 的提取，及 [AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue) 静默丢弃 error 块的缺陷；移除未使用的 `@nuxt/ui`（`-202` npm 包，生产 CSS `205 kB → 30.24 kB / 7.06 kB gzip`）。
- **Wave 2（Web API O(1) 化与 60fps 前端渲染）**：
  - 新增 [sqlite_queries.py](../src/trivae/conversation/sqlite_queries.py) 并接入 [sqlite.py](../src/trivae/conversation/sqlite.py)、[projection.py](../src/trivae/interfaces/web/projection.py)、[conversation.py](../src/trivae/interfaces/web/conversation.py)、[streaming.py](../src/trivae/query/streaming.py)：单条 CTE 替代会话列表 `3N+1` 查询，增加 `idx_conversations_updated`、`get_conversation_scope`、`get_message_with_scope`、`commit_turn_fast`；`stream.end` 直接返回 `message_ordinal` 与 `conversation_summary`；透传 `calibration.started`/`calibration.completed` 流式阶段事件。
  - [markdown.ts](../web/src/utils/markdown.ts)、[chat.ts](../web/src/stores/chat.ts)、[conversations.ts](../web/src/stores/conversations.ts)、[App.vue](../web/src/App.vue)、[AssistantTurn.vue](../web/src/components/chat/AssistantTurn.vue)、[SourcesBlock.vue](../web/src/components/chat/SourcesBlock.vue)、[ConversationSidebar.vue](../web/src/components/sidebar/ConversationSidebar.vue)：实现 `rAF` 增量合帧、`renderTick` 浅层滚动监听、块级增量 Markdown 渲染、多会话并发流式提问、侧栏 stale-while-revalidate 刷新与 `upsertSummary` 原地置顶、来源钻取上下文由 `(0,0)` 升级为 `±3` 条聊天上下文并支持失败/中止一键重试。
- **Wave 3（并行召回、零重复展开、批量水化与轮次压缩）**：
  - [hybrid.py](../src/trivae/retrieval/hybrid.py) 真正并行执行 FTS5 + Dense 语义召回；[context.py](../src/trivae/retrieval/context.py) 与 [retrieval.py](../src/trivae/retrieval/semantic/retrieval.py) 通过 `preloaded_cores` 消除语义检索重复 `read_message_range` SQL；[sqlite_lexical_read.py](../src/trivae/data/storage/sqlite_lexical_read.py) 批量 `IN (...)` 水化；[transcript.py](../src/trivae/query/evidence/transcript.py) 与 [projection.py](../src/trivae/query/evidence/projection.py) 增加行内 `reply_to` 摘要与自适应高分命中展开；[prompt.py](../src/trivae/query/runtime/prompt.py) 引导单轮并行批量精读。
- **Wave 4（独立证据包 + 静态风险预检 + Surgical JSON Patch 校准）**：
  - 首轮 12 题实测否决了「同会话热前缀续写」假设（DeepSeek 思考模式切新 user turn 后仅 `12.9%` 缓存命中、输入 `284K` 反超独立校准 `136K`，且自证偏置导致 `EG 2.92 / EC 2.42` 明显回退）。按根因收敛为 [calibration_patch.py](../src/trivae/query/calibration_patch.py) + [calibration.py](../src/trivae/query/calibration.py) + [calibration_evidence.py](../src/trivae/query/calibration_evidence.py) + [prompt.py](../src/trivae/query/runtime/prompt.py)：保留独立上下文 `build_calibration_evidence_pack`（零自证偏置、无损保留 `relation`/`sufficiency`），叠加零成本静态风险预检与最小 Surgical JSON Patch 输出（兼容 `{"ok": true}` 与全量 `claims`）。
- **实测数据（864,615 条消息隔离微基准 + 12 题实模评测）**：
  - **隔离 DB 微基准**（`frozen-20261028-validated` APFS 副本，2.89 GB / 864,615 消息 / 1,977 会话）：`count_messages` `1,350ms → 0.16ms`（缓存 `0.017ms`），`MAX(timestamp)` `1,873ms → 0.45ms`，`_read_forward_inventory` `7,146ms → 302ms`，`list_summaries(50)` `14.21ms`，二次冷启动 `2.9ms`。
  - **12 题实模对照**（`data/evaluation/ux-100x-12case-20261209/candidate-v2-12` vs `step2-perf-12-cal-on`，同 12 题、`deepseek-flash`、`eval-rubric-v3` 单臂 `gpt-6.2-sol`，跳过换位盲测）：**12/12 `completed/valid` + 12/12 `calibrated_patch`**；12 题总耗时 `780.26s → 690.01s (-11.6%)`，11 题配对耗时 `730.49s → 635.26s (-13.0%)`，工具耗时 `66.93s → 45.59s (-31.9%)`，主循环轮次均值 `4.83 → 3.58 (-25.9%)`，校准均耗时 `34.02s → 28.04s (-17.6%)`、单题估算成本 `$0.0158 → $0.0149`；三轴质量 12 题均值 `TS=2.75 / EG=3.42 / EC=2.92`（12/12 `EG ≥ 3`，11 题配对 `TS=2.82 vs 2.64 (+0.18)`、`EG=3.45 vs 3.55`、`EC=2.91 vs 3.18`）。
- **离线验证与 Codex `--deep` 3 轮审查状态**：
  - `uv run ruff check src tests`、`uv run mypy src`（143 源文件）、`uv run pytest -q`（**879 passed, 1 skipped**，含 [test_ux_overhaul_guardrails.py](../tests/test_ux_overhaul_guardrails.py)）、`pnpm -C web test`（**72 passed**）、`pnpm -C web build`（CSS `30.24 kB`）、`uv run trivae eval cases validate evaluation/cases`、`uv run trivae eval regression` 与 `.agents/skills/verify-trivae/verify-web.sh`（`BROWSER_E2E_PASS`）均退出 `0`。
  - High 风险 Codex `--deep` 审查完成 3 轮：前 2 轮共 8 项 `[Important]` + 1 项 `[Nit]`（连接回收、回滚与群名触发器计数自愈、Patch 反证保留、停流后 Trace 封口、搜索态侧栏并发、NDJSON 队列化、有序列表分块）已全部修复并加回归测试；第 3 轮剩余 2 项极端并发 `[Important]`（删除与 offset 分页并发漏行、Runtime 与 Trace 跨线程分配序号与入队间乱序），依规则在第 3 轮停止自动修复、暂停提交与推送，交由用户复核确认。

## 2026-12-09 · SQLite 检索耗时治理（`hybrid_search` 降耗 40×）与 Step 2 Calibration ON vs OFF 12 题消融

- **根因定位与最小修复**：
  - **索引区间下推缺失**：[sqlite_read.py](../src/trivae/data/storage/sqlite_read.py) `_order_boundary()` 的 4 分支顶层 `OR` 阻止 SQLite 使用 `idx_messages_session_time(session_id, timestamp, seq, internal_message_id)`，导致每次 `hybrid_search`/`semantic_search` 在 80 候选 + 20 展开区间的 `read_message_range` 中触发约 100 次整群全表扫描、每次 `get_message_context` 触发 2 次整群全扫。在 `_order_boundary()` 头部附加数学等价闭区间条件 `timestamp >= ?` / `timestamp <= ?` 后，SQLite 稳定下推至 `idx_messages_session_time`，80 候选 range 恢复从 `29.95s → 0.031s`（`966×`）。
  - **同库无关表写入引发缓存抖动与单快照隔离**：`traces`/`trace_events`/`conversations` 与 `messages` 共处 `trivae.sqlite3`，每轮工具调用前后写入 trace 均使只读连接 `PRAGMA data_version` 递增，导致 [sqlite_lexical_read.py](../src/trivae/data/storage/sqlite_lexical_read.py) `ensure_lexical_ready()` 与 [sqlite_read.py](../src/trivae/data/storage/sqlite_read.py) `count_messages()` 每次工具调用都回退执行全表 `COUNT(*)`（单次 `~7–9s`）。改为以 `PRAGMA schema_version` + `canonical_revision` + `trivae_derived_meta` 指纹做 O(1) 校验，并在 `count_lexical_hits`、`read_lexical_hits` 与 `count_messages` 外层通过 `_read_snapshot()` 开启 WAL 单快照只读事务，保证就绪校验、计数与 `MATCH` 读到同一已提交快照；无关表写入保持 `~0.15ms` 命中，canonical 变更、索引删除或原子 `rebuild_lexical_index()` 仍即时失效。在 [test_context_progressive_step2.py](../tests/test_context_progressive_step2.py) 新增索引下推计划、无关写入保缓存、原子重建失效与并发提交回归测试。
  - **`>20 claims` 编译合同对齐**：实测中 `cap1-15-open-source` 在长开源清单题输出 >20 条 claims 触发未捕获 `AnswerContractError: evidence_items exceeds 20 items`（`MAX_CONTENT_BLOCKS=40` 与 `MAX_EVIDENCE_ITEMS=20` 失配）。在 [types.py](../src/trivae/query/evidence/types.py) 将 `MAX_EVIDENCE_ITEMS` 与 `MAX_CONTENT_BLOCKS` 对齐为 `40`，并在 [finalization.py](../src/trivae/query/evidence/finalization.py) `compile_model_answer_candidate()` 将其余编译期 `AnswerContractError` 统一转为 `AnswerFinalizationError("INVALID_ANSWER_ARTIFACT")`，在 [test_evidence.py](../tests/test_evidence.py) 补齐回归测试。
- **12-case 隔离实测与 Calibration ON vs OFF 消融**（`frozen-20261028-validated` APFS 隔离工作库、同 12 题、`deepseek-flash`、`eval-rubric-v3` 单臂 `gpt-6.2-sol` 裁判、跳过换位盲测；产物存 ignored `data/evaluation/context-step2-perf-ablation-20261209/`，全部 Judge 结论为 provisional）：
  - **检索与端到端耗时（优化前 `step2-12-cal-on` → 优化后 `step2-perf-12-cal-on` / `step2-perf-12-cal-off`）**：本地工具总耗时 **`1,551.09s → 66.93s / 65.09s`（`23.2×–23.8×`，含首轮约 20–28s 一次性冷加载）**；其中 `hybrid_search` 均耗时 **`75.23s → 1.89s`**（最大 `158.66s → 5.82s`，`cal-off` 首调含冷加载 `28.45s`，热调均 `1.75s`）、`lexical_search` **`9.77s → 0.88s / 0.22s`**、`semantic_search` 热调 **`53.64s → 0.25s`**、`get_message_context` **`1.06s → 0.01s`**（`106×`）；12 题总墙钟从 **`2,426.45s (40.4 min) → 780.26s (13.0 min, 3.11×)`**（Cal-ON）与 **`341.81s (5.7 min, 7.10×)`**（Cal-OFF）。
  - **Calibration ON vs OFF 成本与质量权衡**（`step2-perf-12-cal-on` 交付 `11/12`、`cap1-15-open-source` 命中存量 `AnswerContractError: evidence_items exceeds 20 items` 异常；`step2-perf-12-cal-off` 交付 `12/12`）：
    - **成本**：按官方价目估算，关闭 Calibration 使 12 题总成本从 `USD 0.1997`（优化前 Cal-ON，其中 Calibration 占 `USD 0.0876 / 43.9%`）降至 **`USD 0.0977`（`-51.1%` / `2.04×`）**，总输出 `173,077 → 45,295 (-73.8%)`，未缓存输入 `382,624 → 205,745 (-46.2%)`，总缓存命中率 `65.0% → 78.6%`。
    - **质量（11 题严格配对 `perf-ON → perf-OFF`）**：`TS` `2.64 → 2.64 (0.00)`，但 **`EG` `3.55 → 3.00 (-0.55，0/5/6)`**、**`EC` `3.18 → 2.73 (-0.45，1/6/4)`**，全部 4 分项清零，总缺陷 `30 → 52 (+73.3%)`，中重度缺陷 `14 → 20 (+42.9%)`；对照优化前 12 题 Cal-ON 同样呈 `TS 2.75 → 2.58`、`EG 3.17 → 2.92 (-0.25)`、`EC 3.00 → 2.75 (-0.25)`，其中 `unsupported_assertion`（`2–6 → 17`）与 `factual_error`（`0–1 → 10`，含 1 例 `severe`）显著回升。**结论**：即便在 Step 2 更干净的紧凑聊天记录上，也不建议全局关闭 Calibration；后续降本应转向复用已缓存会话前缀（解决 Calibration 仅 `7.2%` 缓存命中）或按需触发/收紧证据包体积，而非直接关闭或设 `none`。
- **离线验证、审查与回滚**：`uv run ruff check src tests`、`uv run mypy src`（140 源文件）、`uv run pytest -q`（**873 passed, 1 skipped**）、`uv run trivae eval cases validate evaluation/cases` 与 `uv run trivae eval regression` 均退出 `0`；Codex `--deep` 3 轮审查意见（含第 3 轮 WAL 单快照隔离）与 `>20 claims` 编译合同对齐均已按根因收口并经用户确认跳过复审直接提交。回滚方式：提交后可用 `git revert <commit>` 一键回退。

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
  - **解锁清理零调用生产缝隙**（净 `-120` 行）：[review.py](../src/trivae/evaluation/review.py)（`JudgeAdapter`/`run_judge`/`add_operational_diff`）、[quality.py](../src/trivae/evaluation/quality.py)（`FAILURE_LABELS`）、[search_messages.py](../src/trivae/capabilities/search_messages.py)（3 个死静态方法）、[application.py](../src/trivae/bootstrap/application.py)（`retrieve_messages`/`aggregate_messages`）、[settings.py](../src/trivae/config/settings.py)（`DeepSeekSettings` 别名）及 [openai_adapter.py](../src/trivae/query/runtime/openai_adapter.py) 3 个仅测试重导出；同步更新 `verify.sh`、`scripts/run_prompt_screening.py`（后于 Wave 6 移除）与相关文档节点引用。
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
