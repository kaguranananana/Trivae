# 用 Trivae 查询微信群历史

`trivae import-weflow` 每次读取一份已获授权的微信群 **ChatLab JSON**。导入和命令行检索均在本机完成。需要自然语言问答时，用 `web --weflow` 在原有对话页选群、提问、追问和打开消息来源。当前验收使用合成数据，真实 WeFlow 文件的字段与跨导出 ID 稳定性仍需用对应版本的样本核对。

## 先预检，再导入

在 WeFlow 选择单个测试群，格式选 **ChatLab JSON**。将导出文件放在项目和自动导入目录之外。在已完成[本地安装](getting-started.md)的仓库根目录运行以下命令，按实际文件位置修改变量。

```bash
A="$HOME/WeFlow-exports/A.json"
B="$HOME/WeFlow-exports/B.json"
DB="$HOME/.local/share/trivae-wechat/test-account/chat.sqlite3"
uv run trivae import-weflow --file "$A" --check
```

`--check` 不打开数据库。检查 `error_count`、缺消息 ID 数 `missing_id_count`、回复条数 `reply_count` 和有目标 ID 的回复条数 `reply_target_id_count`。目标 ID 按通过校验的原始回复字段统计。目标 ID 存在不代表原消息一定在文件里，也不代表单快照模式会建立回复关系。

- **platform_id** 使用群 ID 和原消息 ID 定位原文。重导相同字节，即使文件改名，也不会重复插入。
- **snapshot_only** 表示至少一条记录缺消息 ID。整份文件按内容摘要和从零开始的原下标定位。同秒同人同文的两条消息都会保留。该库只接受这一份文件的逐字节重放，原始 ID 只留在原记录，不建立回复关系。
- **account_required** 为真时必须提供 `--account`。建议始终使用固定的本地别名，每个导出账号单独一库。别名和文件中的 `ownerId` 都须与首次导入一致。后者可能表示群所有者，不能据此确认谁在导出或哪条消息属于本人。

首次使用请选择新目录或空目录，数据库文件名以 `.sqlite3` 结尾。不要放在当前目录的 `data/` 下，也不要放在有 `freeze.json` 的评测目录或其任何子目录内。确认样本和账号后写入。

```bash
uv run trivae import-weflow --file "$A" --database "$DB" --account test-account
```

