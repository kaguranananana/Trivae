# Trivae 当前状态

> 核验日期：2026-12-29。本文件仅保留当前能力与核心边界；历史变更与评测细节见 [DEVLOG.md](DEVLOG.md)，配置见 [configuration.md](guides/configuration.md)，架构见 [overview.md](architecture/overview.md)。

## 当前能力

- **部署与管理后台**：支持 [Docker Compose 本机启动](../README.md#用-docker-启动)、Web 拖拽导入 QCE JSON 并建 FTS5 索引（向量索引跨进程写锁独立更新）。未设 `TRIVAE_MODELS_CONFIG` 时，用户模型目录与密钥解耦至库同级 `data/models.yaml` 与 `data/.trivae-keys/`（不动 Git 跟踪的 [config/models.yaml](../config/models.yaml)）。后台支持 `/models` 拉取与思考强度同步、草稿连通测试、ChatGPT 订阅账号热切换、Trace 日志导出与 NapCat 群权限/限额/日报优先级配置；接收端与 Web 需同步升级。
- **数据与统一查询**：规范化消息存 SQLite Canonical Store，FTS5 + `sqlite-vec` 提供检索。Web、QQ、CLI 与评测共用统一 Agent Runtime（历史 Router、SoftPlanner、memory 与二次校准已移除），支持默认讨论模式检索（`lexical_search` / `hybrid_search`）、双向回复链补全、无损投影压缩、双层 `TEMP VIEW` 隔离只读 SQL、原生 Markdown 行内 `[mN-K]`/`[sN-K]` 编译校验与空白终态确定性恢复。
- [微信群历史](guides/weflow.md)支持按文件导入 WeFlow ChatLab 0.0.2，离线查找原文，或显式用 `web --weflow` 在原对话页单群提问、追问和查证。专库与 QQ 隔离，仅在合成数据上验证。
- **扩展工具（默认关闭 / 按入口显式开启）**：
  - **联网检索**：配 `TINYFISH_API_KEY` 后开放 `web_search` / `web_fetch`（含 X/Twitter `fxtwitter` 快通道与本地缓存），正文支持 `[wN-K]` 与严格 URL 防幻觉校验。
  - **隔离 Python 分析沙箱（`run_python_analysis`）**：设 `TRIVAE_SANDBOX_ENABLED=true`（支持 `runsc` gVisor）后仅向 Web 与 OneBot 私聊开放，按 `ExecutionScope` 导出只读 SQLite 切片在断网只读容器内执行，输出映射为 `[sN-1]`，不污染 `trivae eval run`。
- **日报与自动化**：前台 `/digests` 支持只读浏览与管理员任务中心（预览/正式发送、断点续跑、偏好编辑与跨群合卡）；分批与综合阶段统一采用纯片段编号引用契约，由主程序绑定原文并确定性跳过仅含旧前情的条目。云端每日 22:00（UTC+8）通过 [trivae-daily-digest.timer](../deploy/systemd/trivae-daily-digest.timer) 发晚报，每 15 分钟通过 [trivae-semantic-update.timer](../deploy/systemd/trivae-semantic-update.timer) 做向量增量更新（03:00 后首轮全检）；本机支持 [QCE 定时导入](guides/qce-auto-import.md) 与 [邮件晚报](guides/daily-digest.md)。
- **正式评测**：Runner 复用应用查询（原生支持 `sandbox_enabled` 与 `--repeat`），Suite 在独立 APFS 工作库运行后自动清理；现行 `evidence-v1` 体系提供四层证据漏斗 / 原子要点核对 / 可选引用忠实度核验（`eval diagnose --check-faithfulness`）、A/B 差异对比与回归门禁（`eval diff`，支持 `json`/`md`/`html` 与 `Pass@k`/`Pass^k`）、盲标人机校准（`eval calibrate`）及公开脱敏合成基准（[evaluation/synthetic/](../evaluation/synthetic/README.md)），详见 [evaluation/overview.md](evaluation/overview.md)。

## 关键边界

- **答案质量边界**：检索受查询范围、分页与上下文预算限制；引用编译校验保证来源归属与 URL 防伪造，但语义支持度仍需按代表性样例评测。
- **部署与输入边界**：Web 面向本机/私有单租户使用，无公网多用户租户隔离；模型调用会向已配置 Provider 发送必要上下文；媒体消息保留结构与来源，不做 OCR 或语音转写。
- **恢复入口**：现行文档索引见 [docs/README.md](README.md)，近期实测与发布记录看 [DEVLOG.md](DEVLOG.md) 顶部。
