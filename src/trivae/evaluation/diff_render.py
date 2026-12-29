from __future__ import annotations

from html import escape
from typing import Any


def _fmt_pct(value: float | None, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    pct = value * 100.0
    if signed:
        return f"{pct:+.1f}%"
    return f"{pct:.1f}%"


def _fmt_pp(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100.0:+.1f} pp"


def _fmt_ms(value: float | None) -> str:
    if value is None:
        return "—"
    if abs(value) >= 1000.0:
        return f"{value / 1000.0:.2f}s"
    return f"{value:.0f}ms"


def _fmt_int(value: int | None, *, signed: bool = False) -> str:
    if value is None:
        return "—"
    return f"{value:+,}" if signed else f"{value:,}"


def render_diff_markdown(diff: dict[str, Any]) -> str:
    base_lbl = diff.get("baseline_label", "baseline")
    cand_lbl = diff.get("candidate_label", "candidate")
    ov = diff["overview"]
    gate = diff["regression_gate"]
    gate_badge = "PASS" if gate["passed"] else "REGRESSION DETECTED"
    lines: list[str] = [
        f"# Trivae Evaluation Diff: `{base_lbl}` → `{cand_lbl}`",
        "",
        f"- **Gate**: `{gate_badge}` (critical regressions: {gate['critical_regressions']}, "
        f"critical improvements: {gate['critical_improvements']}, "
        f"delivery regressions: {int(gate['has_delivery_regression'])}, "
        f"hard check regressions: {int(gate['has_hard_check_regression'])})",
    ]
    comp = diff.get("comparability")
    if isinstance(comp, dict):
        status = "comparable" if comp.get("comparable") else f"not comparable ({', '.join(comp.get('reasons') or [])})"
        changed = ", ".join(comp.get("changed_conditions") or []) or "none"
        lines.append(f"- **Comparability**: {status} | changed conditions: `{changed}`")

    lines.extend([
        "",
        "## Overview",
        "",
        f"| Metric | {base_lbl} | {cand_lbl} | Delta |",
        "| --- | ---: | ---: | ---: |",
        f"| Delivered | {ov['delivered']['baseline']}/{ov['runs']['baseline']} | {ov['delivered']['candidate']}/{ov['runs']['candidate']} | {_fmt_int(ov['delivered']['delta'], signed=True)} |",
        f"| Strict Valid | {ov['valid']['baseline']}/{ov['runs']['baseline']} | {ov['valid']['candidate']}/{ov['runs']['candidate']} | {_fmt_int(ov['valid']['delta'], signed=True)} |",
        f"| Hard Checks Passed | {ov['hard_checks_passed']['baseline']}/{ov['runs']['baseline']} | {ov['hard_checks_passed']['candidate']}/{ov['runs']['candidate']} | {_fmt_int(ov['hard_checks_passed']['delta'], signed=True)} |",
        f"| Critical Complete | {_fmt_pct(ov['critical_complete_rate']['baseline'])} ({ov['critical_complete_rate']['baseline_counts']}) | {_fmt_pct(ov['critical_complete_rate']['candidate'])} ({ov['critical_complete_rate']['candidate_counts']}) | {_fmt_pp(ov['critical_complete_rate']['delta'])} |",
        f"| All Findings Complete | {_fmt_pct(ov['finding_complete_rate']['baseline'])} ({ov['finding_complete_rate']['baseline_counts']}) | {_fmt_pct(ov['finding_complete_rate']['candidate'])} ({ov['finding_complete_rate']['candidate_counts']}) | {_fmt_pp(ov['finding_complete_rate']['delta'])} |",
        f"| Evidence Funnel Full | {_fmt_pct(ov['funnel_full_rate']['baseline'])} ({ov['funnel_full_rate']['baseline_counts']}) | {_fmt_pct(ov['funnel_full_rate']['candidate'])} ({ov['funnel_full_rate']['candidate_counts']}) | {_fmt_pp(ov['funnel_full_rate']['delta'])} |",
        f"| Latency P50 / P95 | {_fmt_ms(ov['latency_ms']['p50']['baseline'])} / {_fmt_ms(ov['latency_ms']['p95']['baseline'])} | {_fmt_ms(ov['latency_ms']['p50']['candidate'])} / {_fmt_ms(ov['latency_ms']['p95']['candidate'])} | {_fmt_pct(ov['latency_ms']['p50']['pct_change'], signed=True)} / {_fmt_pct(ov['latency_ms']['p95']['pct_change'], signed=True)} |",
        f"| Total Tokens | {_fmt_int(ov['tokens']['total']['baseline'])} | {_fmt_int(ov['tokens']['total']['candidate'])} | {_fmt_int(ov['tokens']['total']['delta'], signed=True)} ({_fmt_pct(ov['tokens']['total']['pct_change'], signed=True)}) |",
    ])
    if "faithfulness" in ov:
        bf = ov["faithfulness"]["baseline"]
        cf = ov["faithfulness"]["candidate"]
        lines.append(
            f"| Faithfulness Support | {_fmt_pct(bf.get('support_rate'))} | {_fmt_pct(cf.get('support_rate'))} | {_fmt_pp(ov['faithfulness'].get('support_rate_delta'))} |"
        )
    if "repeat_stability" in ov:
        br = ov["repeat_stability"]["baseline"]
        cr = ov["repeat_stability"]["candidate"]
        lines.append(
            f"| Stability Pass@k / Pass^k | {_fmt_pct(br.get('pass_at_k'))} / {_fmt_pct(br.get('pass_all_k'))} | {_fmt_pct(cr.get('pass_at_k'))} / {_fmt_pct(cr.get('pass_all_k'))} | {_fmt_pp(ov['repeat_stability'].get('pass_at_k_delta'))} / {_fmt_pp(ov['repeat_stability'].get('pass_all_k_delta'))} |"
        )

    if ov.get("diagnosis_gaps"):
        lines.extend(["", "## Four-Layer Diagnosis Gaps", "", f"| Gap Bucket | {base_lbl} | {cand_lbl} | Delta |", "| --- | ---: | ---: | ---: |"])
        for bucket, values in ov["diagnosis_gaps"].items():
            lines.append(f"| `{bucket}` | {values['baseline']} | {values['candidate']} | {_fmt_int(values['delta'], signed=True)} |")

    if diff.get("by_tag"):
        lines.extend(["", "## By Capability Tag", "", "| Tag | Delivered | Critical Complete | Funnel Full |", "| --- | ---: | ---: | ---: |"])
        for tag, stats in diff["by_tag"].items():
            lines.append(
                f"| `{tag}` | {stats['delivered']['baseline']}→{stats['delivered']['candidate']} | "
                f"{stats['critical_complete_rate']['baseline_counts']}→{stats['critical_complete_rate']['candidate_counts']} ({_fmt_pp(stats['critical_complete_rate']['delta'])}) | "
                f"{stats['funnel_full_rate']['baseline_counts']}→{stats['funnel_full_rate']['candidate_counts']} |"
            )

    reg = diff["finding_changes"]["regressed"]
    imp = diff["finding_changes"]["improved"]
    lines.extend(["", f"## Finding Changes (Regressed: {len(reg)}, Improved: {len(imp)}, Unchanged: {diff['finding_changes']['unchanged_count']})", ""])
    if reg:
        lines.extend(["### Regressions", "", "| Case | Finding | Critical | Verdict | Diagnosis |", "| --- | --- | :---: | --- | --- |"])
        for item in reg:
            crit = "YES" if item["critical"] else "no"
            lines.append(
                f"| `{item['case']}` | `{item['finding_id']}` | {crit} | {item['baseline_state']} → {item['candidate_state']} | `{item['baseline_diagnosis']}` → `{item['candidate_diagnosis']}` |"
            )
    if imp:
        lines.extend(["", "### Improvements", "", "| Case | Finding | Critical | Verdict | Diagnosis |", "| --- | --- | :---: | --- | --- |"])
        for item in imp:
            crit = "YES" if item["critical"] else "no"
            lines.append(
                f"| `{item['case']}` | `{item['finding_id']}` | {crit} | {item['baseline_state']} → {item['candidate_state']} | `{item['baseline_diagnosis']}` → `{item['candidate_diagnosis']}` |"
            )
    other = diff["finding_changes"].get("other") or []
    if other:
        lines.extend(["", "### Other State Changes", "", "| Case | Finding | Critical | Verdict | Diagnosis |", "| --- | --- | :---: | --- | --- |"])
        for item in other:
            crit = "YES" if item["critical"] else "no"
            lines.append(
                f"| `{item['case']}` | `{item['finding_id']}` | {crit} | {item['baseline_state']} → {item['candidate_state']} | `{item['baseline_diagnosis']}` → `{item['candidate_diagnosis']}` |"
            )
    return "\n".join(lines) + "\n"


def render_diff_html(diff: dict[str, Any]) -> str:
    base_lbl = escape(str(diff.get("baseline_label", "baseline")))
    cand_lbl = escape(str(diff.get("candidate_label", "candidate")))
    ov = diff["overview"]
    gate = diff["regression_gate"]
    gate_cls = "pass" if gate["passed"] else "fail"
    gate_text = "GATE PASS" if gate["passed"] else f"REGRESSION ({gate['critical_regressions']} critical)"

    def card(title: str, value: str, sub: str) -> str:
        return (
            f'<div class="card"><div class="card-title">{escape(title)}</div>'
            f'<div class="card-val">{escape(value)}</div>'
            f'<div class="card-sub">{escape(sub)}</div></div>'
        )

    cards = "".join([
        card(
            "Critical Complete",
            _fmt_pct(ov["critical_complete_rate"]["candidate"]),
            f"{ov['critical_complete_rate']['baseline_counts']} → {ov['critical_complete_rate']['candidate_counts']} ({_fmt_pp(ov['critical_complete_rate']['delta'])})",
        ),
        card(
            "Evidence Funnel Full",
            _fmt_pct(ov["funnel_full_rate"]["candidate"]),
            f"{ov['funnel_full_rate']['baseline_counts']} → {ov['funnel_full_rate']['candidate_counts']} ({_fmt_pp(ov['funnel_full_rate']['delta'])})",
        ),
        card(
            "Strict Valid / Delivered",
            f"{ov['valid']['candidate']}/{ov['runs']['candidate']}",
            f"baseline valid {ov['valid']['baseline']} | delivered {ov['delivered']['baseline']}→{ov['delivered']['candidate']}",
        ),
        card(
            "Total Tokens",
            _fmt_int(ov["tokens"]["total"]["candidate"]),
            f"delta {_fmt_int(ov['tokens']['total']['delta'], signed=True)} ({_fmt_pct(ov['tokens']['total']['pct_change'], signed=True)})",
        ),
        card(
            "Latency P50 / P95",
            f"{_fmt_ms(ov['latency_ms']['p50']['candidate'])} / {_fmt_ms(ov['latency_ms']['p95']['candidate'])}",
            f"baseline {_fmt_ms(ov['latency_ms']['p50']['baseline'])} / {_fmt_ms(ov['latency_ms']['p95']['baseline'])}",
        ),
    ])

    gap_rows = "".join(
        f"<tr><td><code>{escape(bucket)}</code></td><td>{v['baseline']}</td><td>{v['candidate']}</td>"
        f"<td class=\"{'good' if v['delta'] < 0 else 'bad' if v['delta'] > 0 else ''}\">{_fmt_int(v['delta'], signed=True)}</td></tr>"
        for bucket, v in (ov.get("diagnosis_gaps") or {}).items()
    )

    tag_rows = "".join(
        f"<tr><td><code>{escape(tag)}</code></td>"
        f"<td>{s['delivered']['baseline']} → {s['delivered']['candidate']}</td>"
        f"<td>{escape(s['critical_complete_rate']['baseline_counts'])} → {escape(s['critical_complete_rate']['candidate_counts'])} ({escape(_fmt_pp(s['critical_complete_rate']['delta']))})</td>"
        f"<td>{escape(s['funnel_full_rate']['baseline_counts'])} → {escape(s['funnel_full_rate']['candidate_counts'])}</td></tr>"
        for tag, s in (diff.get("by_tag") or {}).items()
    )

    def change_rows(items: list[dict[str, Any]], cls: str) -> str:
        if not items:
            return '<tr><td colspan="5" class="muted">None</td></tr>'
        return "".join(
            f"<tr class='{cls}'><td><code>{escape(str(i['case']))}</code></td>"
            f"<td><code>{escape(str(i['finding_id']))}</code></td>"
            f"<td>{'YES' if i['critical'] else 'no'}</td>"
            f"<td>{escape(str(i['baseline_state']))} → {escape(str(i['candidate_state']))}</td>"
            f"<td><code>{escape(str(i['baseline_diagnosis']))}</code> → <code>{escape(str(i['candidate_diagnosis']))}</code></td></tr>"
            for i in items
        )

    case_rows = "".join(
        f"<tr><td><code>{escape(str(c['case']))}</code></td>"
        f"<td><span class='pill {escape(str(c['status']))}'>{escape(str(c['status']))}</span></td>"
        f"<td>{escape(str(c['baseline_finalization']))} → {escape(str(c['candidate_finalization']))}</td>"
        f"<td>+{c['findings_improved']} / -{c['findings_regressed']}</td>"
        f"<td>{_fmt_int(c['baseline_tokens'])} → {_fmt_int(c['candidate_tokens'])}</td></tr>"
        for c in diff.get("cases") or []
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Trivae Eval Diff · {base_lbl} → {cand_lbl}</title>
<style>
:root {{ --bg:#faf8f5; --card:#fff; --ink:#1f2328; --muted:#636c76; --line:#e6e1d8; --good:#1a7f37; --bad:#cf222e; --accent:#0969da; }}
body {{ margin:0; padding:32px 24px; background:var(--bg); color:var(--ink); font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }}
.wrap {{ max-width:1040px; margin:0 auto; }}
header {{ display:flex; align-items:center; justify-content:space-between; gap:16px; margin-bottom:20px; flex-wrap:wrap; }}
h1 {{ margin:0; font-size:20px; }}
h2 {{ margin:28px 0 10px; font-size:15px; border-bottom:1px solid var(--line); padding-bottom:6px; }}
.badge {{ padding:4px 10px; border-radius:999px; font-weight:600; font-size:12px; }}
.badge.pass {{ background:#dafbe1; color:var(--good); }}
.badge.fail {{ background:#ffebe9; color:var(--bad); }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px; }}
.card-title {{ font-size:12px; color:var(--muted); }}
.card-val {{ font-size:22px; font-weight:700; margin:4px 0; }}
.card-sub {{ font-size:12px; color:var(--muted); }}
table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:8px; overflow:hidden; }}
th,td {{ padding:8px 10px; border-bottom:1px solid var(--line); text-align:left; font-size:13px; }}
th {{ background:#f3efe8; font-weight:600; }}
code {{ background:#f3efe8; padding:1px 5px; border-radius:4px; font-size:12px; }}
.good {{ color:var(--good); font-weight:600; }}
.bad {{ color:var(--bad); font-weight:600; }}
.muted {{ color:var(--muted); }}
.pill {{ padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }}
.pill.improved {{ background:#dafbe1; color:var(--good); }}
.pill.regressed {{ background:#ffebe9; color:var(--bad); }}
.pill.mixed {{ background:#fff8c5; color:#9a6700; }}
.pill.unchanged {{ background:#eaeef2; color:var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Trivae Evaluation Diff: <code>{base_lbl}</code> → <code>{cand_lbl}</code></h1>
    <span class="badge {gate_cls}">{escape(gate_text)}</span>
  </header>
  <div class="grid">{cards}</div>
  <h2>Four-Layer Diagnosis Gaps</h2>
  <table><thead><tr><th>Gap Bucket</th><th>{base_lbl}</th><th>{cand_lbl}</th><th>Delta</th></tr></thead><tbody>{gap_rows or '<tr><td colspan="4" class="muted">No gaps</td></tr>'}</tbody></table>
  <h2>By Capability Tag</h2>
  <table><thead><tr><th>Tag</th><th>Delivered</th><th>Critical Complete</th><th>Funnel Full</th></tr></thead><tbody>{tag_rows or '<tr><td colspan="4" class="muted">No tags</td></tr>'}</tbody></table>
  <h2>Regressions ({len(diff['finding_changes']['regressed'])})</h2>
  <table><thead><tr><th>Case</th><th>Finding</th><th>Critical</th><th>Verdict</th><th>Diagnosis</th></tr></thead><tbody>{change_rows(diff['finding_changes']['regressed'], 'reg')}</tbody></table>
  <h2>Improvements ({len(diff['finding_changes']['improved'])})</h2>
  <table><thead><tr><th>Case</th><th>Finding</th><th>Critical</th><th>Verdict</th><th>Diagnosis</th></tr></thead><tbody>{change_rows(diff['finding_changes']['improved'], 'imp')}</tbody></table>
  {f"<h2>Other State Changes ({len(diff['finding_changes'].get('other') or [])})</h2><table><thead><tr><th>Case</th><th>Finding</th><th>Critical</th><th>Verdict</th><th>Diagnosis</th></tr></thead><tbody>{change_rows(diff['finding_changes'].get('other') or [], 'other')}</tbody></table>" if diff['finding_changes'].get('other') else ""}
  <h2>Per-Case Breakdown</h2>
  <table><thead><tr><th>Case</th><th>Status</th><th>Finalization</th><th>Findings (+/-)</th><th>Tokens</th></tr></thead><tbody>{case_rows}</tbody></table>
</div>
</body>
</html>
"""
