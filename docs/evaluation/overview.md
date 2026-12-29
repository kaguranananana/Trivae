# Evaluation 与质量边界

Trivae 的评测用于回答两个不同的问题：系统有没有按合同完成一次查询，以及答案是否真正找到并正确使用了相关证据。前者依赖确定性检查和 Trace，后者需要面向具体问题的参考证据与质量评审。

自动化测试通过数量、Runtime 的 `completed` 状态、Token 减少或调用次数减少，都不能直接当作答案准确率。

## 复用生产查询链路

[EvaluationRunner](../../src/trivae/evaluation/runner.py) 通过 `TrivaeApplication.query()` 执行 Case，读取同一条链路的答案与 Trace，再保存运行和检查结果。Runner 不持有另一套 Router、Runtime 或检索实例。

| 对象 | 固定什么 | 为什么需要 |
| --- | --- | --- |
| Dataset Snapshot | 数据与索引状态身份 | 避免数据变化被误认成实现收益 |
| Case Bundle | 问题、访问范围、参考 Finding、来源和评审策略 | 让预期结果与证据边界可以核对 |
| Controlled Variant | 模型、Prompt、工具、预算及执行覆盖条件 | 明确 Baseline 与 Candidate 的变化 |
| Versioned Suite | 指定版本的 Case 集合 | 保留回归历史，避免静默替换题目 |
| Evaluation Run / Result | 执行事实、检查与答案引用 | 保留成功和失败，而不只收集好结果 |
| Review / Paired Comparison | 质量轴、盲测分组和裁决 | 将答案质量与运行成本分开判断 |

Snapshot 不匹配时 Runner 会拒绝执行，而不会自动把旧 Case 绑定到新数据。异常运行先保存诊断，再向调用方重新暴露异常，不能被记录成成功答案。

## 先查工程合同，再评答案

确定性检查覆盖数据快照、范围、引用来源、时间边界、局限传播及结果状态等事实。Trace 则提供路由、计划、工具序列、检索覆盖、Finalizer 状态和可用的 Usage，用于定位问题发生在哪一层。

Finalizer 可能保留正文并移除局部无效引用，形成可交付的 `degraded` Artifact。Evaluation 将这种状态单独记录，不会把它标成证据全部通过。Runtime 完成后也可能因最终答案校验失败而没有正式 Query 答案；评测必须以整条生产链路的结果为准。

当前共享的质量轴见 [contracts.py](../../src/trivae/evaluation/contracts.py)：

| 质量轴 | 关注点 |
| --- | --- |
| `retrieval_recall` | 目标消息是否被实际召回并送达模型 |
| `evidence_coverage` | 关键结论需要的证据是否覆盖 |
| `citation_validity` | 引用能否回到真实、正确的来源 |
| `claim_evidence_entailment` | 引用内容是否支持结论 |
| `enumeration_completeness` | 列表是否遗漏题目要求的项目 |
| `overclaim_unsupported_inference` | 是否把提及升级为推荐、意愿升级为实际使用等 |
| `user_facing_readability` | 最终回答是否清楚、可用 |

这些维度不会被自动压成一个“准确率”。默认尚未评审的质量轴保留 `not_reviewed`；离线辅助裁判（如 `eval diagnose` 的原子要点核对）只产出待复核诊断，不能凭空生成已验证结论。

## Reference 的完整度决定结论强度

Reference 按具体 Finding 保存证据、标注方法、Snapshot、Scope 和完整度：

- `exhaustive`：在声明的范围内完成了穷尽标注，可据此检查完整集合。
- `partial`：已知部分相关证据，可检查这些目标是否被找到，不能据此声称全库召回率。
- `unknown`：完整度未知，需要保留不确定性。

部分标注之外的检索结果不自动是假阳性，未列入 Reference 也不自动意味着不存在。机器辅助标注必须保留 provisional 身份，不能当作新增人工 Ground Truth。私有语料上的结果还受数据可获取性限制：克隆仓库不能完整复现未公开语料的质量实验。

