# 配置、索引与故障定位

基础安装、导入和 Web 启动见[本地上手](getting-started.md)。本文保留模型 profile、环境变量覆盖、OAuth、索引升级和真实链路验证的操作细节。命令中的 `<…>` 均为待替换占位，不包含真实账号或群聊标识。

## 配置加载与模型profile

CLI 的 `web` 和 `eval` 入口默认读取当前工作目录的 `.env`；已经存在于进程环境的同名变量优先，包括空字符串。修改 `.env` 后重启进程。`eval` 可指定 `--env-file`，`web` 当前没有这个参数；直接从 Python 调用 Application 时，由调用者负责加载环境。

受跟踪的 [`config/models.yaml`](../../config/models.yaml) 是 profile 注册表：

| 用途 | 仓库默认 profile | 当前登记身份 |
| --- | --- | --- |
| Web 和 QQ 初始值 | `defaults.web` → `deepseek-flash` | DeepSeek API Key |
| 独立调用 `load_settings()` | `defaults.query` → `gpt-6.2-sol` | ChatGPT OAuth，`gpt-6.2-sol`，medium |
| Evaluation Agent | `evaluation.agent` → `gpt-6.2-sol` | ChatGPT OAuth，`gpt-6.2-sol`，medium |
| 离线 Judge | `evaluation.judge` → `gpt-plus` | ChatGPT OAuth，`gpt-6.1-sol`，medium |

### 网页和 QQ 模型

- 在 `/admin?tab=models` 编辑或添加模型。表单支持填完接口地址与 API Key 后点击「获取模型」拉取 `/models` 列表勾选（也可手动输入）、保存前「测试连接」，留空「配置名称」时自动按模型名生成唯一标识。保存模型或点击「同步思考强度」时，系统自动从服务商 `/models` 拉取各模型支持的思考强度列表（如 `low` / `medium` / `high` / `xhigh` / `max` / `ultra` / `persistent` 等）与服务商原生默认档位并持久化到对应 profile 的 `capabilities` 字段；未显式覆盖时直接沿用模型原生默认，不注入人为默认值。「保存模型」写入 `models`，「保存模型设置」写入 `channels`（分别指定网页对话、QQ 机器人、每日日报的模型及可选的通道思考强度覆盖）。
- 未设置 `TRIVAE_MODELS_CONFIG` 时，首次在网页保存模型会自动把仓库只读模板 [`config/models.yaml`](../../config/models.yaml) 复制到数据库同级的 `data/models.yaml`（并迁移已引用的本机密钥），之后网页、OneBot、每日日报与记忆蒸馏统一读写该数据目录副本，不再修改 Git 跟踪的 `config/models.yaml`。如需自定义共享路径，可通过 `TRIVAE_MODELS_CONFIG` 显式指定。保存使用版本检查和原子替换，文件冲突时刷新后重新编辑。YAML 会重新排版，不保留注释。
- 选择顺序：网页对话为 `channels.web_model_id` → `defaults.web`；QQ 机器人为单群指定模型 → `channels.onebot_model_id` → `channels.web_model_id` → `defaults.web`；每日日报为 CLI 显式 `--model` → `channels.digest_model_id` → `channels.web_model_id` → `defaults.web`。没有 `channels` 时沿用控制库中已明确保存的模型与预算。旧文件缺少 `defaults.web` 时使用 `defaults.query`。下次请求或下次日报运行读取新配置，无需重启。升级前若通过 `TRIVAE_MODEL_ID` 或 `TRIVAE_MODEL_PROVIDER` / `TRIVAE_MODEL_NAME` 明确指定模型，首次保存通道前仍沿用该选择。首次保存后，这些变量不再影响 Web、QQ 或未传 `--model` 的日报模型选择。
- DeepSeek 和 OpenAI 兼容服务使用 API Key。内置 DeepSeek 可读 `DEEPSEEK_API_KEY`。后台录入的密钥存放在模型文件同级的 `.trivae-keys/`，新文件权限为 `0600`，YAML 只存 `auth.key_id`。修改端点必须重新输入密钥，远程地址要求 HTTPS，本机回环可用 HTTP。密钥轮换会保留旧文件供回滚，确认不再使用后可自行清理。不要提交或分享密钥目录。
- 「凭据已配置」只说明本机可读取凭据。ChatGPT 订阅新增或换型号时还会检查当前账号模型目录。预置 `gpt-plus`、`gpt-6.2-sol` 和 `gpt-6.3-astra` 标为 `selectable: false`，保留供独立配置与评测使用。后台选择不改变 `evaluation.agent`、`evaluation.judge` 或 `defaults.query`。评测可指定 `--models-config`、`--agent-model` 和 `--judge-model`。

