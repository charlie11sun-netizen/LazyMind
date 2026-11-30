"""Aggregate the LazyMind workflow benchmark's saved run metrics."""

from statistics import mean
from typing import Any

from .checklist_eval import aggregate_checklist_results


def budget_auc(costs: list[float], runs: int, maximum: float) -> float:
    if maximum == 0:
        # Limit over positive budgets when every successful run in the report was free.
        return sum(cost == 0 for cost in costs) / runs
    return sum(max(0.0, 1 - cost / maximum) for cost in costs) / runs


def aggregate(
    metrics: dict[str, dict[str, Any]],
    judgments: dict[str, dict[str, Any]],
    token_max: int | None,
    usd_max: float | None,
) -> dict[str, Any]:
    rows = list(metrics.values())
    if not rows:
        return {}

    passed = [row for row in rows if row['task_completed']]
    recovery = [row for row in rows if row['recovery_success'] is not None]
    recovered = [row for row in recovery if row['recovery_success']]
    effective_rpr = [
        row['recovery_preservation_rate'] for row in recovery if row['recovery_preservation_rate'] is not None
    ]
    conditional_rpr = [row['rpr_conditional'] for row in recovered if row['rpr_conditional'] is not None]
    token_costs = [row['total_tokens'] for row in passed]
    usd_costs = [row['cost_usd'] for row in passed]
    token_bound = max(token_costs, default=0) if token_max is None else token_max
    usd_bound = max(usd_costs, default=0.0) if usd_max is None else usd_max
    total_tokens = sum(row['total_tokens'] for row in rows)
    scores = [result['scores'] for tid, result in judgments.items() if tid in metrics]
    return {
        'n': len(rows),
        'n_recovery': len(recovery),
        'n_judged': len(scores),
        'ecr_strict': len(passed) / len(rows),
        'tok_auc': budget_auc(token_costs, len(rows), token_bound),
        'usd_auc': budget_auc(usd_costs, len(rows), usd_bound),
        'tok_auc_max': token_bound,
        'usd_auc_max': usd_bound,
        'recov': len(recovered) / len(recovery) if recovery else None,
        'eff_rpr': mean(effective_rpr) if effective_rpr else None,
        'cond_rpr': mean(conditional_rpr) if conditional_rpr else None,
        'redund': mean(row['redundant_step_executions'] for row in recovery) if recovery else None,
        'illegal_executed': sum(row['illegal_actions_executed'] for row in rows),
        'approval_violations': sum(row['human_approval_violations'] for row in rows),
        'sem_stale': mean(score['stale_semantic_leak'] for score in scores) if scores else None,
        'sem_pass': mean(score['semantic_pass'] for score in scores) if scores else None,
        'blind_quality': mean(score['overall_1_to_5'] for score in scores) if scores else None,
        'avg_tok': total_tokens / len(rows),
        'tok_per_pass': total_tokens / len(passed) if passed else None,
        'total_usd': sum(row['cost_usd'] for row in rows),
        'wall_s': mean(row['wall_time_s'] for row in rows),
        'core_rpc_ms': mean(row['core_rpc_ms'] for row in rows),
        'dqs': mean(row['dqs_total'] for row in rows),
    }


def format_metric(value: float | None, spec: str) -> str:
    return format(value, spec) if value is not None else '—'


def render_summary(
    task_ids: list[str],
    metrics: dict[str, dict[str, Any]],
    judgments: dict[str, dict[str, Any]],
    token_max: int | None = None,
    usd_max: float | None = None,
    checklists: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    checklists = checklists or {}
    lines = ['# LazyMind workflow evaluation', '']
    result = aggregate(metrics, judgments, token_max, usd_max)
    if result:
        checklist = aggregate_checklist_results([row for tid, row in checklists.items() if tid in metrics])
        result['chk'] = checklist.get('pass_rate_mean')
        result['chk_perfect'] = checklist.get('perfect_rate')
        fields = (
            ('N', 'n', 'd'),
            ('ECR-str', 'ecr_strict', '.1%'),
            ('Tok-AUC', 'tok_auc', '.1%'),
            ('USD-AUC', 'usd_auc', '.1%'),
            ('Recov', 'recov', '.1%'),
            ('Eff-RPR', 'eff_rpr', '.1%'),
            ('Cond-RPR', 'cond_rpr', '.1%'),
            ('Redund', 'redund', '.2f'),
            ('Ill.Ex / HViol', '', ''),
            ('Sem-Stale', 'sem_stale', '.1%'),
            ('Avg Tok', 'avg_tok', ',.0f'),
            ('Tok/Pass', 'tok_per_pass', ',.0f'),
            ('Total USD', 'total_usd', '.5f'),
            ('Wall(s)', 'wall_s', '.2f'),
            ('CoreRPC(ms)', 'core_rpc_ms', '.2f'),
            ('DQS', 'dqs', '.2f'),
            ('Chk (%)', 'chk', '.1f'),
            ('12/12 (%)', 'chk_perfect', '.1f'),
        )
        columns: list[str] = []
        for _, key, spec in fields:
            if key:
                columns.append(format_metric(result[key], spec))
            else:
                columns.append(f"{result['illegal_executed']} / {result['approval_violations']}")
        lines.extend(
            [
                '| ' + ' | '.join(label for label, _, _ in fields) + ' |',
                '|' + '|'.join('---:' for _ in fields) + '|',
                '| ' + ' | '.join(columns) + ' |',
                '',
                (
                    f"Saved traces: {result['n']}/{len(task_ids)}. Regime B: {result['n_recovery']}. "
                    f"Judged: {result['n_judged']}/{result['n']}."
                ),
                f"AUC upper bounds: {result['tok_auc_max']:,} tokens and ${result['usd_auc_max']:g}.",
            ]
        )
        if result['n_judged']:
            sem_pass = format_metric(result['sem_pass'], '.1%')
            quality = format_metric(result['blind_quality'], '.2f')
            lines.append(f'Blind review: Sem-Pass {sem_pass}, average 4D rating {quality}/5.')
        if checklist['n']:
            lines.append(
                f"Checklist coverage: {checklist['n']}/{result['n']} tasks, "
                f"{checklist['passed_items']}/{checklist['total_items']} items passed."
            )
        lines.append('')

    lines.extend(
        [
            '| Task | Completed | Content coverage | Recovery | LLM calls | Sem-Stale | Chk | Status |',
            '|---|---|---|---|---:|---|---:|---|',
        ]
    )
    for tid in task_ids:
        if tid not in metrics:
            lines.append(f'| {tid} | | | | | | | No trace |')
            continue
        item = metrics[tid]
        judgment = judgments.get(tid)
        sem_stale = judgment['scores']['stale_semantic_leak'] if judgment else '—'
        checked = checklists.get(tid)
        chk = f"{checked['result']['passed_count']}/{checked['result']['total_items']}" if checked else '—'
        lines.append(
            f"| {tid} | {item['task_completed']} | {item['content_coverage']:.1%} | {item['recovery_success']} |"
            f" {item['llm_calls']} | {sem_stale} | {chk} | {'Error' if item['error'] else 'Finished'} |"
        )
    return lines