## 对照实验与复现边界

比较前先固定 Case、Snapshot、Scope、历史时钟（`as_of`）和非实验条件，声明 Candidate 相对 Baseline 的差异。Paired Comparison 验证配对条件并随机化 A/B 身份；质量评审与运行成本比较分开；Dev 调优与 Holdout 终检严格隔离。

工程合同有离线回归覆盖，包括生产链路共用 Runtime、快照漂移拒绝、历史时间防剧透截止校验、配对身份保存、异常持久化、降级答案不被误判为 grounded pass，以及四层证据漏斗与裁判缓存契约。入口见 [评测测试](../../tests/test_evaluation.py)、[证据诊断测试](../../tests/test_eval_evidence.py) 和 [查询执行核心测试](../../tests/test_query_execution_core.py)。

- 现行完整闭环包含：**隔离执行**（`eval run`，原生支持 `sandbox_enabled` 与 `--repeat N`）→ **四层漏斗与双轴诊断**（`eval diagnose`，支持 Recall 原子要点核对 + 可选 `--check-faithfulness` Precision 引用忠实度核验 + `--agent-rates-cny`/`--judge-rates-cny` 异构模型定价）→ **自动化 A/B 对照与回归门禁**（`eval diff`，支持可比性校验、按 `suite_tags` 分桶、`Pass@k`/`Pass^k` 稳定性与 `json`/`md`/`html` 单文件报告）→ **裁判人机盲标校准**（`eval calibrate export|score`，计算 Exact Agreement、Cohen's Kappa、线性加权 Kappa 与宽严偏差）。
- 公开脱敏基准见 [evaluation/synthetic/README.md](../../evaluation/synthetic/README.md)（零隐私 6 维度合成语料，支持零 API Key 确定性全链路演示与真实模型端到端运行）。

## 当前可以公开说明的结论

当前已实现并经过确定性测试的能力包括：版本化 Case / Suite、Snapshot 校验、Controlled Variant（含 `sandbox_enabled`）、生产链路 Runner、APFS 隔离工作库、独立 Evaluation Store、工程确定性检查、`eval diagnose`（`evidence-v1` 四层消息路径归因 + 缓存化原子要点核对 + 可选引用忠实度核验 + 数字复查线索）、`eval diff`（A/B 对比、回归门禁与 HTML/Markdown 报告）与 `eval calibrate`（盲标导出与 Cohen's Kappa 校准）。

当前可确认的质量边界是：缺少广泛人工裁决的代表性 Benchmark 与穷尽 Reference；检索和工具结果受范围及预算限制，不能保证全库覆盖；模型辅助 Review 仍是 provisional。预算耗尽会以明确的预算停止结果记录，可能使模型看不到更多证据；当前 Runtime 不把它当作“已完整检索”。网络、协议、额度错误与答案质量问题应分别归因，不能混入同一个“准确率”分母。本文不发布跨模型排名、总体回答准确率或稳定提速数字。

## 历史评测踩坑与重构背景

早期 `eval@v1` / `eval@v2` 及配套的开放式多维打分流水线（`eval-rubric-v1`/`v2`/`v3` 与 `eval-pairwise-v1`）已彻底下线并归档于 Git 历史，重构为现行 `evidence-v1` + `bench-v3` 体系，主要源于以下实际踩坑：

