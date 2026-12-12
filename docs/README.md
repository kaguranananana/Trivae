# Trivae 文档索引

> **真相源原则**：现行代码与测试高于文档；本目录仅保留现行文档。早期归档记录与 Trellis 历史保存在 Git 历史及标签 `archive/pre-trellis-cleanup`。

## 状态与日志（跨会话入口）

| 文档 | 说明 |
| --- | --- |
| [PROJECT_STATUS.md](PROJECT_STATUS.md) | 当前已验证能力、关键限制与状态摘要（跨会话第一入口） |
| [DEVLOG.md](DEVLOG.md) | 2026-11 起的开发增量日志（按时间倒序，最新在顶部） |

## 现行使用与运维指南（`guides/`）

| 文档 | 适合什么时候阅读 |
| --- | --- |
| [Docker 与首次使用向导](../README.md#用-docker-启动) | 本机启动、配置模型、拖拽导入与追加记录 |
| [本地安装与使用](guides/getting-started.md) | 首次安装、导入 QQChatExporter JSON、构建索引、启动 Web / CLI |
| [配置、索引与故障定位](guides/configuration.md) | 调整模型 profile、OAuth、运行预算与排障 |
| [Mac 云端入口与工具失败巡检](guides/cloud-access.md) | 打开、退出、停用专用入口与检查新增工具失败 |
| [QCE 本地增量导入与 macOS 调度](guides/qce-auto-import.md) | 配置本机 QCE 增量导出、去重入库与 launchd 定时任务 |
| [群聊邮件晚报](guides/daily-digest.md) | 生成群聊晚报样稿、配置 SMTP / 隧道代理与补发恢复 |

## 系统架构与子系统设计（`architecture/`）

| 文档 | 说明 |
| --- | --- |
| [系统架构总览](architecture/overview.md) | Canonical Store、检索工具矩阵、Router / Planner / Runtime、Calibration、Evidence 与 Trace |
| [Semantic 增量索引](architecture/semantic-incremental-index.md) | 位置变更追踪、安全重切段、精确向量复用与事务发布机制 |

## 评测体系（`evaluation/`）

| 文档 | 说明 |
| --- | --- |
| [Evaluation 与质量边界](evaluation/overview.md) | 生产链路评测原则、质量轴、APFS 工作库生命周期与本地验证命令 |
| [Eval rubric v3](evaluation/rubric-v3.md) | 现行离线 Judge 三正交维度、输入富化、分级复核与换位盲比标准 |

## 参考与声明（`reference/`）

| 文档 | 说明 |
| --- | --- |
| [产品预览的运行条件](reference/product-preview.md) | 根目录 README 截图的真实运行输入与隐私边界 |
| [第三方来源与许可证](reference/third-party-notices.md) | 参考来源与第三方许可声明 |