只处理 UTF-8 编码的 [ChatLab 0.0.2](https://github.com/ChatLab/ChatLab/blob/6541bb82f9c98204694b917a7b283409c4c1fded/docs/cn/standard/chatlab-format.md) JSON 对象，上限 32 MiB。要求 `chatlab.exportedAt` 和消息时间均为整数秒，`meta.platform` 为 `wechat`，`type` 为 `group`，群名和字符串 `groupId` 非空，含 `members` 数组和非空 `messages` 数组。普通 JSON、JSONL、私聊、无群 ID、重复或非字符串消息 ID 均会在建库前拒绝。遇到超限请缩短导出时间范围。

## 在原有 Web 对话页提问

1. 确认导入结果中 `index_status` 为 `ready`，核对坏行和冲突。微信模式只用本机 FTS5，安装 Python 环境时无需 `semantic` 依赖。
2. 确认[网页对话模型](configuration.md)及其凭据。如果已在 QQ 的管理后台配置好模型，启动时可用 `TRIVAE_MODELS_CONFIG` 显式指定那个 `models.yaml` 的绝对路径。未指定时使用专库旁的模型配置或仓库默认配置。微信模式没有管理后台。
3. 在仓库根目录构建前端并启动单独的本机端口。若已为当前版本构建过前端，可直接运行最后一条。

```bash
pnpm -C web install --frozen-lockfile
pnpm -C web build
uv run trivae web --weflow --database "$DB" --port 8711
```

打开 [本机对话页](http://127.0.0.1:8711/)，点击「选择微信群」。同名群可用群号区分。输入一条包含已知关键词的问题，例如「上周的例会改到了哪里？请引用原消息。」点击回答里的编号查看原话、发言者与上下文。追问会沿用同一个群，换群会新建对话。补导后刷新页面，重新核对范围。

如果模型没有检索就写出来源编号，系统会拒绝提交这轮回答。可以换成「请检索含有某个原词的消息，并引用原话」，再点开来源复核。系统会核对引用是否来自本轮可见的消息。判断是否答全、结论是否符合原意，仍要看原文。

**提问会把问题、会话上下文和检索到的消息片段发送给当前模型。** 仅处理获授权的数据，并确认模型服务可接收这些内容。若要完全离线查原文，请用下方的 `search-weflow`。本机监听限制不能代替账户隔离，请勿代理到外网或在共享电脑上对其他人开放。

微信模式复用 `TrivaeApplication.query`、流式接口与原消息引用校验。每次只允许一个已入库微信群，不能合并查询 QQ 和微信。模型可检索原文、读取近期消息和展开上下文与直接回复。该模式不启用成员目录、SQL、向量检索、外部搜索、Python 沙箱、日报或 OneBot。它不连接微信客户端，不接收新消息。

## 需要合并两份同群导出时

在同一账号下另导出一份有重叠时间范围的 B。建议在测试群里准备同秒连发、引用回复和改昵称的样例。先比对，保留导出版本和选项。

```bash
uv run trivae import-weflow --file "$A" --check --compare "$B"
```

比较只读。检查共同 ID 数 `shared_id_count`、同 ID 的稳定字段冲突数 `conflict_count`、字段相同但疑似换 ID 数 `possible_id_change_count`。按出现次数比较，昵称变化不算冲突。相同内容也可能来自不同消息。没有共同 ID、有坏行、冲突或疑似换 ID 时，`needs_review` 为真。两份字节相同、群或所有者不一致、缺 ID 均无法作为稳定性对照。

**确认重叠区的消息 ID 和回复指向稳定后**，才对已导入 A 的库运行以下命令。手工确认只适用于核对过的文件。不同群按群 ID 隔离，群名相同不会合并。

```bash
uv run trivae import-weflow --file "$B" --database "$DB" --account test-account --merge
```

## 读结果与恢复

进度写到标准错误，标准输出为 JSON。摘要含批次号、快照摘要前缀、新增、重复、冲突、坏行数与最多 10 个坏行下标。冲突计入重复，保留初版正文，并将差异写入 `message_variants`。在本机运行 `uv run trivae import diagnostics --database "$DB" --batch-id "<批次号>"` 可只读查看完整错误下标和原因。微信专库的诊断隐藏会话 ID，仍需避免分享库文件和原始记录。

| 退出码 | 含义和处理 |
| --- | --- |
| 0 | 预检通过，或批次完成且 `index_status=ready`。索引操作 `rebuilt` 为重建，`reused` 为复用，`repaired` 为无新增时补建 |
| 1 | 检查失败、需要复核、记录不完整、冲突或索引失败。文件级错误阻止导入，`partial` 已提交合法行。索引失败时保留已提交批次，修复后原命令重跑 |
| 2 | 参数有误，查看 `uv run trivae import-weflow --help` |
| 75 | 同库导入锁被占用，等待任务完成再试 |
| 130 | 手动中断。提交前整批回滚，提交后可用原文件重跑补建索引 |

## 只读查找原文与回复

已导入后，用 `search-weflow` 在专库查原文。两种模式都不启动 Web、模型或网络服务。默认只显示类型、北京时间、来源内容摘要前 12 位和零起始的消息下标。确认在私人终端中查看后，加 `--show-text` 输出正文、当时的群昵称或显示名及账号名。查询词可能留在 shell 历史记录中。

```bash
uv run trivae search-weflow --database "$DB" --keyword "例会 周三" --limit 5
uv run trivae search-weflow --database "$DB" --query "例会现在固定在周几？" \
  --as-of 2026-05-31 --context 1 --limit 5 --show-text
```

| 用法 | 范围 |
| --- | --- |
| `--keyword` | 按现有 FTS 规则查找。空格分隔的词必须在同一条消息中全部命中，按时间由新到旧返回 |
| `--query` | 按中文相邻双字与其他单词部分匹配，命中多个词或较少见词的消息优先，同分时优先较新消息。仅返回相关片段，不判断哪条通知已生效 |
| `--group-id` | 多群库必须填写单个 `meta.groupId`，不按群名猜测。单群库可省略 |
| `--as-of` | 日期包含北京时间当天。带时区的 ISO 时间（如 `2026-05-31T23:59:59+08:00`）包含给定秒。没有时区的具体时刻会被拒绝。过滤按发言时间，不能还原后来才导入的历史在当时的入库状态 |
| `--limit`、`--context` | 最多返回 1–50 条命中（默认 10），前后各 0–3 条相邻消息（默认 0）。有目标 ID 的直接引用另列在 `reply_to`，不重复列入同一命中的相邻消息。目标在范围外或未导入时为 `null` |

关键词或问题长度最多 256 字符。问题拆分后最多 48 个不同的词，每词保留所选群及截止时间内最新 512 条候选。若候选或结果超限，`truncated` 为真。少用宽泛词，必要时换更具体的关键词。空结果退出 0，缺失或过期的索引须先重放原文件补建，查询不会自行建库或重建索引。

## 数据范围与回退

微信专库按文件字节的 SHA-256 生成来源名，保留原文件名、账号别名、导出元数据、原消息 JSON 与发言时的显示名。媒体仅保留消息类型、可用文字和来源，不读取附件，不做 OCR 或转写。数据库和日志均为本机明文，请勿上传到仓库、Issue 或公开云盘。

Web 只读打开已导入的消息库。问答会话、运行记录和控制状态另存于库旁的 `weflow-history-<首次写入消息的批次号>/` 目录。重放、补导沿用原目录。在同一路径重新建库会分配新的目录。备份时请先停止服务并保管整个专库目录和原导出文件。

普通 `web` 和 QQ 导入器会拒绝微信专库，`web --weflow` 同样会拒绝 QQ 库、空库和未就绪的全文索引。要恢复 QQ 使用，停止微信服务并用原来的 QQ 数据库启动 `uv run trivae web`。无需迁移 QQ 数据。
