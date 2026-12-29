# 系统架构

Trivae 将群聊历史的导入、检索、Agent 调查和证据回溯接成同一条处理链路。SQLite Canonical Store 保存规范化消息与来源；索引提供查找能力；Agent 使用有界工具获取事实；Finalizer 将答案与可验证来源绑定后，由 Application 提交会话。

本文描述当前实现。运行配置见 [配置指南](../guides/configuration.md)，质量验证与实验边界见 [Evaluation](../evaluation/overview.md)。

## 从数据到回答

```mermaid
flowchart TB
    Export[QQ 聊天导出 JSON] --> Import[解析与规范化导入]
    Import --> Canonical[(SQLite Canonical Store)]
    Canonical --> Index[FTS5 / sqlite-vec 派生索引]

    Web[Web UI / HTTP API] --> App[TrivaeApplication]
    CLI[CLI] --> App
    Eval[EvaluationRunner] -->|复用 query| App
    App --> Query[QueryOrchestrator]
    Query -->|直接进入| Runtime[统一 Agent Runtime]
    Runtime -->|工具调用| Tools[检索与查询工具]
    Tools --> Canonical
    Tools --> Index
    Query -->|校验 Runtime 最终候选| Evidence[Evidence / Citation Finalizer]
    Evidence --> Artifact[AnswerArtifact]
    Artifact -->|Application 原子提交| Conversation[(Conversation Store)]
    App -->|回答与过程事件| Client[客户端展示]
    App -.-> Trace[Trace：阶段、工具、来源与失败事实]
    Query -.-> Trace
    Tools -.-> Trace
    Trace -.-> Eval
```

图中的实线表示调用或数据流，虚线表示观测与评测读取。查询编排器直接进入统一 Agent Runtime，Evaluation 从 Application 发起生产查询，不另建一套用于跑分的 Agent。

## 统一应用边界

[application.py](../../src/trivae/bootstrap/application.py) 是组合与应用入口，负责实例装配、会话读取、可信数据范围、查询生命周期、Trace 和结果提交。Web、CLI 和 Evaluation 通过这层调用业务能力。

查询沿以下顺序运行：

1. Application 读取持久化会话历史，构造本轮 QueryRequest 和 ExecutionScope。
2. QueryOrchestrator 直接调用统一 Runtime，消费上下文并通过注册工具调查问题。
3. Finalizer 解析最终候选，验证来源与引用，生成 `AnswerArtifact`。
4. Application 将用户消息、助手 Artifact 和过程投影一并提交到 Conversation Store。

会话历史由 Trivae 持有。事务失败会回滚用户与助手消息；Runtime 失败或取消不会提交一个“已完成”的助手答案。相关边界见 [conversation.py 测试](../../tests/test_conversation.py) 和 [查询执行测试](../../tests/test_query_execution_core.py)。

## 数据治理与索引生命周期

导入器将来源差异收敛到统一数据模型：Source、ChatSession、UserIdentity、Membership、Message 和 ImportBatch。共享导入管线按文件事务写入；记录级问题保留错误位置和统计，重复消息保留来源出现记录，内容冲突单独记录。

Canonical Store 是事实来源。FTS5 和 sqlite-vec 是可重建的派生索引，不能替代原始消息。语义检索先取向量候选，再从 Canonical Store 恢复消息范围；最终引用使用真实消息，而非仅引用向量块摘要。

语义索引记录模型、维度、切块配置及 Canonical 数据状态。缺失、构建中、失败或过期状态会显式报告；语义检索不会静默切换成词法检索。增量构建使用消息位置日志、受影响范围重切、精确输入复用和事务发布，细节见 [语义增量索引](semantic-incremental-index.md)。

当前导入接入面向已支持的 QQ 导出格式；不同导出来源进入统一模型，不代表已经支持任意聊天平台。定时增量导入见 [QCE 自动导入](../guides/qce-auto-import.md)。

## 让检索方式服从问题

群聊里，资源名、短句、概念讨论和统计问题需要不同的查询方式。Runtime 根据问题选择或组合下列工具：

