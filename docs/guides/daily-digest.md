# 群聊邮件晚报

晚报沿用 QQ → QCE → Canonical 数据库，优先推送能直接获取的项目与资料、可复用的实操经验、具体招聘与面试经验。普通讨论、情绪、站队、薪资传闻、没有有效回应的问题不单独推送，也不靠附加通用建议包装成经验。没有达到标准的内容允许返回空列表，不为覆盖全部群聊或分类凑数。

先显示群名，再展示该群的有用条目。每项先列相关项目、文章、仓库或演示的原始链接，正文直接讲清它是什么、能做什么、适合谁、原文给出的用法或实际经验，以及必要条件和结果；求职内容保留具体题目、准备或表达方法、投递做法与招聘流程要点。确有价值且材料充足的经验可写400至800字或更长，简短资源分享按真实信息量写。不会仅因讨论很长就整段复述，也不为凑字数补充不存在的功能或步骤。

正文默认使用“有人”“一位使用者”“分享者”，只有区分观点确有必要时才使用短标记。模型输入的作者元数据和折叠来源标签均使用群内短标记，避免堆砌昵称。项目名、公司名和必要技术名词保留；原作者身份及逐字原文仍保存在来源工件中，不改 Canonical。标题不重复程序已展示的群名，同群用途无关的项目也不打包成一个话题。

原始消息的群名、时间、作者和连续摘录放在话题末尾的“展开原始发言”区域，HTML默认关闭，按需查看。纯文本邮件没有折叠交互，只保留详细正文与资源链接，提示在HTML版查看原文。网页样稿使用原生`details/summary`；2026-10-24用户已在QQ邮箱实际收件中确认“能正常展开”。所有原文仍保存在`report.json`与输入清单中。

## 生成样稿

```sh
.venv/bin/python -m trivae digest preview --date 2026-10-23
```

`--date` 使用北京时间自然日，不传时读取最近24小时。样稿保存到本机 `data/digests/preview-*/`：`report.html`、`report.md`、`report.json`、完整正文分段清单 `inventory.json` 及模型请求/响应/安全观测 `trace.jsonl`。异常写入 `error.log` 后继续抛出，不生成假空日报。样稿不发送邮件，也不推进正式日报水位。原始聊天与以上工件均不提交Git。

时间范围内的 Canonical 根消息在一个只读事务中读取，并复用正式转发树恢复内部正文；明确的直接回复父消息额外读入并标记为前情。系统通知和空正文不送模型，其他文字均按群、按实际体量分批阅读，长消息连续分段；各批完整整理后再按群综合。综合阶段同时接收候选和候选所引用的完整原文片段，避免只对短摘要再次压缩而丢失背景。分批阶段的编号与连续原文摘录必须匹配，综合只选择已验证的引用编号，真实摘录由主程序原样绑定；同一话题混用不同群的来源会明确报错。引用校验不等于语义上自动证明每句结论，仍应查看样稿。

这条路径不重新构建语义索引，也不把普通问答的一次有限检索冒充全天覆盖。分批阅读保证已选择文字实际进入模型输入，不保证所有有用主题必然被模型保留；图片/语音未做OCR或转写，未展开转发会明确披露。可点击的资源链接只取自该话题明确选中的连续原文摘录，不从模型生成的网址构造，也不自动列出同一长消息中其他话题的网址。

## 邮件配置与发送