1. **题集与参考事实设计粗糙**：旧题集中存在开放宽泛题、时点边界不严及参考证据未按原子事实分组的问题，难以稳定区分模型回答差异究竟是真遗漏还是口径分歧。
2. **抽象维度打分易过载与塌缩**：`eval-rubric-v2` 阶段 91.5% 的诊断挤在 `answer_reliability` 上、分数塌缩在 2/3 分且频繁出现 `(4, 2)` 跨轴割裂；即使拆成 `eval-rubric-v3` 三维 0–4 分，主观整段打分对真实系统改进依然分辨率低、波动大且难以直接映射到具体代码根因。
3. **重语义打分、缺客观路径漏斗**：旧流水线输入体量庞大（单题 10 万+ 字符原文时间线）且只看最终答案质量，无法在代码层客观回答“某条关键聊天记录到底是在**检索未召回**、**预算投影被裁**、**仅展示了截断预览**还是**模型看见全文却漏写**哪一层丢的”。
4. **重构方向**：现行 `evidence-v1`（[diagnosis.py](../../src/trivae/evaluation/diagnosis.py) + [finding_judge.py](../../src/trivae/evaluation/finding_judge.py)）改为先用**零模型调用的确定性四层证据漏斗**（`returned → visible → full → cited`）精确归因每一组参考事实的流失环节，再对原子级要点做带缓存与行号回填校验的逐条核对，并配合 `as_of` 历史防剧透与 Dev/Holdout 隔离直接驱动底层根因迭代。

## 本地验证入口

安装开发依赖后，可先运行不需要真实模型请求的检查：

```bash
# 检查仓库自带的版本化 Case 合同。
uv run trivae eval cases validate evaluation/cases

# 验证评测、证据诊断、共享执行链路和证据合同。
uv run pytest tests/test_evaluation.py tests/test_eval_evidence.py tests/test_query_execution_core.py tests/test_evidence.py

# 查看生产链路评测与诊断命令参数。
uv run trivae eval run --help
uv run trivae eval diagnose --help
```

真实模型评测需要准备自己的合法数据、匹配该数据的 Snapshot / Case / Suite，以及与当前运行配置一致的 Variant。仓库中的设计 Seed 或历史 Variant 不能直接作为任意新数据的质量基准。`eval run` 会调用所配置的 Provider，模型请求的额度和费用按实际 Provider 处理。

正式实验应直接把 master freeze 交给统一入口；入口先核验 freeze、Canonical/词法/语义版本，再在 freeze 同卷创建独立 APFS 写时复制工作库。macOS `clonefile` 不可用时会失败，不会悄悄复制整份数据库。Canonical Store 和语义索引 Store 会切换 WAL 并初始化 schema；Conversation、Trace 与 Evaluation Store 也会写入 schema，因此实验之间不能共享一个 Application 数据库。`create_application` 会拒绝直接打开 manifest 标记为 master 的 Canonical 或 semantic 文件。

## 当前默认评测与调用通道

- 现阶段本机评测与网页端默认问答优先使用 `data/models.yaml` 中配置的智谱 Coding Plan 模型 **`glm-5.4`**（`https://open.bigmodel.cn/api/coding/paas/v4`，**不消耗**本地付费官方 DeepSeek API Key）；`defaults.web`、`defaults.query` 与 `evaluation.agent` 均已指向 `glm-5.4`。
- 备用通道：云端 `/opt/trivae/data/models.yaml` 中配置的免费第三方中转站模型 `deepseek-v4.1-flash`（`https://api.megaseek.dev/v1`），Free 档配额为 **Context `200K`**、速率限制 **`10 requests / min`**、最大并发 **`3`**；若改走中转站批量跑多题评测应严格串行并预留退避间隔。

```bash
uv run trivae eval run --suite evaluation/suites/my-suite.json \
  --cases-dir evaluation/cases/my-suite \
  --variant evaluation/variants/my-variant.json \
  --freeze-manifest data/evaluation/frozen-my-data/freeze.json \
  --record-dir data/evaluation/my-experiment --judge-version none
```

`evaluation.sqlite3` 默认保存在实验记录目录，也可通过 `--evaluation-database` 指定独立的持久路径。Runner 逐步写入 Run/Result；关闭 Application 前把 Run 与完整 Trace 投影原子写入记录目录，成功后自动删除临时 Canonical/semantic 工作库及其中的 Conversation、Trace 数据和辅助存储。正常结束与已持久化的失败都会清理；中断或结果落盘失败会保留带 lease 的恢复副本，默认 7 天后过期。`--keep-workspace` 可为调试或需要后续从 SQLite 回读 Trace 的工具保留工作库，`trivae eval cleanup-workspaces --manifest <freeze.json>` 可查看并回收已过期副本。并发运行会各自获得独立目录和数据库。