| 工具 | 适合的问题 | 实现边界 |
| --- | --- | --- |
| `lexical_search` | 精确名称、链接、术语和原话 | FTS5 词法检索，默认开启讨论模式及 `detail="index"` 预览 |
| `hybrid_search` | 主题讨论、观点总结、口语或模糊回忆 | 单次工具调用内并行结合 FTS5 与 Dense 向量并以 RRF 融合排序，语义不可用时自动降级为词法；默认 `detail="index"` |
| `get_recent_messages` | 指定时间段浏览、近期主题发现 | 有界分页，显式返回时间锚点与覆盖情况 |
| `get_message_context` | 回看回复、后续反馈、讨论来龙去脉与长消息分页 | 围绕消息锚点读取有界上下文、直接回复（`include_replies`）或长正文分页 |
| `find_members` | 人物身份与同名消歧 | 从规范化成员记录查找身份 |
| `get_schema` | 了解可查询的结构化字段 | 返回公开的 SQLite Schema |
| `execute_sql` | 计数、排名、聚合和结构化筛选 | 范围内的有界只读 SQL |

默认 Agent 工具面暴露表中七个正交工具；注册表另保留 `semantic_search`（供 CLI 与评测消融显式指定）、`web_search`/`web_fetch`（联网开关启用时开放）、`run_python_analysis`（配置 `TRIVAE_SANDBOX_ENABLED=true` 且具备 `execute_sql` 权限时开放，在断网只读 Docker / gVisor 容器内对按 `ExecutionScope` 导出的临时只读 SQLite 切片运行短 Python 脚本做批量提取、清洗与统计，产出 `[sN-1]` 结构化句柄）及历史名称 `search_messages`。

**按时间查话题**。搜索和 `get_recent_messages` 的 SDK 接口接受 `calendar`，可选 `today`、`yesterday`、`this_week`、`last_week`。同一次提问固定北京时间，周一为一周起点，今天和本周只读到提问时刻。系统把日期转成左闭右开的毫秒区间，再检查访问范围。该选项与显式时间戳、`time_range`、分页游标互斥。续页沿用返回的游标。滚动时段如“最近 24 小时”仍以所选范围内的归档最新消息为锚点。

同一轮的检索、作答和空答恢复共用 `RuntimeContext.query_time`。运行时在模型输入的动态部分给出北京时间，固定的系统指令和保存的用户问题保持不变。评测可传带时区的 `evaluation_time`。这个时钟帮助模型解释相对日期，消息可见性仍由 `ExecutionScope` 决定。历史查询需同时设置截止范围。用户问当前有效安排或比较多次活动时，模型应区分发言日期、事件日期与生效条件，分别引用原文。

短问题分成两到三个明确问句时，运行时可提示模型按问句分别检索，保留后续补查机会。询问直接回复时，应以实际的回复内容为依据，回复计数不能代替原文。模型输入末尾的提示仅供本次调用使用。需要重述原问题时使用用户角色，避免把用户文本变成系统指令。长于 512 个字符的问题不做重述。

[日历条件](../../src/trivae/query/runtime/day_bounds.py)只从本轮已完整展示的普通消息提取中文月日条件，如“九月一日之前”和“9月1日起”。按北京时间比较日期，“之前”不含当天，“起”包含当天。未写年份时，仅在发言年和提问年相同、无其他年份提示且同年解释与发言日相距不超过 182 天时给出同年假设。日期含截止、持续时长等区间提示时跳过自动比较。到达起点本身不能证明目前仍然有效。单词补读线索中的独立日期可以标明先后，本身不决定哪条规则有效。不会依据日期自动剔除消息、补写答案或添加引用。具体时分、相对日期和复杂例外仍需结合原文判断。

**读懂对话**。SDK 的 `lexical_search` 和 `hybrid_search` 默认开启讨论模式，旧名 `search_messages` 默认关闭。讨论模式下省略两侧窗口会读取前后各 8 条上下文并压缩预览。显式指定窗口时，未指定的一侧按零处理。在词法检索里传入 `discussion=false` 并省略窗口可以只取字面命中。发言人和消息类型只筛选命中，其他人的回答可以作为上下文。每条消息独立引用。

讨论模式在用户问题中识别与搜索词相符、相邻的名称和点分版本号。同轮里，使用相同工具且字面词 `keyword` 以外参数一致的讨论请求共享已搜词。混合检索还要匹配相同的语义问题 `query`。每个请求最多补三个字面词，沿用原群、时间、发言人和消息类型限制。各路独立匹配，轮流按排名取消息，去重后共用一个命中上限。模型可通过 `search_keywords` 查看实际搜索词。混合检索只扩展字面一路。关闭讨论模式后，原精确匹配和多词 AND 规则不变。

