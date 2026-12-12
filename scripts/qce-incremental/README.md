# 让 QCE 定期导出新消息

适用于能在同一台机器上运行 QQ Chat Exporter（QCE）和 Trivae 的用户。脚本依赖 Unix 的 `fcntl`，定时安装器使用 macOS 的 launchd。若已有程序定时生成 JSON，直接用[纯入库调度](../../docs/guides/qce-auto-import.md)，无需再导出一次。

## 先手动跑通一个群

1. 先完成[安装和首次导入](../../README.md#快速开始)。在本机启动 QCE，确认 QQ / NapCat 在线且能导出目标群。脚本从当前用户的 `~/.qq-chat-exporter/security.json` 读取令牌，不要把令牌复制到项目里。
2. 在项目根目录运行以下命令，记下最后一行输出的绝对路径。

   ```sh
   mkdir -p data/raw
   cp -n scripts/qce-incremental/config.example.json scripts/qce-incremental/config.json
   (cd data/raw && pwd -P)
   ```

3. 编辑 `scripts/qce-incremental/config.json`。把 `groups` 第一项的 `id` 和 `name` 换成获准采集的群号和群名，将上一步的路径填进 `output_dir`。确认 `base_url` 与本机 QCE API 的端口一致，示例为 `http://127.0.0.1:40653`。保留示例的其他字段。已有配置时请直接编辑。
4. 预演并核对群号、时间范围。预演不连接 QCE，也不修改导出进度。默认首次从当前时间前 72 小时开始，到 15 分钟前为止。如果上次手动导出的截止时间更早，请先补齐间隔，或为这个群设置 `initial_start_time`（Unix 秒）。

   ```sh
   .venv/bin/python scripts/qce-incremental/incremental_backup.py --dry-run
   ```

5. 确认后执行一次真实导出、入库和索引更新。新文件会先静置约一分钟。单独运行脚本不带 `--then-import` 时只导出。

   ```sh
   .venv/bin/python scripts/qce-incremental/incremental_backup.py --then-import --update-indexes
   .venv/bin/python scripts/qce-incremental/incremental_backup.py --status
   .venv/bin/python -m trivae import-once --database data/trivae.sqlite3 --status
   .venv/bin/python -m trivae semantic status --database data/trivae.sqlite3
   ```

**分开检查导出和入库。** 第一个状态命令中的 `progress` 按群记录上次成功导出的截止时间 `end_time`、文件和条数。它只说明 QCE 已保存文件，零条也可能成功。再检查入库状态没有未完成文件或索引待办，向量索引为 `completed`，并从网页核对一条导出时间范围内的新消息。

之后重跑同一条导出命令即可。每个群从上次成功截止时间往前重叠 30 分钟，已入库的 QCE 消息按身份去重。若导出成功但索引失败，保留 `state.json`，修复错误后按[单次执行与处理状态](../../docs/guides/qce-auto-import.md#单次执行与处理状态)补跑入库和索引。不要提交配置、状态、导出文件或日志。

## macOS 定时运行

先在终端成功构建一次本地向量索引。定时任务要求离线读取模型缓存。以下命令仅准备配置，检查输出的路径和时间。

```sh
bash scripts/qce-incremental/install_launchd.sh
```

确认后再启用。这会立即补跑一次，并替换同名的纯入库任务。默认不发送日报。若已启用独立晚报任务，请改用[晚报指南里的 QCE 安装命令](../../docs/guides/daily-digest.md#接入晚间导入)，保留 `--digest-label`，不要切换成纯入库。

```sh
bash scripts/qce-incremental/install_launchd.sh --enable
./scripts/macos/status-import.sh
```

每天本机时间 **10:00、22:00** 执行，`RunAtLoad` 登录补查；本机 `man launchd.plist` 明确说明休眠错过的日历事件会在唤醒后合并执行。关机期间依靠下次登录补查，不自动唤醒机器。

`KeepAlive.SuccessfulExit=false` 配合 `ThrottleInterval=300`，非零退出后约五分钟再次补偿；成功后等下个日历。配置/认证持续错误会持续记录，需要修复实际问题。原任务仍在 QCE 运行时不重复提交；已明确失败或取消的任务在后续运行重新创建。恢复旧任务后尚未赶上本次截止时间，返回 75 再补齐一次。

日志沿用 `~/Library/Logs/Trivae/com.trivae.import-once.stdout.log` 与对应 `stderr.log`。错误保留 traceback，不吞掉失败。

移到其他项目目录或更换虚拟环境后，应更新本机 `output_dir` 并重新安装。停用整条流水线沿用 `./scripts/macos/uninstall-import.sh`，不会删除原始 JSON、SQLite 或成功水位。

## WebUI 和运行边界

如果 QCE 自带的计划任务也在导出相同群和时段，确认新任务正常后只保留一套调度。QCE 服务、QQ/NapCat 登录必须可用，无需保持浏览器页面打开。本脚本不负责启动 QCE 或登录 QQ。

## 配置参考

- `groups`：群号和群名。新加入的群可单独设置 `initial_start_time`（Unix 秒），例如沿用该群最后一条已入库消息的时间。该群首次成功后改用其导出水位。
- `initial_lookback_hours: 72`：没有成功水位时的默认首次回溯长度。
- `initial_start_time`：可选的首次 Unix 秒级起点；存在时覆盖首次回溯长度。首次有成功水位后不再使用。
- `overlap_minutes: 30`：重叠扫描边界，降低短暂延迟同步风险。
- `settle_minutes: 15`：本次只导出至当前时间前 15 分钟。
- `wait_for_api_minutes: 10`：休眠后等待连接恢复；认证、HTTP 和业务错误立即报告。
- `task_timeout_minutes: 120`：单次等待异步任务的期限；超时保存 taskId，下次查询原任务。
- `skip_resource_downloads: true`：按本机 QCE 契约跳过附件下载，保留消息结构及资源链接。
- `output_dir`：明确指向项目 raw 目录，不使用 QCE 默认目录。

30 分钟重叠和 15 分钟同步缓冲只覆盖相应边界，不能保证找回很久以后才同步到本机的旧消息；需要时明确扩大回查区间。创建 POST 已被服务接受但响应丢失的极短窗口，客户端尚无 taskId，当前 QCE 没有幂等创建契约，不能承诺服务端恰好一次；已返回 taskId 后会持久化并复用。

测试使用隔离配置、JSON 和 SQLite：

```sh
.venv/bin/pytest -q tests/test_qce_incremental.py tests/test_launchd_import.py
```