### QQ 群和权限

Web 与 OneBot 共用数据库和 `TRIVAE_ONEBOT_TOKEN`。升级后需重启两端，NapCat 通过反向 WebSocket 接入。群目录默认探测本机 8711 端口，也可显式设置 `TRIVAE_ONEBOT_HEALTH_URL=http://127.0.0.1:8711/healthz` 启用状态监测及手动补采。目录读取使用短时签名，只访问本机 HTTP 回环地址。

打开 `/admin?tab=groups` 先获取本地群与已有规则，同时请求 NapCat 的 `get_group_list`。选择「QQ 已加入」查看包括未入库群在内的当前名单。消息统计独立加载。未连接时保留本地项目，可用完整群号手动配置。在线时使用接收端启动参数，离线时展示按 Web 环境推算的默认权限，若两端启动参数不同请在连接后复核。

- `TRIVAE_ONEBOT_GROUP_IDS` 限制初始采集范围，未设置时只采集后台明确开启的群，空字符串非法。已有的逐群开关优先于启动名单，实时写入与重连补采遵循相同规则。旧版本若依赖隐式全群采集，升级前请明确指定要保留的群。切换「实时采集」控制新消息入库，不删除旧消息。
- `TRIVAE_ONEBOT_REPLY_GROUP_IDS` 设置默认允许全员 @ 提问的群，其他群默认不回复。可逐群选择关闭、仅管理员、指定成员或全体成员。管理员由后台的 QQ 号名单指定。允许回复但关闭采集时只能查已有记录。全局暂停同时影响群聊与私聊。
- 同步群目录不改权限。逐群修改只保存本次所改字段。单群模型选项位于「更多」。聊天页的范围选择器用于查询已有会话。