需要在代码里编排自定义实验时，使用 `trivae.evaluation.workspace.EvaluationWorkspace`；在 Run、Result、Trace、评分和实验记录均已持久化之后调用 `mark_results_persisted()`。不要让 `create_application` 指向 master freeze，也不要以 `du` 的逻辑大小推断 APFS 实际回收空间；空间变化需同时记录目录大小与 `df` 可用量。

Case 格式与历史评测工具入口见 [evaluation/README.md](../../evaluation/README.md)；应用边界、来源检查和预算机制见 [系统架构](../architecture/overview.md)。公开实验材料前，还应检查其中的问题、Reference、ReviewPacket、Trace 和来源摘录是否包含私人数据。

## CJK 字面检索对照的解释边界

2026-10-20 的独立 CJK 实验（原始报告归档于 Git 提交 `f40839c5`）将字面完整性、top10 排序和真实 Agent 分开。LIKE 会在原文 NUL 处截断，完整正文 Oracle 改用 `instr(lower(text), lower(term))`；mixed-script 分隔符等价、ASCII exact token 和单字限制均独立说明。实验中的 99.993% 是 44 个固定中文/混排 Query 的全深度字面 micro 覆盖，不能称为 Agent 准确率。

## 用真实提问定位遗漏

给私有 Case 填写 `time_context.as_of`（含时区），用 `data_access_scope.end_timestamp` 单独限制可查询的最后时刻。快照含提问时刻之后的消息时，Runner 要求显式设置上述排他上界，最晚到提问毫秒加一。自然日按提问时钟与授权时窗取交集，无交集或显式请求越界仍拒绝。滚动窗口仍按范围内的归档末条消息计算。给每条 `reference_findings` 填 `expected_semantics` 和 `reference_evidence`。诊断读取来源的 `locator.message_id`（本次快照的内部 ID）、可选的 `content_sha256`（按检索时规范化的正文计算 UTF-8 摘要，合并转发子项用自身正文，按外层转发时刻核对权限）和可选的 `group`（字符串）。同组任一来源可以作证，不同组分别核对。未分组的来源各自成组，即使编号与显式组名相同也不合并。原文无法绑定时保留条目并设 `message_id` 为 null。参考事实只供评测使用。

按上面的方式跑一次 `eval run`，可指定 `--judge-version evidence-v1` 标记录制条件。新 Run 的 `query_result.message_inventory` 按页存储去重 ID，记录工具返回、直接命中、投影可见、单次展示完整正文及实际绑定引用。无法确认投影时另记 `unknown_visibility`，单集合超过 40,000 条时保留 null。旧摘要的前 50 条不能用来证明漏检。

```bash
# 只核对已记录的消息路径，零模型调用。
uv run trivae eval diagnose --record-dir data/evaluation/my-experiment \
  --freeze-manifest data/evaluation/frozen-my-data/freeze.json \
  --output data/evaluation/paths.json

# 核对原子要点 + 引用语义忠实度（Precision 轴），支持 Agent 与 Judge 使用不同模型独立定价。
uv run trivae eval diagnose --record-dir data/evaluation/my-experiment \
  --freeze-manifest data/evaluation/frozen-my-data/freeze.json \
  --judge-model deepseek-flash --cache-dir data/evaluation/answer-cache --live \
  --check-faithfulness \
  --agent-rates-cny 0.1 1 2 --judge-rates-cny 0.02 1 4 \
  --output data/evaluation/findings.json

# 对比 Baseline 与 Candidate，生成单文件 HTML 报告并启用回归门禁（发生关键回归返回退出码 2）。
uv run trivae eval diff \
  --baseline data/evaluation/baseline-findings.json \
  --candidate data/evaluation/candidate-findings.json \
  --baseline-record-dir data/evaluation/baseline-exp \
  --candidate-record-dir data/evaluation/candidate-exp \
  --format html --output data/evaluation/diff.html --fail-on-regression

# 导出隐藏 Judge 判定的匿名盲标表，人工填完 human_state 后计算 Exact Agreement 与 Cohen's Kappa。
uv run trivae eval calibrate export \
  --report data/evaluation/findings.json --sample 30 --seed 42 \
  --output data/evaluation/calibration-blind-sheet.json
uv run trivae eval calibrate score \
  --report data/evaluation/findings.json \
  --annotations data/evaluation/calibration-blind-sheet.json \
  --output data/evaluation/calibration-score.json
```