默认讨论模式且省略上下文窗口时，另有两种检索线索。它们都沿用原查询的群、时间、发言人和消息类型限制。

- 如果问题中有带引号的名称，另一个问句明确提到其他词，模型却把它们拼成一个同句条件，系统可分开查名称和另一组词。原条件保留，另一组词内部仍按 AND 查找，实际各路见 `search_keywords`。
- 多词 AND 零命中且没有已有备选词时，系统复用最多六个独立词的范围内计数。有词缺失时，只有唯一命中词恰好是用户问题中唯一带引号的名称或独立标识符，系统才补读。各词分别都能命中时，至少三个词中恰有一个词只匹配一条消息才可补读该词。若已知名称本身缺失，则保留原查询的零命中。词须至少两个字符且含文字，命中数不超过用户上限和自动上下文上限两者中的较小值。此时 `discussion_fallback` 标明补读词，`zero_hit_term_counts` 仍描述原条件，`total_hits` 统计实际返回的检索集合。单词命中只提供候选线索，不能据此认定整组词同时出现。

启用上下文的搜索先补读一跳明确回复和上游原消息，不受相隔多少条消息的影响。普通命中按所在群的消息顺序批量补读前后文，排除撤回、系统消息和没有附言的空转发预览。搜索始终遵守群和时间范围，转发子消息的上下文限制在原容器内。相邻只说明顺序，是否在谈同一件事要看具体内容。长线程或省略的原文可用 `get_message_context` 继续查。模型只传 `source_id` 或 `message_id` 之一。两者都能解析本次已展示的消息编号，后者还接受原始消息 ID。无效编号返回参数错误，不按原始 ID 继续查库。

**检索与展示容量**。`limit` 控制命中数，命中加上下文受可信范围 `max_results` 限制。普通消息每个方向最多批读 5,000 个候选位置，按命中数均分。逐条读取的转发窗口和语义范围最多使用 20 个锚点，语义还受独立的展开容量限制，先给每个命中段保留一条不同的原文，余量按字面匹配和检索排名分配。批量读取和模型压缩都优先保留命中、明确的回复关系，再从每个普通命中附近逐层向外保留，最终按时间展示。普通邻居不会挤短原本放得下的命中和明确回复。命中本身是回复时，优先保留它所回答的原文。模型能查看总命中数 `total_hits`、返回命中数 `returned_hits`、实际展示消息数 `shown_messages`（跨调用有复用时附带 `new_messages` 与 `reused_messages`）以及 `model_projection` 中的命中与上下文省略数；多词 `AND` 词法检索返回 0 命中时，附带同范围内前 6 个独立分词的 `zero_hit_term_counts`。同轮全部是搜索或时间浏览时，剩余证据预算由本轮尚未执行的查询均分。边界案例见[讨论检索测试](../../tests/test_discussion_retrieval.py)。

若压缩上下文和预览后仍放不下所有命中，使用默认紧凑上下文的讨论索引先保留未展示过的内容。跨月时按会话和发言月份轮流取样，每组先保留检索排名第一的命中，再优先保留可见文字较多的预览。最终仍按原时间线展示，不重编号，省略的消息不能被本次结果引用。月份只表示发言时间，完整事件和数额仍需从原文核对。

这里的多路检索仍由 Agent 自主选择与组合；`hybrid_search` 是 Agent 可按需调用的单步词法+向量 RRF 工具，而不是替代 Agent 循环的固定流水线。SQL 的访问范围在模型生成语句之外执行约束，结果行数也由宿主限制，模型无需通过自行添加 `LIMIT` 才获得边界。相关实现见 [capabilities](../../src/trivae/capabilities) 与 [结构化读取测试](../../tests/test_structured_retrieval.py)。

## 统一编排器与 Agent Runtime

`TrivaeApplication.query` 调用 `QueryOrchestrator.run`，直接进入统一 Agent Runtime（历史上的前置 Router、SoftPlanner 与二次校准均已移除），工具循环结束后执行严格终态校验。