复制 `.env.digest.example` 为本机 `.env.digest`，填写 SMTP 服务、发件地址、收件地址及授权码。模型仍读取原来的 `.env` 和登录状态；不需要另一份模型密钥。QQ邮箱使用 `smtp.qq.com:465`、SSL及邮箱授权码；授权码的获取与管理见[QQ邮箱官方帮助](https://help.mail.qq.com/detail/0/985)。不要将授权码写入聊天或Git。

SMTP不会自动使用HTTP客户端的`HTTPS_PROXY`。若现有网络需要HTTP隧道，可在本机显式配置`TRIVAE_SMTP_HTTP_PROXY=http://127.0.0.1:7892`，由该代理处理SMTP域名与CONNECT连接，隧道内继续校验原SMTP主机的TLS证书；不修改系统DNS或QQ。此项仅支持无认证的HTTP代理，留空为标准直连，配置后不会在失败时自动退回直连、换端口或换代理。代理未就绪或拒绝CONNECT在邮件提交前明确失败，沿用`send_not_submitted`状态。

该选项来自真实Failure Case：本机系统DNS对`smtp.qq.com`和`api.openai.com`均超时，而已配置HTTP代理可以连上QQ SMTP、通过证书校验并收到220欢迎语。回归使用实际本机HTTP隧道与SMTP对话，在SMTP域名本地DNS失败时验证发送，以及代理503时不认证、不提交邮件；测试中仅替换TLS握手，真实远端TLS另以无认证连接检查。

```sh
# 正式生成并发送；初期读取最近24小时，之后读取上次成功邮件水位以后的变更。
.venv/bin/python -m trivae digest run --mail-env-file .env.digest

# 补发指定日报日期；读取截止仍为真实当前时间，不占今天晚间的发送名额。
.venv/bin/python -m trivae digest run --delivery-day 2026-10-26 --mail-env-file .env.digest

# 状态检查不创建数据库、不调用模型、不发信。
.venv/bin/python -m trivae digest status

# 检查失败原因后，显式发送已生成的同一份正文，不重新调用模型。
.venv/bin/python -m trivae digest send --run-id <日报运行编号> --mail-env-file .env.digest

# 仅在已检查模型生成失败后显式续跑；成功批次不会再次请求模型。
.venv/bin/python -m trivae digest resume --run-id <日报运行编号> --mail-env-file .env.digest

# 样稿续跑须继续使用相同日期与原目录。
.venv/bin/python -m trivae digest preview --date 2026-10-23 --resume-from data/digests/<原样稿目录>
```

邮件同时包含纯文本和HTML。日报运行及发送状态保存在同目录的 `trivae.digest.sqlite3`，与Canonical分开。只有SMTP接受邮件后才标记 `sent` 并推进水位；同一日报日期已经成功发送时，再次触发只返回 `already_sent`。生成与发送失败均保留原始错误。连接或认证失败发生在邮件提交前，记为`send_not_submitted`；下次既有触发可复用这份正文继续发送，跨日恢复后还会生成当日新增内容。`ready`同样尚未发信，可以恢复。`sending`、`send_failed`可能涉及服务端已收到但客户端未确认，仍明确停止，需核对后显式使用`digest send`。没有在模型或SMTP调用内新增循环重试。

SMTP接受表示服务器已接收，不等同于已经进入收件箱；进程若在SMTP接受与本地确认之间中断，应先查发件箱再决定是否显式重发。`--delivery-day`仅选择补发对应的日报日期，正文会显示真实读取时间窗，跨日补发主题带“【补发】”；显式`resume`继续沿用原运行的日报日期，已成功日期不能重复发送。

正式增量沿用 `canonical_message_changes` 的revision、群与消息时间定位实际变化，因此迟到旧消息、转发正文补齐都可进入下一期。只在成功发信后推进，不用原消息时间截断新入库数据。独立进程锁防止人工运行和系统触发同时发送；没有自动模型重试、端口切换或渠道降级。

首份真实样稿曾在16批全部完成后遇到综合请求HTTP520，因此提供显式续跑。它逐字段比较完整输入清单及Canonical revision，再逐字比较各阅读批次的原始prompt；只重用引用重新校验通过的阅读响应，Trace单独记录 `reused_completed_stage`，不伪造新HTTP或重复记Usage。快照或阅读prompt变化时明确退出，不能混用旧批次；综合阶段在显式续跑时重新执行。原失败日志追加保留，不在定时任务中自动循环。

后续真实综合曾返回54项并将原句中的“缓存里吗”改成“缓存吗”，原引用校验正确拒绝。最终综合契约因此改为只选择顺序引用编号，程序从已验证候选绑定原文，拒绝旧的自由改写摘录形状；没有放宽字面匹配，也没有修改失败输出。

## 接入晚间导入

复用现有macOS调度管理器，但日报有独立的按需LaunchAgent：

```sh
# 默认仅准备，不注册系统服务、不发送邮件。
.venv/bin/python scripts/macos/launchd_import.py install --job digest

# 配置好发件信息并核对样稿后启用独立worker；安装本身不会发信。
.venv/bin/python scripts/macos/launchd_import.py install --job digest --enable

# 日报有自己的进程状态、标准输出及错误日志。
.venv/bin/python scripts/macos/launchd_import.py status --job digest
```

启用晚报后，按现在的导入方式**只选一条**命令。两个安装器会替换同名任务，选错纯入库会停止自动导出。

- 已配置 [QCE 增量导出](../../scripts/qce-incremental/README.md)（10:00、22:00），使用 `bash scripts/qce-incremental/install_launchd.sh --digest-label com.trivae.daily-digest --enable`。需保持本机 QCE 和 QQ 在线。
- 已有程序提供 JSON，只定时入库（10:30、22:30），使用 `./scripts/macos/install-import.sh --digest-label com.trivae.daily-digest --enable`。

2026-10-27排查期间新增的QQ快捷登录自启动已撤销：用户报告QQ账号被冻结，启动日志存在登录态失效后重复快捷登录。该服务已禁用，启动配置及代码已移除。用户自行登录后明确授权继续采集和推送，同时要求不要自行启动QQ；随后只恢复原导出入库任务及独立邮件worker，继续连接已经运行的本机QCE。QQ/NapCat启动、重启及自动登录均不在该授权范围内；关闭QCE或登录失效时任务只暴露连接或业务错误，不通过启动QQ恢复。任务加载成功不等于实际导出、发信或自然晚间触发已验收。

若现有导入使用自定义数据库、raw目录或label，更新导入时应继续传入这些已有参数。`--digest-label` 可选，未配置时导入行为保持原契约；北京时间22点之后的成功导入才dispatch，上午、失败、文件待稳定或索引pending都不会触发。日报没有第二个固定发送时间，也没有失败后自动反复发信的KeepAlive。导入退出码只代表导入及dispatch，邮件结果必须查看日报状态与日志，不能以导入成功代替邮件成功。

这是本机用户LaunchAgent，依赖机器运行且用户已登录。模型网络沿用现有环境；若本机已验证需要代理，可在本机 `.env.digest` 中显式配置该进程所需的 `HTTPS_PROXY`，不改全局网络，也不会在程序内自动换连接路径。
