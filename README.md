<div align="center">
  <img src="docs/assets/trivae-icon.svg" alt="Trivae" width="68" height="68" />
  <h1>Trivae</h1>
  <p><strong>让高噪音 QQ 群聊历史变得可搜索、可追溯、可随时复核。</strong></p>
</div>

Trivae 是一个本地优先的 **QQ 群聊智能检索与知识协作系统**。支持离线导入导出记录，也可通过 OneBot 11（如 NapCat）进行 7×24 实时采集；你可以直接在 Web UI、QQ 群 `@` 问答或每日邮件晚报中，用自然语言找回历史资源、梳理多轮讨论脉络，并逐条核验原始聊天依据。

**Python 3.12+ · FastAPI · Vue 3 · OpenAI Agents SDK · SQLite FTS5 · sqlite-vec · OneBot 11**

[核心特性](#核心特性) · [系统架构](#系统架构) · [快速开始](#快速开始) · [产品预览](#产品预览) · [文档导航](#文档导航) · [当前状态](docs/PROJECT_STATUS.md)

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

## 快速开始

### 环境要求

- **Python 3.12+**（SQLite 需启用 FTS5）与 **[uv](https://docs.astral.sh/uv/)**
- **Node.js 22.12+（22 系列）或 24+** 与 **pnpm**

### 1. 安装依赖并构建前端

```bash
git clone https://github.com/kaguranananana/Trivae.git
cd Trivae

uv sync --extra dev --extra semantic
pnpm -C web install --frozen-lockfile
pnpm -C web build
cp .env.example .env
```

> 若本机已有 `.env`，请直接编辑，不要覆盖现有配置。

### 2. 配置模型

可以先启动 Web，再点击对话框旁的模型名称，或打开「后台 → 模型配置」。在「我的模型」中编辑 DeepSeek 或添加 OpenAI 兼容服务，填写服务地址、模型 ID 和 API Key，点击「保存模型」。要使用 ChatGPT 订阅，请先运行 `uv run trivae auth login --provider chatgpt`，再添加账号目录里实际可用的型号。

在「对话使用的模型」中分别选择网页和 QQ，点击「保存对话设置」。下一次提问生效。初始网页模型为 `deepseek-flash`，也可沿用已有的 `DEEPSEEK_API_KEY`。配置写入 [config/models.yaml](config/models.yaml)，新密钥单独保存在同级的 `.trivae-keys/`。详情见[配置指南](docs/guides/configuration.md)。

### 3. 接入聊天记录

#### 方式 A：离线导入 QQChatExporter JSON

将导出的 JSON 文件放入 `data/raw/` 并执行导入与索引构建：

```bash
mkdir -p data/raw
uv run trivae import-once --raw-dir data/raw \
  --database data/trivae.sqlite3 --update-indexes

uv run trivae import-once --database data/trivae.sqlite3 --status
uv run trivae semantic status --database data/trivae.sqlite3
```

`import-once` 默认会等待文件静默 60 秒以避开尚未写完的导出文件；首次构建语义索引会下载本地 Embedding 模型（`Qwen/Qwen3-Embedding-0.6B`），请预留磁盘与内存空间。

#### 方式 B：7×24 实时接入（OneBot 11 / NapCat）

在项目 `.env` 设置 `TRIVAE_ONEBOT_TOKEN`，与 NapCat 的访问令牌一致。**如只想采集指定群，启动前先设置 `TRIVAE_ONEBOT_GROUP_IDS` 为逗号分隔的群号**。未设置采集名单时，接收端默认采集所有群的新消息。群内回复默认关闭。

```bash
uv run trivae onebot serve --database data/trivae.sqlite3
```

在 NapCat 配置反向 WebSocket 连接 `ws://127.0.0.1:8711/onebot/v11/ws`。用同一份数据库和模型文件启动 Web，在「后台 → 群聊与权限」点击「同步 QQ 群」，按群设置「实时采集」和「@ 回复」并保存。同步只读取群名和群号。仅使用 HTTP POST 上报时可手动按群号设置，无法获取在线群目录或发送回复。

### 4. 启动 Web UI 与管理后台

```bash
uv run trivae web --database data/trivae.sqlite3 --host 127.0.0.1 --port 8710
```

- 浏览器打开 **http://127.0.0.1:8710** 即可选择群聊范围提问，点击回答中的引用角标或「来源」按钮即可在右侧分栏回读原消息。
- 点击侧栏右上角 **后台**（或访问 `/admin`）进入管理后台；如通过公网反向代理暴露，请务必配置 `TRIVAE_ADMIN_PASSWORD`（未配置时会自动拦截反代请求并返回 `403`）。

完整步骤与常见问题见[本地安装与使用指南](docs/guides/getting-started.md)。

---

## 常用 CLI 命令

| 命令 | 用途 |
| --- | --- |
| `uv run trivae web` | 启动本地 FastAPI + Vue Web UI 与 `/admin` 管理后台 |
| `uv run trivae import-once` | 自动检测稳定新增/变更的 QCE JSON，去重入库并更新索引 |
| `uv run trivae import` | 手动导入指定的 QQChatExporter JSON 文件 |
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
- **部署与鉴权边界**：Web 主聊天界面面向个人或受控私有环境，无多租户隔离；`/admin` 管理后台在配置 `TRIVAE_ADMIN_PASSWORD` 后强制 HMAC Cookie / Bearer 鉴权，公网部署请务必配合反向代理与强口令，切勿裸奔开放。
- **结论边界**：回答附带来源不代表语义推理绝对正确；检索覆盖受范围、分页与工具预算限制，关键结论建议展开来源核对原始上下文。
- **授权说明**：仓库当前未提供根目录 `LICENSE` 文件，源码公开可见不代表自动授予商用或再分发许可；第三方组件与参考来源见[第三方声明](docs/reference/third-party-notices.md)。

## 致谢

感谢 [QQ Chat Exporter](https://github.com/shuakami/qq-chat-exporter) 项目提供聊天记录导出工具及结构化 JSON 格式，以及 [NapCat](https://github.com/NapNeko/NapCatQQ) 等 OneBot 11 生态项目。
