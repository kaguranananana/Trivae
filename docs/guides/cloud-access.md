# Mac 云端入口与工具失败巡检

这套入口适用于已经有云主机运维权限的个人 Mac。使用当前 macOS 账号的 SSH 密钥和已核对的主机密钥。能以这个账号运行程序的人也能打开后台，离开电脑时请锁屏。公网入口仍要求原来的两层验证。请勿通过公网明文 HTTP 传输口令。

## 打开和退出

首次在某个浏览器中使用时，双击本机的「Trivae 云端」应用（会用系统默认浏览器打开一次激活链接），或在终端执行 `curl --noproxy '*' -fsS --unix-socket ~/.config/trivae/cloud/open.sock http://localhost/` 复制一次性链接到目标浏览器打开。激活完成后，即可直接收藏、固定标签页或添加到程序坞访问 `http://trivae.localhost:18710`（包括 `/admin`、`/digests`），关闭标签页、重启浏览器或重启 Mac 后均无需再次通过应用启动。重新启动云端 Web 后直接刷新即可；若整台服务器正在重启，等 SSH 与 Web 恢复后再刷新。在后台点击「退出后台登录」会清除当前浏览器的本机授权并重新加载页面（销毁已加载的对话状态，并同步退出同浏览器其他标签页），重新激活一次即可再次进入。原公网地址的浏览器本地偏好和草稿不会迁移。

[入口脚本](../../scripts/macos/cloud.mjs)由用户级 LaunchAgent 运行，使用 Node 26 和系统 SSH。只在 IPv4 回环监听，首次激活身份由用户私有目录中的 Unix 套接字（`~/.config/trivae/cloud/open.sock`）签发 60 秒一次性链接，请勿分享链接。激活后服务端将授权会话及 1 年过期时间持久化保存在 `0600` 权限的 `~/.config/trivae/cloud/sessions.json`（最多保留 16 个浏览器会话），浏览器侧保存在 `http://trivae.localhost:18710` 来源绑定的 `localStorage` 中，仅通过 `X-Trivae-Session` 请求头向同一来源（含端口 `18710`）发送，其他端口不会收到；同时校验 `Host`、`Origin` 与 `Sec-Fetch-Site` 拦截跨站及本机其他端口（`same-site`）请求。

云端 Web 监听回环 8000 端口，工作目录为 `/opt/trivae`。云端进程读取现有 `.env.admin`，通过本机登录接口为管理请求换取 Cookie，经 SSH 传给本机代理。密码留在服务器，本机授权请求头不会透传给云端，云端响应 `Set-Cookie` 也不会返回浏览器。入口不重放已提交的写请求。若停用，在终端执行 `launchctl bootout gui/$(id -u)/local.trivae.cloud`，移走 `~/Library/LaunchAgents/local.trivae.cloud.plist`、应用和 `~/.config/trivae/cloud/sessions.json`。撤销服务器上的 SSH 授权可阻止再次连接。

## Mac 反向桥接 ChatGPT 订阅模型

当云端主机无法直连 OpenAI 官方端点时，可在 Mac 侧启用 [chatgpt_bridge.py](../../scripts/macos/chatgpt_bridge.py)，由 `cloud.mjs` 监听用户私有目录的 `0600` Unix Socket，并通过独立 SSH `-R` 通道反向映射至云端回环端口（`127.0.0.1:18715`，与网页 `-L` 隧道隔离）。云端配置 `TRIVAE_CHATGPT_BRIDGE_URL=http://127.0.0.1:18715`（只接受显式回环 HTTP 原点）后，在后台 `/admin?tab=models` 点击「＋ 添加模型 → ChatGPT 订阅」添加如 `gpt-6.3-astra`（或在云端 `config/models.yaml` 将对应 profile 设为 `selectable: true`），即可在对话框模型选择器中选用。仓库内置 `config/models.yaml` 默认仍保留 `selectable: false` 供独立配置与评测使用。

- ChatGPT OAuth 凭证与刷新令牌始终留在 Mac 本机，云端配置桥接后不会读取或发送本地 OAuth 凭证。
- 桥接进程首次使用后会固定当前授权账号，`/health` 同步检查该绑定账号状态；可在后台 `/admin?tab=models` 的「ChatGPT 订阅账号」卡片中直接切换已保存账号、退出或唤起 Mac 系统浏览器登录新账号（桥接自动热切并淘汰云端 ChatGPT Runtime 缓存，无需重启服务）。若改在 Mac 终端使用 CLI 切换账号，需执行 `launchctl kickstart -k gui/$(id -u)/local.trivae.cloud` 重启桥接以绑定新账号。
- Mac 休眠或断网时，云端立即报告 `CHATGPT_BRIDGE_OFFLINE`，不影响 DeepSeek 网页对话或固定使用 `deepseek-flash` 的 QQ 机器人。
- 回滚 Mac 侧改动时，恢复 `~/.config/trivae/cloud/cloud.mjs` 与 `~/Library/LaunchAgents/local.trivae.cloud.plist` 备份并重新加载 LaunchAgent 即可。

## 查询失败巡检

[扫描器](../../scripts/trace_failures.py)在服务器内读取 `data/traces/trace-*.log`。按调用身份合并工具和运行时的同一错误，只输出 Trace 编号、终态、事件序号、工具名和错误码。检查有终态或停止写入至少 15 分钟的日志。只返回部分结果或触及分页上限不单独计作错误。损坏的文件会单独列出并重试，不阻塞其他文件。未写入文本日志的故障可能漏报。默认导出使用单独的 `<trace_id>.transcript.log` 或 `<trace_id>.raw.log`，显式指定输出时请避开事件原件。

在仓库根目录用 `python3 scripts/macos/trace_watch.py <SSH目标>` 检查新增事件。首次扫描包括已有日志。无新增时自动更新进度，有新增时须在完成研判后追加 `--ack` 确认这批记录。不要同时启动多次巡检。进度保存在本机 `~/.config/trivae/cloud/`，未确认的批次下次会再次检查。SSH 失败不会推进进度。

本机 Codex 定时巡检依赖电脑在线、Codex 可运行及 SSH 可用。恢复后从上次进度补查。先看同次重试、最终状态与影响，再用合成数据复现。临时超时、索引更新间隙和合理拒绝不能单凭错误码判为程序缺陷。只发布通过验证和审查的修复。
