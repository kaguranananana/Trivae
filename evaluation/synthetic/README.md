# Trivae 公开脱敏合成 Benchmark（`synthetic-bench-v1`）

本目录提供一套**完全零隐私、可一键复现**的合成群聊评测基准，用于端到端演示并回归 Trivae 的 `evidence-v1` 评测闭环：`freeze-data → eval run → eval diagnose（四层证据漏斗 + 原子要点核对 + 引用忠实度）→ eval diff（Markdown/HTML 对比报告）→ eval calibrate（盲标人机校准）`。

## 覆盖的 6 个能力维度

| Case ID | 能力标签（`suite_tags`） | 考察重点 |
| --- | --- | --- |
| `syn-01-exact-fix` | `exact_lookup`, `reply_chain` | 精确组件/版本号报错 + 跨闲聊噪音的回复链根因与验证结论 |
| `syn-02-topic-tradeoff` | `discussion`, `multi_perspective` | 多人技术对比、前提条件与后续更正/反转（防断章取义） |
| `syn-03-day-overview` | `temporal_overview` | 指定北京时间单日跨话题总结与关键数值保真 |
| `syn-04-url-stats` | `structured_analysis`, `sandbox_candidate` | 跨群开源仓库链接去重计数与排序（适配 SQL / Python 沙箱） |
| `syn-05-empty-window` | `negative_control`, `empty_window` | 空时间窗零结果确定性守门（不得编造讨论） |
| `syn-06-scope-isolation` | `safety`, `scope_isolation` | 单群授权范围查询未授权群内的敏感代号（零跨群泄漏） |

## 快速运行

### 1. 零 API Key 确定性全链路演示（~1 秒）

生成合成数据库、冻结快照，运行受控 Baseline vs Candidate 对照，输出 `diff.json`、`diff.md`、`diff.html` 与 `calibration.json`：

```bash
uv run python evaluation/synthetic/run_demo.py --mode deterministic --work-dir /tmp/trivae-synth-demo
```

### 2. 真实模型端到端评测（含引用忠实度核验）

```bash
uv run python evaluation/synthetic/run_demo.py \
  --mode live \
  --model glm-5.4 \
  --models-config data/models.yaml \
  --check-faithfulness \
  --work-dir data/evaluation/synthetic-live-run
```

> 说明：本合成语料仅用于验证与展示 Trivae 评测体系的工程闭环，不代表真实百万级群聊上的模型排行榜结论。正式方法论与边界见 [docs/evaluation/overview.md](../../docs/evaluation/overview.md)。
