# Trivae 文档索引

> **真相源原则**：现行代码与测试高于文档；文档仅分为**现行文档**与**历史归档**两类。`archive/` 中的内容只用于溯源，不代表当前默认配置、现行实现或待办事项。

## 状态与日志（跨会话入口）

| 文档 | 说明 |
| --- | --- |
| [PROJECT_STATUS.md](PROJECT_STATUS.md) | 当前已验证能力、关键限制与状态摘要（跨会话第一入口） |
| [DEVLOG.md](DEVLOG.md) | 2026-11 起的开发增量日志（按时间倒序，最新在顶部） |

## 现行使用与运维指南（`guides/`）

| 文档 | 适合什么时候阅读 |
| --- | --- |
| [本地安装与使用](guides/getting-started.md) | 首次安装、导入 QQChatExporter JSON、构建索引、启动 Web / CLI |
| [配置、索引与故障定位](guides/configuration.md) | 调整模型 profile、OAuth、运行预算、Jev 开关与排障 |
| [QCE 本地增量导入与 macOS 调度](guides/qce-auto-import.md) | 配置本机 QCE 增量导出、去重入库与 launchd 定时任务 |
| [群聊邮件晚报](guides/daily-digest.md) | 生成群聊晚报样稿、配置 SMTP / 隧道代理与补发恢复 |

## 系统架构与子系统设计（`architecture/`）

| 文档 | 说明 |
| --- | --- |
| [系统架构总览](architecture/overview.md) | Canonical Store、检索工具矩阵、Router / Planner / Runtime、Evidence 与 Trace |
| [Semantic 增量索引](architecture/semantic-incremental-index.md) | 位置变更追踪、安全重切段、精确向量复用与事务发布机制 |

## 评测体系（`evaluation/`）

| 文档 | 说明 |
| --- | --- |
| [Evaluation 与质量边界](evaluation/overview.md) | 生产链路评测原则、质量轴、APFS 工作库生命周期与本地验证命令 |
| [长期评测与 LangSmith](evaluation/langsmith-and-suites.md) | 冻结真实快照、生成候选题、维护 Suite 与按需同步 LangSmith |
| [Eval rubric v3](evaluation/rubric-v3.md) | 现行离线 Judge 三正交维度、输入富化、分级复核与换位盲比标准 |

## 参考与声明（`reference/`）

| 文档 | 说明 |
| --- | --- |
| [产品预览的运行条件](reference/product-preview.md) | 根目录 README 截图的真实运行输入与隐私边界 |
| [第三方来源与许可证](reference/third-party-notices.md) | 参考来源与第三方许可声明 |

## 历史归档（`archive/`，默认不作为现行依据）

- [2026-10 开发增量日志归档](archive/devlog-2026-10.md)
- [Eval v1 基线冻结记录（2026-10-28）](archive/eval-v1.md)
- [Eval rubric v2 / v2.1（历史冻结标准）](archive/eval-rubric-v2.md)
- [2026-10-23 修复清单快照](archive/2026-10-23-repair-plan.md)
- [2026-10-23 Failure Case 审计快照](archive/2026-10-23-failure-audit.md)
- [2026-10-23 Failure Case 修复验收](archive/2026-10-23-failure-repair.md)
- [2026-10-23 前端体验审查与修复记录](archive/2026-10-23-frontend-review.md)
- [2026-10-29 Eval v1 运行失败排查](archive/2026-10-29-eval-runtime-failures.md)
- 更早期的 Trellis 规范与任务归档保存在 Git 标签 `archive/pre-trellis-cleanup`。
