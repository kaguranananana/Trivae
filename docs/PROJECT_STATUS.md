# Trivae 当前状态

> 核验日期：2026-12-24。这里记录当前能力、验证范围与恢复入口；模型选择与群权限见[配置说明](guides/configuration.md)。

## 当前能力

- [首次使用](../README.md#用-docker-启动)支持 Docker Compose 本机启动、后台测试网页模型、导入 QCE 单文件与确认群聊来源。上传后自动建全文索引，向量索引独立更新。OneBot 未配置启动名单时只采集后台明确开启的群。

- **对话和管理后台**支持保留对话草稿进入模型配置或群聊管理。后台支持填完接口地址与 API Key 后一键拉取 `/models` 列表勾选（也可手动输入）、保存前草稿连通测试、留空配置名自动生成 ID、单模型连接测试、带引用保护删除模型，以及在保存模型或点击「同步思考强度」时自动从服务商 `/models` 拉取各模型的全部可用思考强度（如 `low`–`persistent`）与原生默认档位并持久化至 `capabilities`（未显式覆盖时不向服务商注入人为默认思考强度）；未显式设 `TRIVAE_MODELS_CONFIG` 时自动将用户模型目录与密钥解耦至数据库同级 `data/models.yaml` 与 `data/.trivae-keys/`（不修改 Git 跟踪的 `config/models.yaml`），并保存网页、QQ 与每日日报模型选择，同时在「模型配置」中直接查看、热切换、浏览器授权登录或退出 ChatGPT 订阅账号（本机直连与 Mac 反向桥接均支持免重启热切）。总览页集中展示运行状态、向量索引增量更新/断点续建/全量重建（与 CLI/定时任务共享跨进程写锁）、每日日报状态与应用层定时放行开关、掉线巡检及联网检索就绪状态；「开始与导入」支持查看历史导入批次诊断，「查询详情」支持一键导出可读/原始 Trace 文本日志。在线群名单通过 NapCat 反向 WebSocket 拉取，独立于本地消息统计，支持逐群设置采集、参与日报、@ 回复、模型和限额。接收端与网页需同步升级。

- **数据与查询**：支持 QQChatExporter JSON（V5 / 0.1.0），SQLite 保存规范化消息，FTS5 和 sqlite-vec 提供检索。Web、CLI 与评测共用查询链路，支持多轮会话、工具调用（默认检索面收口为 `lexical_search` + `hybrid_search`）、原生 Markdown + 行内 `[mN-K]`/`[sN-K]` 最终回答编译（[markdown_answer.py](../src/trivae/query/evidence/markdown_answer.py)）、来源回读、双向回复链上游原消息补全（[sqlite_reply_read.py](../src/trivae/data/storage/sqlite_reply_read.py)）、无损投影压缩（[projection.py](../src/trivae/query/evidence/projection.py)）、面向模型的北京时间（UTC+8）统一呈现、可选独立证据核验校准（[calibration.py](../src/trivae/query/calibration.py)，`TRIVAE_ANSWER_CALIBRATION_ENABLED` 默认关闭，可在 `/admin` 热切换，根据引用的发言者、转发与回复关系提示核验，空操作或冲突修订保留初稿，含校准补丁 JSON 引号容错 [json_repair.py](../src/trivae/query/json_repair.py)）、Prompt Cache 前缀稳定性优化与 Trace。网页及 QQ 初始模型为 `deepseek-flash`，独立配置的 `defaults.query` 及 Evaluation Agent profile 均为 `gpt-6.2-sol`（见 [models.yaml](../config/models.yaml)）。调用链见[系统架构](architecture/overview.md)，模型与预算见[配置指南](guides/configuration.md)。
- **群聊讨论**支持按北京时间直接检索今天、昨天、本周和上周。讨论模式补读同群、同一时间范围内的前后文和双向回复，支持跨人问答。提问里名称与版本号相邻时，讨论检索可在原范围内补搜。默认索引收起部分较远的插话，优先读完命中长文、明确回复和附网址的消息。正文会在长度允许时补上已引用讨论消息中的原网址。详见[检索边界](architecture/overview.md#让检索方式服从问题)。
- **联网检索与双源引用**：配置 `TINYFISH_API_KEY` 后，Web 对话（`联网` 开关）与 QQ 机器人可在群聊检索之外调用 `web_search`（TinyFish Search）与 `web_fetch`（TinyFish Fetch + X/Twitter `fxtwitter` 免费快通道 + 惰性本地 `trivae.web_cache.sqlite3` 缓存），正文支持 `[wN-K]` 网页引用、严格 URL 防幻觉校验与自然综合建议段，未配置或未开启时不影响纯群聊强引用契约与评测隔离。
- **前台日报与云端晚报**：复用 `src/trivae/digest/` 引擎，前台 `/digests` 支持只读浏览往期日报（按日期/分类筛选、置顶链接、折叠原话、一键追问），并在管理员鉴权态下提供完整的日报任务中心（一键生成预览、正式生成并发送邮件、应用层定时放行开关、Web 可编辑阅读偏好、实时轮询、正式与预览断点续跑/批次进度提示/补发邮件/忽略失败任务）；后台「群聊与权限」支持两档日报优先级（重点关注群置顶精读、普通群严审），引擎支持通用同类简讯跨群合卡（`merged=true`）。云端通过 [trivae-daily-digest.timer](../deploy/systemd/trivae-daily-digest.timer) 每日 22:00（北京时间）执行增量晚报并发送邮件（`--scheduled-hour 22` 防止跨日补跑占用当晚名额，受应用层 `digest.schedule_paused` 控制）。云端后台记忆蒸馏定时任务已按用户确认暂停并保留备份。
- **云端向量索引**：[systemd 定时器](../deploy/systemd/trivae-semantic-update.timer) 每小时第 00、15、30、45 分钟调度增量更新，保留停机补跑。日常[按变更检查向量](architecture/semantic-incremental-index.md#自动导入与运维)，北京时间 03:00 后首轮、首次启用、异常恢复或重建时全检。新消息要等包含它的那轮更新完成后才能被向量检索命中。
- **本机自动化**：支持[定时导入](guides/qce-auto-import.md)与[邮件晚报](guides/daily-digest.md)。最近有记录的恢复验证为 [2026-11-05 补采与重发](DEVLOG.md#2026-11-05--补全-11-04-群聊数据与晚报)：核对了 QCE 可查消息的入库覆盖，两个索引更新完成，SMTP 接受重发。该记录不代表当前调度在线或收件箱已收到。
- **正式评测**：Runner 复用应用查询；Suite 在独立 APFS 工作库中运行，结果与 Trace 持久化后自动清理工作库。当前 864k 冻结快照上保留现行 `eval@v2`（24 题）正式题集，配套离线三正交维度 Judge [`eval-rubric-v3`](evaluation/rubric-v3.md)、换位盲比 `eval-pairwise-v1` 及离线 HTML 审阅视图生成器。新增 [真实提问诊断](evaluation/overview.md#用真实提问定位遗漏)，可用 `eval diagnose` 复查消息投影、引用与答案覆盖。命令与生命周期见[评测指南](evaluation/overview.md#本地验证入口)。

## 最近验证与限制

- **2026-12-13 上下文与缓存**。云端历史主循环 113 次用量的加权命中率为 62.67%，同一口径的理论上限为 1.60 倍。固定两次重叠检索的合成对照中，DeepSeek 收尾输入由 8,618 降至 7,397 Token，缓存读取同为 3,584。5,000 条合成消息在 128k 估算预算下的单次投影中位耗时从 591 降至 56 毫秒。以上结果不能外推到生产整体。两种协议的请求结构回归通过，GPT 真实冒烟受订阅额度限制。详见[开发日志](DEVLOG.md)。

- **2026-12-12 讨论检索对照**。同一份合成群聊、同一条名称搜索下，找回只写版本号的作品和长文末尾的限制，展示的指定闲聊从 519 条降至 135 条。另一组模拟原题三次调用的对照中，可见作品网址从 1 条增至 2 条。真实模型在隔离样例中写出了两条作品网址。测试只覆盖指定情形，尚未用新版重跑真实群聊原题。详见[开发日志](DEVLOG.md)。

- **2026-12-08 Prompt Cache 前缀稳定性优化**：冻结主 Agent 静态 `SYSTEM_PROMPT`、`plan_guidance` 后置、每轮动态预算/终态提示通过 `call_model_input_filter` 尾部临时注入、收尾轮保留 `tools`/`tool_choice` 前缀并由运行时硬拦截，同时重排 Calibration 与 Planner 静态前缀。离线验证 `ruff`、`mypy`（139 文件）与 `pytest`（**881 passed, 1 skipped**）通过；6 题 `deepseek-flash` 隔离 APFS 工作库实测 Runtime 主循环缓存命中率由 `14.6% → 47.8%`（全链路 `13.1% → 40.6%`），未命中全价输入 Token `-55.9%`。
- **2026-12-07 答案质量联动升级**：落地提前预算收尾与无损投影压缩、双向回复链上游原消息自动补全、高信噪比 Prompt 重构及独立证据核验校准阶段（含 DeepSeek `json_object` 偶发纯空白终态确定性恢复），并登记 `gpt-6.2-sol` 裁判 profile。6 道高缺陷代表题实测（`gpt-6.2-sol` 离线裁判，provisional）交付率 `5/6 → 6/6`，配对 5 题 `evidence_grounding` `2.20 → 3.20`、`epistemic_calibration` `2.20 → 3.00`，中等缺陷 `23 → 7`（-69.6%），换位盲比一致胜负 `3:0`（2 组位置不一致）。
- **2026-12-06 代码库瘦身（Wave 1–9）**：移除已退役的 TUI、CLI 交互聊天（`trivae chat`）、`research/`、`opencode-go`、`feedback`、`prompt_screening`、`langsmith_sync`、`suite_maintenance`、旧评测子系统及 53 个历史实验脚本，并等价压缩 `evaluation/`、`query/evidence/`、`observability/` 主干；Web UI、导入检索、邮件晚报、`RuleRouter` + `SoftPlanner`、`gpt-plus` OAuth 及 `eval@v2` + `eval-rubric-v3` 体系完整保留。前端验证 **67 passed** + 构建通过。
- **2026-12-11 浏览器 E2E 与真实模型冒烟**：精简后的 [verify-trivae](../.agents/skills/verify-trivae/SKILL.md) 仅保留两类不可替代的隔离端到端闭环——`verify-web.sh`（Chrome 桌面 + 移动端 5 态截图、无横向溢出与分栏防遮挡断言，正向通过、伪造引用负例按预期失败，配合读图视觉自审）与 `verify-agent.sh`（默认复用本机配置模型、无需额外授权确认，`gpt-6.2-sol` 与 `deepseek-flash` 在合成语料上均自主检索+补读回复并绑定 `qq:100:reply` 通过）。
- **答案质量边界**：检索受查询范围、分页与预算限制；引用校验与独立校准可收紧证据归属与边界表达，但语义支持度仍需评审。缺少广泛人工裁决的代表性 Benchmark，已有实验仅支持各自实验条件下的结论。
- **部署与输入边界**：Web 面向本机使用，无公网多用户认证或租户隔离；模型调用会把相关输入发给配置的 Provider；媒体保留结构与来源，当前未做 OCR 或语音转写。

恢复上下文时，从[文档索引](README.md)找现行入口，按需查看 [DEVLOG](DEVLOG.md) 顶部近期记录。
