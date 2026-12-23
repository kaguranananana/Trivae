<div align="center">
  <img src="docs/assets/trivae-icon.svg" alt="Trivae" width="68" height="68" />
  <h1>Trivae</h1>
  <p><strong>让高噪音 QQ 群聊历史变得可搜索、可追溯、可随时复核。</strong></p>
</div>

用自然语言搜索自己的 QQ 群聊，在回答里点开引用，核对原话和上下文。

[快速开始](#快速开始) · [增量导入](#增量导入) · [实时接收](#实时接收) · [产品预览](#产品预览) · [核心特性](#核心特性) · [文档导航](#文档导航)

## 快速开始

**第一次建议只用一个群、一天的记录。** 先找到一条你记得的消息，确认引用正确，再扩大时间范围。

| 你想做什么 | 需要什么 | 从哪里开始 |
| --- | --- | --- |
| 在网页里查历史 | [QQ Chat Exporter（QCE）](https://github.com/shuakami/qq-chat-exporter) 导出的 JSON 和一个对话模型 | 推荐 [Docker 启动](#用-docker-启动)，没有文件也可先试示例 |
| 偶尔补几天或每天自动更新 | 手动再导出一次，或让脚本调用本机 QCE | [增量导入](#增量导入) |
| 在线接收新消息，可选群内 @ 问答 | [NapCat](https://github.com/NapNeko/NapCatQQ) 登录 QQ，通过 [OneBot 11](https://11.onebot.dev/) 协议连接 Trivae | [实时接收](#实时接收)，可以跳过历史导入 |

QCE 负责导出历史，NapCat 负责连接 QQ，OneBot 11 规定消息和指令的格式，无需单独安装。导入已有文件时不用让 QQ 保持在线。

> **先确认数据范围。** 只处理获授权的群聊。默认数据库和索引在本机，提问时会把问题、会话上下文和检索片段发给你选择的模型服务。使用第三方服务前请确认数据去向和费用。不要把聊天文件、密钥、后台截图或完整日志贴进 Issue。

### 用 Docker 启动

电脑上已有 Docker 和 Compose 时，执行以下命令就能打开网页。无需单独安装 Python、Node.js 或配置 QQ 机器人。

```sh
git clone https://github.com/kaguranananana/Trivae.git
cd Trivae
docker compose up -d --build
docker compose exec web cat data/admin-password
```

最后一条命令显示首次启动生成的**后台口令**，请勿分享。如果已在项目 `.env` 中指定 `TRIVAE_ADMIN_PASSWORD`，请直接使用自己设置的口令，跳过最后一行。

打开 [Trivae](http://127.0.0.1:8710/)，点击 **开始设置与导入**。已有群聊时从 [后台 → 开始与导入](http://127.0.0.1:8710/admin?tab=setup) 进入。

1. **配置模型**。按[模型填写说明](#3-启动网页并配置模型)编辑并保存模型，选择网页对话使用的模型，保存对话设置。可选「测试模型连接」只发送固定短句，可能产生费用。也可跳过配置先导入。
2. **添加群聊**。选用示例消息，或按[导出说明](#2-导入自己的群聊)取得 QCE JSON，保留文件名并拖入页面。确认后点「导入并建立全文索引」。每次一个文件，最大 32 MiB。较大的群可按日期分段导出。导入示例也会在当前数据库保存一个示例群。
3. **核对原话**。检查新增、重复和失败条数，点「在这个群里提问」。例如用示例群问「周五的读书会几点在哪里集合？」。点开引用，应该看到下午三点、北门的山楂树。连接测试只能确认服务能返回文本。

**以后更新**时，在同一页面继续导入新文件即可。原文件请自己保管，网页上传的临时副本会删除。上传不会自动扫描其他目录、拉取 QQ 数据或调用对话模型。全文索引重建期间可能占用数据库写锁，建议大批量导入避开其他写入任务。若提示已入库但索引失败，点「重试建索引」。

- Compose 默认只在本机 8710 端口提供 Web，数据库、后台口令、模型配置和密钥保存在 `trivae-data` 命名卷。用 `docker compose down` 停止，保留原卷和项目名后重启即可继续。**不要加 `-v`**，它会删除卷。升级镜像前备份卷。宿主机源码版使用另一份数据。
- 默认镜像启用全文检索，混合检索在没有向量索引时使用词法结果。需要本地语义模型时，在项目 `.env` 设置 `TRIVAE_DOCKER_SEMANTIC=true`，重新执行 `docker compose up -d --build`，再到后台总览更新向量索引。该选项会安装大型依赖，首次构建索引还需下载模型。新消息导入后可再次增量更新。
- 容器内的 `127.0.0.1` 指容器自身。此 Compose 只启动 Web。需要常驻 OneBot、QCE 定时导出或本机 ChatGPT 登录时，建议使用下方源码方式。两种方式任选其一。

### 1. 安装 Trivae

以下为源码方式。准备 Git、[uv](https://docs.astral.sh/uv/)、Python 3.12+（SQLite 支持 FTS5 和扩展加载）、Node.js 22.12+（22 系列）或 24+、[pnpm](https://pnpm.io/)。以下命令使用 macOS / Linux 终端。

```bash
git clone https://github.com/kaguranananana/Trivae.git
cd Trivae
uv sync --extra dev --extra semantic
pnpm -C web install --frozen-lockfile
pnpm -C web build
cp -n .env.example .env
mkdir -p data/raw
```

后续命令都在项目根目录执行。已有 `.env` 时保留原文件。

### 2. 导入自己的群聊

1. 按 [QCE 使用说明](https://github.com/shuakami/qq-chat-exporter) 安装并登录能看到目标群的 QQ。确认那段历史已经同步到该设备，选择群聊和时间范围，导出 **JSON**。Trivae 支持 QCE V5 / 0.1.0 格式，不能直接读取 HTML、TXT 或 QQ 数据库。
2. 等导出结束，把 `.json` 文件直接放在 `data/raw/` 下。保留原始文件名，部分版本需要从文件名读取群号。记下一句有辨识度的原话，稍后用来验证。
3. 文件写完并静置至少 60 秒后，执行下面的命令。默认首次构建向量索引会下载本地模型 `Qwen/Qwen3-Embedding-0.6B`，这一步不需要对话 API Key。

```bash
uv run trivae import-once --raw-dir data/raw --database data/trivae.sqlite3 --update-indexes
uv run trivae import-once --database data/trivae.sqlite3 --status
uv run trivae semantic status --database data/trivae.sqlite3
```

首次导入非空记录应看到 `inserted_count` 大于 0。检查 `unfinished_files` 和 `pending_indexes` 都为空，语义索引状态为 `completed`。看到 `deferred` 时，等文件稳定后重跑第一条命令。若索引失败，先按[排障指南](docs/guides/configuration.md)处理，再重跑，无需删除数据库。

### 3. 启动网页并配置模型

```bash
uv run trivae web --database data/trivae.sqlite3 --host 127.0.0.1 --port 8710
```

保持终端运行。打开[后台 → 模型配置](http://127.0.0.1:8710/admin?tab=models)，先在「我的模型」里选一种方式。

| 你现有的凭据 | 怎么填 |
| --- | --- |
| DeepSeek API Key | 编辑预置的 `deepseek-flash`，核对账号可用的模型 ID，填入 API Key。也可以在启动前将密钥填进 `.env` 的 `DEEPSEEK_API_KEY` |
| OpenAI 兼容服务 | 点「添加模型」，选「OpenAI 兼容接口」，填写接口根地址（如 `https://api.example.com/v1`）和 API Key，点「获取模型」拉取可用型号勾选（也可手动填写模型 ID），支持保存前「测试连接」，配置名称留空会自动按模型名生成。服务需支持 Chat Completions 和工具调用 |
| ChatGPT 订阅 | 另开终端执行 `uv run trivae auth login --provider chatgpt`，按[订阅配置说明](docs/guides/configuration.md)登录。添加模型时选「ChatGPT 订阅」，可点「获取模型」选择当前账号可用型号 |

**编辑或添加后点「保存模型」**，再到「模型分配与参数」选定「网页对话」，「QQ 机器人」与「每日日报」可选「跟随网页」，点 **「保存模型设置」**。未显式设置 `TRIVAE_MODELS_CONFIG` 时，首次保存会把只读模板 [config/models.yaml](config/models.yaml) 复制到数据库同级的 `data/models.yaml`（密钥另存于同级 `.trivae-keys/`），不修改受 Git 跟踪的模板文件。

### 4. 核对第一条回答

回到[对话页](http://127.0.0.1:8710/)，只选刚导入的群。替换引号里的短语再问。

> 群里谁提过“周五去北门集合”？当时怎么说的？请附上原消息。

点开引用，核对群、时间、发言者和原文。找不到时先检查导出的 JSON 里有没有这句话，再看群范围和索引状态。能保存密钥只说明凭据已存好，成功提问并读到原文才能确认整条路径可用。

## 增量导入

**网页导入**可在「后台 → 开始与导入」追加一个文件，直接刷新全文索引。需要语义检索时再到总览增量更新向量索引。

**命令行偶尔更新**时，用 QCE 导出上次截止时间到现在的消息。可以向前多选半小时，另存为新文件放到同一个 `data/raw/`，重跑[第 2 步](#2-导入自己的群聊)的三条命令。沿用同一数据库，未变化的成功文件会跳过，重叠的 QCE 消息按消息身份去重。用新增消息独有的短语再验证一次。

**想自动更新**时，先看你缺哪一步。

- 已有别的程序定时生成 JSON。用[纯入库调度](docs/guides/qce-auto-import.md)扫描目录。单独运行 `import-once` 只扫描一次，不会向 QQ 拉消息。
- 希望 Trivae 调用本机 QCE 导出并入库。按[增量导出指南](scripts/qce-incremental/README.md)配置群号和输出目录，先预演，再手动跑通一次。示例首次回看 72 小时，之后从每群上次导出成功时间往前重叠 30 分钟，截止到本次运行前 15 分钟。更早记录请先单独导入。macOS 可再启用每天 10:00 和 22:00 的任务。

## 实时接收

下面以 NapCat 和 Trivae 在同一台机器、同一网络环境为例。首次只开放一个测试群，先验证采集，再决定是否允许机器人回复。

1. **先停用已有的 NapCat 反向连接，限制范围后再连接。** 在项目根目录 `.env` 加入以下两行，替换两个占位值。多个群号用英文逗号分隔。**未设置 `TRIVAE_ONEBOT_GROUP_IDS` 时默认不采集任何群**，留空会报错。也可省略这一整行，连接后在后台逐群开启并保存。已有单群规则优先。旧版本依赖默认全群采集的用户，升级前请显式指定需要的群。

   ```dotenv
   TRIVAE_ONEBOT_TOKEN=替换为自己生成的长随机令牌
   TRIVAE_ONEBOT_GROUP_IDS=替换为获准采集的群号
   ```

2. 按第 3 步启动或重启 Web。**保持 NapCat 连接关闭**，在「后台 → 群聊与权限 → 全部」核对本地群和已配置群。关闭其他群的采集和回复，逐群保存。离线时可输入完整群号手动设置。建连可能立即触发补采。确认范围后，另开终端进入同一项目目录，启动接收端。两端共用 `.env`、模型配置和数据库。

   ```bash
   uv run trivae onebot serve --database data/trivae.sqlite3
   ```

3. 在 NapCat 登录已加入目标群的 QQ，添加 **WebSocket 客户端（反向 WS）**，地址填 `ws://127.0.0.1:8711/onebot/v11/ws`，Token 填上面生成的同一令牌并启用。若使用容器或分机部署，回环地址只指向各自所在的环境，需要另配可达的私有网络。
4. 在「后台 → 群聊与权限」点「同步 QQ 群」，核对「实时采集」并保存。同步只取群目录。在目标群发一条可识别的测试消息，确认已入库。
5. **只接 OneBot 的新库需要先建全文索引。** 收到首条消息后，在「后台 → 开始与导入 → 添加群聊」展开实时接收说明，点「重建全文索引」，或按[首次构建全文索引](docs/guides/getting-started.md#首次构建全文索引)执行一次。已有全文索引的库会随实时消息同步全文索引，可跳过这一步。
6. 运行 `uv run trivae semantic update --database data/trivae.sqlite3` 更新向量索引，再按第 4 步在网页核对原文。后续新消息也要定期运行这条命令才会进入向量索引。
7. 群内回复默认关闭。需要时先将目标群「@ 回复」设为指定成员，添加测试账号并保存，再从该账号 @ 机器人提问。群内问答仅查本群，**私聊白名单用户能查全库**，请谨慎授权。仅用 HTTP POST 上报无法同步在线群目录或发回回复。详见[权限配置](docs/guides/configuration.md#qq-群和权限)。

**长期运行提醒**

- 用专用小号时，优先选择网络稳定、靠近常用登录地的设备。常在国内登录的账号可考虑固定的国内服务器。服务器位置不能保证不掉线，保留能扫码重登的设备，定期检查连接状态。重连补采受可读取的历史范围限制，长时间离线后请核对缺口。
- 用 QCE 补历史、OneBot 接新消息时，记录切换时间。同一段消息在两个来源的标识可能不同，尽量避免长期重叠采集。
- Web、NapCat 管理页、OneBot 和 QCE 接口都应限制在本机或受控私网。远程使用可通过 SSH 隧道访问。后台口令只保护管理入口，聊天页没有多用户隔离。参阅 [NapCat 安全提醒](https://napneko.github.io/develop/security)。

---

## 核心特性

### 1. 可追溯的群聊检索与问答
- **混合检索与上下文还原**：基于 SQLite FTS5 全文检索与 `sqlite-vec` 语义向量索引（WAL 只读快照隔离增量更新），支持按群聊范围和时间窗口定位信息，并自动补全双向回复链上游原消息。
- **原生 Markdown 严格引用**：最终回答直接编译行内引用角标，点击即可在右侧分栏回读原始上下文；遇到覆盖不足、语义索引滞后或引用异常时保留显式降级与诊断，不伪造来源。
- **可选独立证据校准**：支持按需在 `/admin` 或配置中开启独立 Calibration 核验阶段，并在主链路做了 Prompt Cache 前缀稳定性优化。

### 2. 离线导入与 7×24 实时接入
- **QQChatExporter JSON 导入**：支持 V5 / 0.1.0 导出格式，自动去重、规范化入库，并提供静默期检测（`import-once`）与增量索引更新。
- **OneBot 11 实时采集与补漏**：支持通过 Reverse WS / HTTP POST 接入 NapCat 等 OneBot 11 客户端，7×24 实时入库；提供心跳在线态追踪、断线重连自动回溯补采，以及持续掉线防抖邮件告警。

### 3. 多端交互：Web UI、QQ 问答与邮件晚报
- **暖白纸感极简 Web UI**：支持切换全部/单群范围、多轮会话、划词引用追问、流式工具执行时间线、左下角实时采集状态条与断线扫码重连。
- **QQ 群内 `@` 与私聊问答**：支持按群限定检索范围与独立工具白名单，短回复直接发送、长总结以合并转发卡片返回；内置单群/单人每日配额与冷却防刷。
- **每日群聊邮件晚报**：通过 `trivae digest` 定时汇总群聊精华并发送邮件，支持断点恢复与补发。

### 4. 统一管理后台（`/admin`）与生产链路评测
- **热更新控制面（`/admin`）**：可在页面中添加模型并保存到 YAML。单群模型、采集与 `@` 回复权限由伴生控制库（`*.control.sqlite3`）管理，支持热更新。回复权限可选关闭、仅管理员、指定成员和全体成员。后台还可翻查全渠道思考摘要与工具调用 Trace，以及一键触发手动补采或增量向量同步。
- **可复现评测体系**：复用真实查询入口，在隔离 APFS 工作库上通过固定快照、离线三正交维度 Judge（`eval-rubric-v3`）与换位盲比评估改动效果。

---

## 系统架构

Trivae 将规范化原始消息（Canonical Store）与可随时重建的衍生检索索引分离存储；Web UI、QQ 机器人、邮件晚报与离线评测共用同一套 Agent 查询主链路。

```mermaid
flowchart TD
    QCE["QQChatExporter JSON"] --> ING["解析、去重与规范化入库"]
    OB["OneBot 11 / NapCat 实时流与补采"] --> ING
    ING --> DB[("SQLite Canonical Store")]
    DB --> IDX["FTS5 全文 / sqlite-vec 语义增量索引"]
    CTRL[("伴生控制库 /admin")] -. 热配置与权限 .-> ORCH

    WEB["Web UI & /admin"] --> ORCH["统一查询编排 (Router / SoftPlanner)"]
    QQ["QQ 群 @问答 / 私聊"] --> ORCH
    DIG["每日邮件晚报 / Eval"] --> ORCH

    ORCH --> RT["Agent Runtime"]
    RT --> TOOLS["全文、混合检索、回复链上下文与只读 SQL 工具"]
    TOOLS --> DB
    TOOLS --> IDX
    RT --> VER["原生 Markdown 引用编译与可选校准"]
    VER --> OUT["带来源回答 · 右侧分栏回读 · Trace"]
```

详细模块边界与数据流见[系统架构总览](docs/architecture/overview.md)与[增量语义索引设计](docs/architecture/semantic-incremental-index.md)。

---

## 常用 CLI 命令

| 命令 | 用途 |
| --- | --- |
| `uv run trivae web` | 启动本地 FastAPI + Vue Web UI 与 `/admin` 管理后台 |
| `uv run trivae import-once` | 扫描一次稳定的 QCE JSON 并去重入库，加 `--update-indexes` 同步更新索引 |
| `uv run trivae import` | 从目录手动导入 QQChatExporter JSON，不自动建索引 |
| `uv run trivae semantic status \| update \| rebuild \| smoke` | 查看、增量更新、重建或冒烟验证本地语义索引 |
| `uv run trivae onebot serve \| check-health` | 运行 OneBot 11 实时采集/问答服务与掉线邮件巡检 |
| `uv run trivae auth login` | 管理本地 ChatGPT OAuth 登录凭据 |
| `uv run trivae digest` | 生成并发送每日群聊邮件晚报 |
| `uv run trivae trace` | 查看持久化保存的查询 Trace 投影 |
| `uv run trivae eval` | 在隔离工作库上运行生产查询链路评测 |

---

## 产品预览

> 以下截图由现行 FastAPI 后端与正式构建的 Vue Web UI 在隔离合成技术讨论数据集上真实运行拍摄（不含任何真实群聊记录或成员隐私）。详细运行条件与边界见[预览说明](docs/reference/product-preview.md)。

**场景 1：自然语言检索、行内引用角标与右侧分栏原文回读**

> 最近群里讨论的本地检索方案和工程实践，有哪些值得试的？列出要点并附上原话来源。

![Trivae 检索讨论要点并在右侧分栏回读命中原消息](docs/assets/preview-sources.jpg)

**场景 2：多轮持续追问与结构化对照整理**

> 这几天群里大家在 SQLite 并发和增量向量索引上主要踩了哪些坑？
>
> 追问：整理成一张对照表，列出问题、根因和落地做法，方便我照着改。

![Trivae 多轮追问整理 SQLite 并发与增量索引对照表](docs/assets/preview-followup.jpg)

**场景 3：统一管理后台（`/admin`）运行总览与热配置入口**

![Trivae 管理后台运行总览与运维界面](docs/assets/preview-admin.jpg)

---

## 开发验证与评测

仓库内置静态检查、类型校验、单测、结构护栏、真实 Chrome 浏览器端到端验收以及隔离工作库评测：

```bash
# Python 静态检查、类型校验与单元测试（含仓库结构与文档零死链护栏）
uv run ruff check src tests
uv run mypy src
uv run pytest

# 前端 Lint、单元测试与生产构建
pnpm -C web lint
pnpm -C web test
pnpm -C web build

# 真实 Chrome 浏览器端到端验收（隔离合成数据，覆盖桌面/移动端与 /admin）
.agents/skills/verify-trivae/verify-web.sh
```

评测方法论、离线 Judge 标准与质量边界见 [Evaluation 指南](docs/evaluation/overview.md) 与 [`eval-rubric-v3`](docs/evaluation/rubric-v3.md)。

---

## 文档导航

完整分类索引见[文档总目录](docs/README.md)。

| 文档 | 适合什么时候阅读 |
| --- | --- |
| [当前项目状态](docs/PROJECT_STATUS.md) | 确认当前已验证能力、默认模型与已知限制 |
| [本地安装与使用](docs/guides/getting-started.md) | 第一次运行、导入数据、重建索引与启动服务 |
| [配置、索引与排障](docs/guides/configuration.md) | 调整模型 profile、OAuth、预算与故障定位 |
| [系统架构总览](docs/architecture/overview.md) | 理解存储、检索工具矩阵、Agent、引用与 Trace |
| [Semantic 增量索引](docs/architecture/semantic-incremental-index.md) | 理解 WAL 快照隔离、增量切段与向量复用 |
| [QCE 本地增量导入](docs/guides/qce-auto-import.md) | 配置本机定时同步与 macOS launchd 调度 |
| [群聊邮件晚报](docs/guides/daily-digest.md) | 配置每日群聊总结、SMTP 发信与补发恢复 |
| [Evaluation 与质量边界](docs/evaluation/overview.md) | 了解固定快照、Trace 与对照评测 |
| [开发增量日志](docs/DEVLOG.md) | 查看近期实质性迭代、云端部署与验证记录 |

---

## 当前边界与隐私说明

- **数据与媒体边界**：离线导入面向 QQChatExporter JSON，实时接入面向 OneBot 11；图片/语音等媒体可保留结构与来源位置，当前**不提供 OCR 或语音转写**。
- **本地优先，不等于完全离线**：聊天记录、索引与会话默认保存在本机或私有服务器；执行查询时仍会将问题、会话上下文及相关检索片段发送至你配置的模型 Provider。
- **部署与鉴权边界**：Web 主聊天界面面向个人或受控私有环境，无多租户隔离；`/admin` 管理后台在配置 `TRIVAE_ADMIN_PASSWORD` 后强制 HMAC Cookie / Bearer 鉴权，该口令不覆盖普通聊天接口。
- **结论边界**：回答附带来源不代表语义推理绝对正确；检索覆盖受范围、分页与工具预算限制，关键结论建议展开来源核对原始上下文。
- **授权说明**：仓库当前未提供根目录 `LICENSE` 文件，源码公开可见不代表自动授予商用或再分发许可；第三方组件与参考来源见[第三方声明](docs/reference/third-party-notices.md)。

## 致谢

感谢 [QQ Chat Exporter](https://github.com/shuakami/qq-chat-exporter) 项目提供聊天记录导出工具及结构化 JSON 格式，以及 [NapCat](https://github.com/NapNeko/NapCatQQ) 等 OneBot 11 生态项目。