### 独立加载与预算

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `TRIVAE_MODEL_ID` | `config/models.yaml` 的 `defaults.query`（`gpt-6.2-sol`） | 独立加载时选择已登记的 profile |
| `TRIVAE_MODELS_CONFIG` | 数据库同级 `data/models.yaml`（未初始化或独立加载时读 `config/models.yaml`） | 显式替换模型 profile 注册表路径；其同级 `.trivae-keys/` 保存后台录入密钥 |
| `TRIVAE_MAX_TURNS` | `8` | SDK 执行轮数上限 |
| `TRIVAE_MAX_TOOL_ROUNDS` | `6` | 工具轮数上限，材料足够时可提前完成 |
| `TRIVAE_MAX_OUTPUT_TOKENS` | `16384` | API key Provider 的 Runtime 输出预算 |
| `TRIVAE_COMPLETION_MAX_TOKENS` | `2048` | 辅助无工具 JSON completion 默认输出预算 |
| `TRIVAE_TOOL_RESULT_BUDGET_MODE` | `dynamic` | 工具结果预算模式，另可显式设 `fixed` |
| `TRIVAE_MODEL_CONTEXT_WINDOW_TOKENS` | 未配置 | 显式提供模型 context 元数据 |
| `TRIVAE_PER_CALL_TOOL_RESULT_PERCENT` | `50` | 单次工具结果占 context 的百分比 |
| `TRIVAE_PER_CALL_TOOL_RESULT_CAP` | `128000` | 单次工具结果预算上限 |
| `TRIVAE_RUN_TOOL_EVIDENCE_PERCENT` | `25` | 单次 Run 证据池占 context 的百分比 |
| `TRIVAE_RUN_TOOL_EVIDENCE_CAP` | `256000` | 单次 Run 证据池预算上限 |
| `TRIVAE_RUN_TOOL_EVIDENCE_BUDGET` | 未配置 | 显式覆盖单次 Run 的证据池预算 |
| `TRIVAE_REASONING_EFFORT` | 未配置（沿用模型原生默认） | 覆盖已具备思考强度能力的 API key 模型 `reasoning_effort`（按 `models.yaml` 中从 `/models` 拉取的 `capabilities.supported_reasoning_efforts` 校验；对不支持思考强度的模型或订阅模式自动忽略，对超出支持列表的值显式失败） |
| `TRIVAE_SANDBOX_ENABLED` | `false` | 显式启用 `run_python_analysis` 容器沙箱工具（仅对显式开启 `sandbox_enabled` 且具备 `execute_sql` 权限的 Web / QQ 私聊开放，不影响 `trivae eval run` 与 QQ 单群白名单） |
| `TRIVAE_SANDBOX_IMAGE` | `python:3.12-slim` | 沙箱执行的只读容器镜像 |
| `TRIVAE_SANDBOX_RUNTIME` | 未配置（Docker 默认） | 可选 OCI 运行时，Linux 云主机安装 gVisor 后可设为 `runsc` 启用用户态内核隔离 |
| `TRIVAE_SANDBOX_TIMEOUT_SECONDS` | `10` | 单次沙箱脚本硬超时（秒，超时强制 `docker rm -f` 回收） |
| `TRIVAE_SANDBOX_MEMORY_MB` / `TRIVAE_SANDBOX_CPUS` / `TRIVAE_SANDBOX_PIDS_LIMIT` | `256` / `0.5` / `32` | 容器内存（同步禁用 swap）、CPU 与进程数上限 |
| `TRIVAE_SANDBOX_MAX_SLICE_MESSAGES` | `50000` | 单次按 `ExecutionScope` 导出只读 SQLite 切片的消息上限（范围 `1–50000`，自动同步至工具 Schema；同次查询 Run 内按相同切片范围与上限复用只读切片） |
| `TRIVAE_SANDBOX_MAX_CONCURRENT` | `2` | 同一进程内并发执行沙箱容器的上限（范围 `1–16`，超出时排队保护宿主机内存与 Docker 守护进程） |
| `TRIVAE_SANDBOX_WARM_POOL_SIZE` | `0`（常驻服务可设 `1`） | 预热空白沙箱容器池大小（范围 `0–8`）；开启后提前引导 gVisor/Python 常驻进程消除首调冷启动，同次查询 Run 内多轮复用变量，Run 结束整容器销毁防跨请求污染 |
| `TRIVAE_SANDBOX_WARM_IDLE_SECONDS` | `600` | 预热空白容器最大空闲存活秒数（超时自动回收） |

未能从显式设置或已登记能力中确认模型 context 时，dynamic 预算使用未知上下文边界，不按相似模型名称推断窗口。这些是执行预算，不是答案正确性指标。

对于“全部范围”的建议、技巧、经验或观点综合，Runtime 默认要求先充分召回主题词命中，再按具体缺口补读长消息、回复或不同表达的证据；最终回答展开有来源支持的具体做法、示例、适用条件和注意事项。简短提问不等于要求简短回答，重复表述与证据元数据可以精简，独立有用的信息不应只压成几个标签。明确要求简答时仍遵从用户要求。