Runtime 基于 OpenAI Agents SDK 承载单 Agent 工具循环。Trivae 持有上下文、工具适配、结果预算、取消、事件和最终合成边界。同一模型回合的多个工具调用计一轮；达到工具轮预算或共享证据池剩余空间低于安全阈值时，已发出的调用仍完成，之后切入无工具的最终合成。两种模型协议共用静态 `SYSTEM_PROMPT`，通过 `call_model_input_filter` 将预算与收尾提示临时放在本次输入末尾。Chat Completions 使用 system 消息，收尾时保留工具定义，由运行时钩子拦截违规调用。`chatgpt-plan` 使用 developer 消息，收尾时仍清空工具列表。前缀一致有利于缓存，实际命中量以提供方返回的 usage 为准。SDK 的绝对回合上限是独立失败边界。默认值和覆盖方式见 [配置指南](../guides/configuration.md#配置加载与模型profile)。流式客户端看到的是项目事件投影。

预算同时约束单次工具结果和本轮累计证据内容。投影层将消息结果渲染为按会话和北京时间日期分组的紧凑时间线聊天记录（`transcript`，同分组同分钟内后续行以 `:SS` 无损省略重复 `HH:MM`），支持渐进式披露（`detail="index"` / `detail="full"`）与同一次查询内跨工具调用去重（`same_as`），并在预算裁剪时优先保留命中、直接回复与上游被回复原消息；截断与省略会作为事实记录；共享预算接近耗尽时，Runtime 返回显式的预算停止结果并阻止超预算投影。模型可能因此看不到更多命中，有界输出也不能保证全量检索或充分回答。

工具结果按实际发送的紧凑 JSON 计算 UTF-8 字节数，每 3 字节估算一个 Token，向上取整，包含计量字段本身。这是本地预算单位，不能替代模型分词或计费统计。消息编号、时间与正文直接来自本次工具的有界记录。投影复用已排好序的消息行，只在调整预览时重算正文。重复的游标与计数在 `data` 中提供，显示和省略数见 `model_projection`，宿主保留完整工具记录。

`same_as` 仅指向此前可见的原文编号。复用要求消息身份、作者、转发和回复信息一致，同一分页起点的已展示正文覆盖当前预览，且引用表示更短。索引不能替代完整格式，显式回读锚点始终展示正文。新编号仍可引用。预算与可见性回归见[投影测试](../../tests/test_tool_result_budget.py)和[运行时测试](../../tests/test_runtime_budget_reliability.py)。

实现与回归入口：[orchestrator.py](../../src/trivae/query/orchestrator.py)、[openai_adapter.py](../../src/trivae/query/runtime/openai_adapter.py)、[runtime_hooks.py](../../src/trivae/query/runtime/runtime_hooks.py)、[empty_recovery.py](../../src/trivae/query/runtime/empty_recovery.py)、[sqlite_window_read.py](../../src/trivae/data/storage/sqlite_window_read.py)、[查询编排与工具轮回归](../../tests/test_query_execution_core.py)。

讨论模式的默认索引保留命中、直接回复、被回复的原消息、带网址的消息、命中前后两条及这些参与者在窗口内的其他发言。其余普通邻居仅从索引收起，计入 `filtered_neighbors` 和上下文省略数。显式指定窗口或 `detail="full"` 可跳过这一步，仍受预算限制。相邻不同人的发言不一定相关，隔开较远又没有回复关系的补充也可能漏掉。

先给消息预览分配空间。随后用不超过本次预算的八分之一为可见消息提供按来源编号去重的 `resources` 网址索引，索引未列全时尽量标记 `resource_index_truncated`。剩余空间优先用于展开命中、直接回复、上游原消息和含网址的正文，多篇长文无法同时读完时，按排名逐篇用足余量，单条最多 8,000 字符。更长的正文按 `next_offset` 回读。

## 证据、引用与提交

AnswerArtifact 将正文块、结论对应的 Evidence、Citation Binding 和局限放在同一份结构化结果中。消息来源包含可复核的会话、作者、时间和摘录；SQL 等结果使用结构化来源及查询范围快照。

来源必须能解析到本轮实际获取的工具结果，并满足 ExecutionScope。显示元数据由可信记录补齐，不能由模型随意声明；旧轮次证据不能直接冒充本轮新来源。语义来源还区分 `supports`、`contradicts` 和 `context`，帮助表达证据与结论的关系。

SDK 记录在预算裁剪后实际交给模型的消息编号。引用与回读共用这份可见范围。未展示的消息仍由宿主保存，猜测编号不能将其用作来源。编号按原始记录位置直接解析，裁剪后不重排。方括号内的 `[m1-1 … m1-50]` 仅表示显式列出的两个编号，逐个校验，不推断中间消息。

行内引用编译后，系统从正文引用过的讨论消息快照中提取原网址，去重后附在对应段落内，并保留同一个来源编号。长度限制和网址过滤仍生效。未被引用的邻居不会自动变成正文链接。网址归属可查，链接是否可用、分享者是否为作者、作品是否切题仍需看原文。

当前 Finalizer 先进行严格验证。局部字段或引用错误可按已有合同确定性移除、规范化，并输出 `degraded` 状态与诊断；有效正文可能被保留。来源归属、访问范围、消息身份、可信时间或覆盖事实冲突仍会阻止交付。这意味着**有回答不等于所有结论都通过证据验证**，也不意味着程序已经证明自然语言推断必然正确。

检索覆盖与结论充分性同样分开：某条结论有充分证据，不代表已完整浏览全库；部分检索无命中，也不能直接变成“从未有人讨论”。当前零结果答案需要完整且为空的可信检索事实。明确时间窗的最近消息检索完整返回 0 条时，允许附带全表单行统计，或过滤后计数为 0、极值为空的统计。Host 使用 SQLGlot 检查查询结构，混合消息列、分组、窗口函数、过滤后正计数或无法识别的统计行仍视为事实。SQL 单独不能证明空结果。严格校验失败时，空结果和证据不足两种声明都不能恢复为普通断言。相关合同见 [evidence/](../../src/trivae/query/evidence/__init__.py) 与 [Evidence 测试](../../tests/test_evidence.py)。

## Trace 与质量诊断

混合检索在 `retrieval.search.completed` 的 `stage_timings_ms` 记录分段耗时，单位为毫秒。顶层 `prepare`、`parallel`、`fusion`、可选的 `context`、`coverage` 是连续的墙钟时间。`lexical` 细分计数、排名与原文回读、上下文及转发缺口。`semantic` 细分新鲜度、嵌入、向量查询、原文恢复、重排、上下文及转发缺口。两路的 `total` 可以重叠，端到端看 `latency_ms`。语义降级保留该工作线程的总耗时和既有错误标记。计时不进入模型输入。

邻居先按距离和命中次序选定去重 ID，再由候选驱动主键回读，保留原有范围复核。转发缺口按 Canonical 版本、外层群及半开时间窗共用清单。每个读仓库最多保留全库和最近完成的受限范围各一份。按版本和范围合并进行中的扫描，范围不同的扫描可以并行。

Trace 使用 Trivae 自有的规范化事件，记录 Runtime、工具、检索、Finalizer 和会话提交。事件保留顺序、操作因果关系、错误归属及可用的耗时与 Usage；读取投影从事件历史推导终态，而非只相信一个成功标志。

Normal 和 Debug 使用不同采集策略；Debug 可以包含模型可见输入与证据细节，导出前应按实际数据检查。SDK 自带外部 tracing 在当前 Runtime 中显式关闭，但模型调用本身仍会把必要的问题、上下文和工具结果发送给所配置的 Provider。数据本地存储不等于离线推理。

Trace 的完整性、请求耗时、Token 与工具次数用于定位工程问题；回答质量由独立 Review 判断。测试和具体方法见 [Evaluation](../evaluation/overview.md)。

## 已实现与待验证的边界

当前源码包含 Web UI、CLI、多轮会话、真实 Provider 工具调用、数据导入、三类查询能力、证据检查、Trace 和生产链路评测。仓库测试验证了这些组件的确定性合同，已有真实运行也覆盖导入、索引和部分查询场景。

上述事实不构成全场景答案准确率、稳定性能或生产部署承诺。检索是否覆盖目标语料、渐进式上下文策略及提示词改动能否发布，都需要在固定数据与配置下分别评测。长期质量阈值、广泛人工标注与跨环境性能仍需更多证据。