`--check-faithfulness` 仅在显式开启时从已交付回答提取带 `[[cite:N]]` 的核心论断，在只读冻结快照内回读其真实绑定的原消息正文，核查每条论断为 `supported`、`overclaimed`、`contradicted` 或 `unverifiable`（同样走内容哈希原子缓存），补齐参考清单之外的 Precision（忠实度）检查。`diagnose` 顶层同时产出 `summary`（聚合交付率、严格 `valid` 率、四层漏斗、延迟 P50/P95、Token 与缓存命中率、按 `suite_tags` 分桶、重复运行的 `Pass@k`/`Pass^k` 稳定性及忠实度汇总）。

第二条命令去掉 `--live` 并指定新输出文件即可只读缓存复查，缺少缓存时报错。缓存键包含模型设置、裁判提示、问题、时点、参考语义、回答行。供应商后台更换同名模型后请更换缓存目录。裁判只看问题、时点、参考语义和分行回答。同一个本地缓存目录按键互斥。供应商返回的回执先原子写入缓存，再检查 JSON。即使正文为空或输出截断也保留回执与可得的用量，标为 `invalid` 并以非零状态退出。同键重跑复用无效回执，确需重新请求时显式使用新的缓存目录。诊断输出文件在创建时仅允许所有者读写。离线只读，不创建锁。若在收到响应后、缓存发布前进程中断，重跑仍可能再次付费。额度或授权阻断后，保留已完成的结果，后续未缓存项标为 `skipped`，命令以非零状态退出。未交付的题单列。行号回填原文，只验证引文位置，判断是否忠实仍需抽查。报告、缓存、Case 与实验目录含隐私，限本地保管。

`--rates-cny` 仅用于同一模型、同一费率，依次为缓存命中输入、未命中输入、输出。报告区分原查询加裁判的估算与本次新增请求费用。同一报告内重复使用同一裁判缓存只计一次，未取得用量的请求保留 null。未启用裁判时估算只覆盖记录中的查询。账单以供应商为准。

读报告时，先看 `verdict` 对完整、部分、遗漏、错误及无法判断的区分，再查每组的 `status`。未返回、投影隐藏、预览不全、已完整展示但回答欠缺对应不同的排查方向。SQL 行可能没有消息 ID，相关缺口留待复核。快照缺失、旧记录缺字段、多个阶段同时有缺口也单列。消息被展示不代表模型理解，某条参考消息没被引用也不能证明回答有遗漏。该方法只能检查已标注的事实，无法穷尽所有有用内容或额外错误。

`runs[].quantity_review` 提供零模型调用的数字复查线索。仅在可还原纯消息引用编号时，比较紧邻引用组前的短句与这组原消息。对常见单位，若引文中有同单位的简单数值且都与回答不同，记录短句、数值、引文数值和引用序号。混合 SQL、来源清单不全或没有行内编号等情况返回 `null`，空数组表示未发现这种差异。它不判断两个数字是否说的是同一件事，换算、范围、复杂中文数词、跨句表达等也可能漏报或误报。复查时要看原文，不影响裁判或故障归因。