工具轮默认值见 [limits.py](../../src/trivae/config/limits.py)；[settings.py](../../src/trivae/config/settings.py) 解析环境覆盖。已有 Shell 或 `.env` 显式设置的轮数不会随仓库默认值变化。工具轮与 SDK 回合的区别见 [Runtime 架构](../architecture/overview.md#统一编排器与-agent-runtime)。

显式增加 `TRIVAE_RUN_TOOL_EVIDENCE_BUDGET` 前，应确认所选 Provider / 模型的 context 能力，并同时考虑单次结果上限和 Run 总上限。不要把历史本机环境的预算数值复制为仓库默认配置。ChatGPT 订阅模式不会发送服务端输出 Token 上限；回答细节仍取决于提示、实际召回证据和模型生成。

动态预算中，单次 ceiling 为 `min(context × 50%, 128000)`，整轮共享池为 `min(context × 25%, 256000)`；显式 `TRIVAE_RUN_TOOL_EVIDENCE_BUDGET` 优先于共享公式。当前能力注册表登记 GPT Plus 500000、官方 DeepSeek Flash 1000000，因此没有环境覆盖时共享池分别为125000、250000。历史研究的128000 context / 32000 shared 是显式实验条件，不是当前产品统一默认。显式共享值不会自动与上下文、历史消息和输出空间做总量校正，配置者仍需一起核对；单次上限与整轮共享池是两层约束。

Token 扩容也不会扩大检索数量：语义默认10、最多20个选中Chunk，ANN候选池最多1000，当前消息展开最多100且还受Top-K×32约束；普通消息模型摘录默认600字符，长消息需显式分页读取（每页最多8000字符）。显式上下文仍最多100条，其他工具各有独立数量限制。Host 的UTF8字节/3是估算，不等于Provider账单Usage。

2026-10-31 独立预算扩容实验未产生调整默认值的充分证据，沿用当前动态预算上限配置。

## Sign in with ChatGPT

```sh
uv run trivae auth login --provider chatgpt
uv run trivae auth status --provider chatgpt
uv run trivae auth models --provider chatgpt
```

登录命令打开系统浏览器，由本人完成 ChatGPT 登录与授权。实现采用动态客户端注册、PKCE 和 OIDC 验证；授权必须包含订阅调用所需 scopes。凭证只保存在本机受保护的 Auth Store，不写入 `.env`、Trace、Evaluation 或前端。access token 到期后在实际调用时刷新，失败时明确要求重新登录。

身份凭证的 `iat` / `nbf` / `exp` 校验固定允许 10 秒时钟偏差；这是针对已实测约 3.5 秒的服务端/本机时间差，签名、issuer、audience、nonce 和时间校验仍保留。若仍提示 `not yet valid (iat)`，应检查系统自动校时；超过容差的凭证仍会被拒绝。浏览器的 “Authorization received” 只表示收到授权回调，最终是否登录成功以终端结果为准。

仓库已登记的 ChatGPT OAuth profile 为 `gpt-plus`、`gpt-6.2-sol` 与 `gpt-6.3-astra`。登录后可用 `auth models` 查看该账号可用的服务端模型，在网页中用「添加模型」填写可用的型号。独立加载时可通过 `.env` 选择已登记的 profile：

```dotenv
# 选择已配置的 ChatGPT OAuth profile；OAuth token 保留在本机 Auth Store。
TRIVAE_MODEL_ID=gpt-plus
```

若要使用 `auth models` 返回的其他模型 slug，可在后台添加并保存该型号；`TRIVAE_MODEL_ID` 只能选择注册表中已定义的 profile ID，不能直接传服务端模型 slug。

订阅模式使用 OAuth Bearer 和官方 `https://api.openai.com/v1` Responses API。已有 `TRIVAE_MODEL_API_KEY`、`DEEPSEEK_API_KEY` 与传统 base URL 不参与此调用，不会自动换到 API key 计费。服务端请求固定 `store=false`、`stream=true`，不发送 `max_output_tokens`、`max_tokens` 或 `temperature`；本地 `MAX_TURNS`、`MAX_TOOL_ROUNDS` 与工具结果预算继续有效。

可选变量 `TRIVAE_CHATGPT_REASONING_EFFORT` 按模型从账号 `/models` 拉取的 `capabilities.supported_reasoning_efforts`（以及运行期实时账号目录）校验；不配置时省略 `reasoning.effort`，保留服务商原生默认思考强度。

### 多账号与 workspace

再次登录默认复用所选注册身份。添加另一个账号或 workspace：

```sh
uv run trivae auth login --provider chatgpt --new-account
uv run trivae auth status --provider chatgpt
```

按 `auth status` 返回的已签发 client ID 选择本机会话，再核对模型目录：

```sh
uv run trivae auth select --provider chatgpt --account '<已签发client_id>'
uv run trivae auth models --provider chatgpt
```

运行中的 Runtime 绑定首次选定的注册会话。也可直接在管理后台 `/admin?tab=models` 的「ChatGPT 订阅账号」卡片中查看已保存账号、点击「切换到此账号」或「＋ 登录新账号」（本机直连与 Mac 反向桥接均支持热切，会自动淘汰旧 ChatGPT Runtime 缓存，无需重启 Web 或桥接进程）。若改用终端 CLI 切换账号，仍需重新启动 Web / CLI（或云端桥接），并核对该账号的模型 slug，确保目录和 OAuth 会话一致。配置 readiness 只检查本地授权与 scope，不保证网络、额度或实际模型调用成功。

### 额度、退出与切回 API key

在 ChatGPT 的 **Settings → Usage** 查看订阅用量与应用管理。额度由账号和订阅条件决定；不要把单次错误解释为整个订阅耗尽，也不要据此推测重置时间。共享会话与额度规则以[官方说明](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)为准。

额度限制、授权撤销、scope 不足、流中断或协议错误会明确失败，不自动切换到收费 API key 或其他 Provider。使用 `auth status` 与该次 Query 的 Trace 检查原因；Trace 保存实际 provider/model、用量、配置和安全错误原因，不保存 OAuth token。

```sh
uv run trivae auth logout --provider chatgpt
# 如需退出其他本机注册会话，显式选择它。
uv run trivae auth logout --provider chatgpt --account '<已签发client_id>'
```

退出会撤销 renewable session 并清除所选会话的本地 token，保留注册身份和主机标识，方便再次登录。远端撤销失败会报告错误，本地 token 仍会清除；随后可在 ChatGPT Settings → Usage 管理对应应用。切回 DeepSeek 时在模型配置页补齐密钥，选择该模型并保存对话设置。

## 语义索引与升级

默认嵌入模型是本地 `sentence-transformers / Qwen/Qwen3-Embedding-0.6B`，1024 维、last-token pooling、normalized，并为 query 添加检索 instruction。模型惰性加载；查看身份或启动 Application 不会主动下载模型。默认 Runtime 仍暴露语义工具，不能把未安装 `semantic` extra 理解为关闭该工具。

```sh
uv sync --extra dev --extra semantic
uv run trivae semantic status --database data/trivae.sqlite3
uv run trivae semantic rebuild --database data/trivae.sqlite3
```

默认语义库位于 Canonical 旁边的 `data/trivae.semantic.sqlite3`，不可与 Canonical 数据库相同。需要独立路径时，对 status、rebuild、smoke 一致传入 `--semantic-index <索引文件路径>`；Web 默认使用 Canonical 旁的标准路径，没有独立索引路径参数。

新旧版本、正文 revision 或模型 / 分块身份不匹配会显式报告 stale，不自动绕过。升级后应重建全文和语义索引，全文重建的 Application 命令见[上手文档](getting-started.md#已通过普通-import-入库的数据库)，无需重新导出或导入源文件。

长构建中断且来源与索引身份均未变时，可显式续建已完整保存的块：

```sh
uv run trivae semantic rebuild --resume --database data/trivae.sqlite3
```

若原构建指定独立索引路径，续建也指定相同 `--semantic-index`。来源水位或版本变化会拒绝续建；已完成索引不重复续建。`rebuild` 默认是完整重建；自动导入的 updater 则会按当前状态选择首次构建、同快照续建或增量更新，详见[增量索引机制](../architecture/semantic-incremental-index.md)。首次格式迁移仍有一次全量成本。

合并转发的内部正文递归进入独立检索投影，引用保留子消息、外层父消息、嵌套路径、内部发送者与导出位置。群聊与时间范围按外层转发进入当前群的时间过滤，来源面板另显示内部原始时间。`messages=[]` 表示内部正文未展开，明确报告缺失，预览不替代原文；普通群消息数量和 SQL 统计口径不因内部投影而增加。

## 故障定位与真实链路验证

| 现象 | 检查与处理 |
| --- | --- |
| `trivae` 入口不可用 | 在根目录运行 `uv sync --extra dev --extra semantic`，再执行 `uv run trivae --help` |
| Web 首页缺失，API 仍可用 | 检查服务端 `WEB_DIST_MISSING`，运行 `pnpm -C web build` 生成 `web/dist` |
| 修改 `.env` 未生效 | 检查当前工作目录、Shell 中同名变量的存在性并重启，不输出密钥正文 |
| 主模型配置缺失或非法 | 检查「模型配置」中的凭据、通道选择、型号与端点 |
| FTS5 缺失 / stale | 使用上手文档中的 `rebuild_lexical_index()`，查看失败是否为 SQLite 无 FTS5 |
| 语义 missing / failed / stale | 查看 `semantic status` 的身份和操作建议，按条件完整 rebuild 或 resume |
| 模型加载失败 | 安装 `semantic` extra 并读取原始加载错误；仅在模型已缓存时使用 `HF_HUB_OFFLINE=1`，不换模型掩盖问题 |
| 自动导入 pending 或失败 | 用 `import-once --status` 查看文件、批次、索引错误，参考[调度日志与恢复说明](qce-auto-import.md) |
| OAuth 或 Query 失败 | 查看 `auth status`、Web 过程和该次 Trace，区分授权、Provider、检索、引用及持久化错误 |

读取 Trace，命令中的 ID 替换为当前 Query 返回的 trace ID：

```sh
uv run trivae trace show '<trace_id>' --database data/trivae.sqlite3
uv run trivae trace export '<trace_id>' --database data/trivae.sqlite3 \
  --output data/traces/query.txt
```

Trace / Evaluation 可能含问题、工具结果及聊天摘录，导出后仍属于本地数据，分享前先审查内容。

### 合并转发核验

离线契约与端到端回归通过以下命令核验（覆盖 FTS5、语义检索投影、子消息引用与 Canonical 来源回读）：

```sh
uv run pytest tests/test_forward_evidence.py tests/test_import_index_updates.py
```

如需在真实私有库上核验，请在 Web UI（`uv run trivae web --database data/trivae.sqlite3`）发起提问并检查来源面板与 `trivae trace show <trace_id>`。历史上的一次性核验脚本 `scripts/verify_forward_retrieval.py` 已归档于 Git 历史（`cc874473` 及更早提交）。

### ChatGPT 真实生产 Query 核验

本人完成授权（`uv run trivae auth login --provider chatgpt`）、确认模型目录（`uv run trivae auth models --provider chatgpt`）并在后台添加、选择该模型后，可在 Web UI 发起事实检索、复杂工具分析、多轮追问与结构化引用查询，并用 `trivae trace show <trace_id>` 核对实际传输与引用；离线回归见 `uv run pytest tests/test_chatgpt_settings.py tests/test_chatgpt_query.py`。历史上的一次性核验脚本 `scripts/verify_chatgpt_plan.py` 已归档于 Git 历史（`cc874473` 及更早提交）。

Mock 测试通过不等于真实授权、token 自然过期刷新、模型调用均已验证。历史本机曾完成 OAuth、模型目录与四类有效 Query 验证；自然过期后的真实刷新当时未执行，刷新和轮换由 Mock 覆盖。该记录证明接入链路，不构成模型质量 Benchmark 或检索提升结论。

生产 Evaluation 使用相同 Runtime，实际配置从 `runtime.configuration` Trace 派生。切换 Provider 必须建立新 Variant 和结果目录，不改写历史 frozen Variant / Baseline，也不能把模型变化归因于检索改善。完整实验方法见[Evaluation 文档](../evaluation/overview.md)。
