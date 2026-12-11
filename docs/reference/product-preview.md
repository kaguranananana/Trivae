# 产品预览的运行条件

README 预览截图于 2026-12-12 使用本机 Chrome 从真实运行的 FastAPI 后端与正式构建的 Vue Web UI 拍摄，走通完整的 SQLite 规范化入库、FTS5 检索、回复链上下文回读、原生 Markdown 行内引用编译、会话持久化、Trace 落库与 `/admin` 管理后台渲染流程。

## 数据与运行边界

- **隔离合成示例语料**：全部群名、成员代号（`Kira` / `Lin` / `Zhou` / `Chen` / `Ming`）与对话内容均为隔离临时目录中的合成中文技术讨论，不触碰任何真实群聊数据库，也不包含真实成员身份、QQ 账号、文件路径或凭据。
- **确定性回答替身**：为了在零隐私风险与无外部付费调用前提下稳定呈现界面布局、行内引用角标、右侧分栏原文高亮与多轮表格排版，拍摄时使用 `ScriptedModel` 驱动真实的 `lexical_search` / `get_message_context` 工具与生产引用编译器。
- **管理后台展示配置**：为避免总览页展示冗长的本地缺失环境变量报错，隔离演示进程注入了仅用于页面状态展示的占位示例邮箱（`team@example.com` / `smtp.example.com`），未触发任何外部邮件或网络请求。
- **不代表模型能力声明**：本组预览仅用于展示 Web UI 交互形态与界面视觉，不用于声明真实模型的准确率、召回率或延迟表现；真实链路评测见[Evaluation 与质量边界](../evaluation/overview.md)。

## 展示画面

- [检索要点与右侧分栏来源回读](../assets/preview-sources.jpg)
- [多轮追问与结构化对照表格](../assets/preview-followup.jpg)
- [统一管理后台（/admin）运行总览](../assets/preview-admin.jpg)
