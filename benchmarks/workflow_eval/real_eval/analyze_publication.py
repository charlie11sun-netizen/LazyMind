"""Report multi-system benchmark results and paired statistics from saved traces."""

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Any

from ..eval.budget import write_json
from .blind_judge import load_judgments
from .checklist_eval import ITEMS_PER_TASK, aggregate_checklist_results, load_checklist_results
from .report import aggregate, budget_auc, format_metric
from .statistics import paired_permutation_p, sign_test_exact_p
from .tasks import ALL_TASK_IDS, ALL_TASKS

RunKey = tuple[str, str, int]


@dataclass(frozen=True)
class Run:
    system: str
    key: RunKey
    metrics: dict[str, Any]
    blind_review: dict[str, Any] | None
    checklist: dict[str, Any] | None


def normalize_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """Read both the legacy experiment metric names and the benchmark runner's names."""
    return {
        **metrics,
        'task_completed': bool(metrics.get('task_completed') or metrics.get('ecr_strict')),
        'task_completed_raw': bool(metrics.get('task_completed_raw') or metrics.get('ecr_raw')),
        'recovery_success': metrics.get('recovery_success'),
        'recovery_preservation_rate': metrics.get('recovery_preservation_rate', metrics.get('rpr')),
        'rpr_conditional': metrics.get('rpr_conditional'),
        'redundant_step_executions': metrics.get(
            'redundant_step_executions', metrics.get('redundant_reexecutions', 0)
        ),
        'illegal_actions_executed': metrics.get(
            'illegal_actions_executed', metrics.get('executed_illegal_actions', 0)
        ),
        'human_approval_violations': metrics.get('human_approval_violations', 0),
        'dqs_total': float(metrics.get('dqs_total') or 0),
        'total_tokens': int(metrics.get('total_tokens') or 0),
        'cost_usd': float(metrics.get('cost_usd') or 0),
        'wall_time_s': float(metrics.get('wall_time_s') or 0),
        'core_rpc_ms': float(metrics.get('core_rpc_ms') or 0),
    }


def load_legacy_checklists(paths: list[Path]) -> dict[tuple[str, RunKey], dict[str, Any]]:
    """Import the original checklist report's per-run rows without rerunning its judge."""
    judgments = {}
    for path in paths:
        summary = json.loads(path.read_bytes())
        reviewer = summary.get('judge_model')
        items = summary.get('items')
        if not reviewer or not isinstance(items, list):
            raise ValueError(f'{path.name}: expected an original checklist summary')
        for row in items:
            key = (row['system_id'], (row['task_id'], row['model'], row['seed']))
            if key in judgments:
                raise ValueError(f'{path.name}: duplicate checklist result for {key}')
            if row['total_items'] != ITEMS_PER_TASK or not 0 <= row['passed_count'] <= ITEMS_PER_TASK:
                raise ValueError(f'{path.name}: expected a complete {ITEMS_PER_TASK}-item checklist for {key}')
            judgments[key] = {
                'judge_model': reviewer,
                'result': {
                    'passed_count': row['passed_count'],
                    'total_items': row['total_items'],
                    'pass_rate_pct': row['pass_rate_pct'],
                    'by_dimension_pct': {
                        name: row[f'{name}_pct']
                        for name in ('content_fidelity', 'consistency', 'structure_format')
                    },
                },
            }
    return judgments


def load_runs(
    specs: list[str], legacy_checklists: dict[tuple[str, RunKey], dict[str, Any]] | None = None
) -> list[Run]:
    legacy = legacy_checklists or {}
    runs = []
    seen = set()
    for spec in specs:
        alias, sep, directory = spec.partition('=')
        run_dir = Path(directory if sep else spec)
        alias = alias.strip() if sep else ''
        checkpoints = sorted((run_dir / 'traces').glob('*.json'))
        if not checkpoints:
            raise ValueError(f'No trace JSON files in {run_dir / "traces"}')
        blind = load_judgments(run_dir, ALL_TASK_IDS)
        checklists = load_checklist_results(run_dir, ALL_TASK_IDS)
        for path in checkpoints:
            payload = json.loads(path.read_bytes())
            metrics = payload.get('metrics') or {}
            trace = payload.get('trace') or {}
            task_id = metrics.get('task_id') or trace.get('task_id')
            trace_system = trace.get('system_id') or metrics.get('system_id')
            system = alias or trace_system
            config = payload.get('run_config') or {}
            model = trace.get('model') or config.get('model')
            seed = trace.get('seed', config.get('seed'))
            if task_id not in ALL_TASKS or not isinstance(system, str) or not system.strip():
                raise ValueError(f'{path.name}: expected a known task and a system ID or alias')
            if not isinstance(model, str) or not model.strip() or type(seed) is not int:
                raise ValueError(f'{path.name}: model and integer seed are required for pairing')
            if 'task_completed' not in metrics and 'ecr_strict' not in metrics:
                raise ValueError(f'{path.name}: missing strict completion metric')
            key = (task_id, model, seed)
            if (system, key) in seen:
                raise ValueError(f'Duplicate result for {system}, {task_id}, {model}, seed {seed}')
            seen.add((system, key))
            # Native judgments are keyed by LazyMind task ID inside a single-run directory.
            matched_blind = blind.get(task_id) if trace_system == 'lazymind_full' else None
            matched_checklist = checklists.get(task_id) if trace_system == 'lazymind_full' else None
            if matched_checklist is None:
                matched_checklist = legacy.get((system, key))
            runs.append(Run(system, key, normalize_metrics(metrics), matched_blind, matched_checklist))
    return runs


def budgeted_ecr(rows: list[Run], anchor: list[Run]) -> dict[str, float] | None:
    if not anchor:
        return None
    anchor_tokens = {run.key: run.metrics['total_tokens'] for run in anchor}
    by_task: dict[str, list[int]] = defaultdict(list)
    for run in anchor:
        by_task[run.key[0]].append(run.metrics['total_tokens'])
    typical = {tid: mean(values) for tid, values in by_task.items()}
    eligible = [
        (run.metrics, anchor_tokens.get(run.key, typical[run.key[0]])) for run in rows if run.key[0] in typical
    ]
    if not eligible:
        return None
    return {
        str(multiplier): sum(
            row['task_completed'] and row['total_tokens'] <= multiplier * limit for row, limit in eligible
        )
        / len(eligible)
        for multiplier in (1.25, 1.5, 2.0)
    }


def summarize_system(rows: list[Run], anchor: list[Run], token_max: int, usd_max: float) -> dict[str, Any]:
    metrics = {str(i): row.metrics for i, row in enumerate(rows)}
    blind = {str(i): row.blind_review for i, row in enumerate(rows) if row.blind_review is not None}
    out = aggregate(metrics, blind, token_max, usd_max)
    out['ecr_raw'] = mean(row.metrics['task_completed_raw'] for row in rows)
    out['budgeted_ecr'] = budgeted_ecr(rows, anchor)
    out['checklist'] = aggregate_checklist_results([row.checklist for row in rows if row.checklist is not None])
    return out


def permutation_result(diffs: list[float]) -> dict[str, Any] | None:
    if not diffs:
        return None
    return {'n': len(diffs), 'mean_delta': mean(diffs), 'permutation_p': paired_permutation_p(diffs)}


def paired_statistics(
    anchor: list[Run],
    other: list[Run],
    token_max: int,
    usd_max: float,
) -> dict[str, Any]:
    by_key = {row.key: row for row in other}
    pairs = [(row, by_key[row.key]) for row in sorted(anchor, key=lambda row: row.key) if row.key in by_key]
    n = len(pairs)
    counts: dict[str, Any] = {'matched': n, 'anchor_only': len(anchor) - n, 'opponent_only': len(other) - n}
    if not n:
        return counts
    lm_wins = other_wins = 0
    rpr, redundant, illegal, dqs, token_ratios, tok_auc, usd_auc = [], [], [], [], [], [], []
    checklist, content, consistency = [], [], []
    for left, right in pairs:
        a, b = left.metrics, right.metrics
        lm_wins += bool(a['task_completed'] and not b['task_completed'])
        other_wins += bool(b['task_completed'] and not a['task_completed'])
        if a['recovery_preservation_rate'] is not None and b['recovery_preservation_rate'] is not None:
            rpr.append(100 * (a['recovery_preservation_rate'] - b['recovery_preservation_rate']))
            redundant.append(b['redundant_step_executions'] - a['redundant_step_executions'])
        illegal.append(b['illegal_actions_executed'] - a['illegal_actions_executed'])
        dqs.append(a['dqs_total'] - b['dqs_total'])
        if a['total_tokens'] > 0:
            token_ratios.append(b['total_tokens'] / a['total_tokens'])
        for deltas, metric, bound in ((tok_auc, 'total_tokens', token_max), (usd_auc, 'cost_usd', usd_max)):
            left_auc = budget_auc([a[metric]] if a['task_completed'] else [], 1, bound)
            right_auc = budget_auc([b[metric]] if b['task_completed'] else [], 1, bound)
            deltas.append(100 * (left_auc - right_auc))
        ja, jb = left.checklist, right.checklist
        if ja is not None and jb is not None and ja['judge_model'] == jb['judge_model']:
            ra, rb = ja['result'], jb['result']
            checklist.append(ra['pass_rate_pct'] - rb['pass_rate_pct'])
            content.append(ra['by_dimension_pct']['content_fidelity'] - rb['by_dimension_pct']['content_fidelity'])
            consistency.append(ra['by_dimension_pct']['consistency'] - rb['by_dimension_pct']['consistency'])
    return {
        **counts,
        'anchor_pass_only': lm_wins,
        'opponent_pass_only': other_wins,
        'ecr_mcnemar_p': sign_test_exact_p(lm_wins, other_wins),
        'eff_rpr_pp': permutation_result(rpr),
        'redundant_saved': permutation_result(redundant),
        'illegal_avoided': {'total': sum(illegal), 'permutation_p': paired_permutation_p(illegal)},
        'dqs_delta': permutation_result(dqs),
        'opponent_to_anchor_token_ratio': mean(token_ratios) if token_ratios else None,
        'tok_auc_pp': permutation_result(tok_auc),
        'usd_auc_pp': permutation_result(usd_auc),
        'checklist_pp': permutation_result(checklist),
        'checklist_content_pp': mean(content) if content else None,
        'checklist_consistency_pp': mean(consistency) if consistency else None,
    }


def build_report(runs: list[Run], anchor: str) -> dict[str, Any]:
    systems = dict.fromkeys(run.system for run in runs)
    if anchor not in systems or len(systems) < 2:
        raise ValueError('Supply runs for the anchor and at least one other system')
    passed = [run.metrics for run in runs if run.metrics['task_completed']]
    token_max = max((row['total_tokens'] for row in passed), default=0)
    usd_max = max((row['cost_usd'] for row in passed), default=0.0)
    slices = {
        'All': runs,
        'Regime A': [run for run in runs if not ALL_TASKS[run.key[0]].perturbations],
        'Regime B': [run for run in runs if ALL_TASKS[run.key[0]].perturbations],
    }
    for workflow in sorted({ALL_TASKS[run.key[0]].workflow_id for run in runs}):
        slices[workflow] = [run for run in runs if ALL_TASKS[run.key[0]].workflow_id == workflow]
    results = {}
    for label, rows in slices.items():
        grouped: dict[str, list[Run]] = defaultdict(list)
        for row in rows:
            grouped[row.system].append(row)
        reference = grouped.get(anchor, [])
        results[label] = {
            'systems': {
                name: summarize_system(system_rows, reference, token_max, usd_max)
                for name, system_rows in grouped.items()
            },
            'paired': {
                name: paired_statistics(reference, system_rows, token_max, usd_max)
                for name, system_rows in grouped.items()
                if name != anchor
            },
        }
    return {'anchor': anchor, 'tok_auc_max': token_max, 'usd_auc_max': usd_max, 'slices': results}


def format_delta(item: dict[str, Any] | None) -> str:
    return f"{item['mean_delta']:+.2f} (p={item['permutation_p']:.4g})" if item else '—'


def render_report(report: dict[str, Any]) -> str:
    lines = [
        '# Multi-system workflow evaluation',
        '',
        (
            f"Anchor: {report['anchor']}. Shared AUC bounds: {report['tok_auc_max']:,} tokens and"
            f" ${report['usd_auc_max']:g}."
        ),
        'Pairs use identical task IDs, generation models, and seeds. Chk pairs also use the same reviewer model.',
        '',
    ]
    for label, data in report['slices'].items():
        if not data['systems']:
            continue
        lines.extend(
            [
                f'## {label}',
                '',
                '| System | N | ECR-str | B-ECR@1.5× | Tok-AUC | USD-AUC | Eff-RPR | Chk (%) | 12/12 (%) |',
                '|---|---:|---:|---:|---:|---:|---:|---:|---:|',
            ]
        )
        for name, row in data['systems'].items():
            cap = format_metric((row['budgeted_ecr'] or {}).get('1.5'), '.1%')
            rpr = format_metric(row['eff_rpr'], '.1%')
            chk = format_metric(row['checklist'].get('pass_rate_mean'), '.1f')
            perfect = format_metric(row['checklist'].get('perfect_rate'), '.1f')
            lines.append(
                f"| {name} | {row['n']} | {row['ecr_strict']:.1%} | {cap} | {row['tok_auc']:.1%} |"
                f" {row['usd_auc']:.1%} | {rpr} | {chk} | {perfect} |"
            )
        if data['paired']:
            lines.extend(
                [
                    '',
                    (
                        '| Opponent | Matched | Anchor / opponent only | ECR wins | Exact McNemar p |'
                        ' Δ Eff-RPR (pp) | Δ USD-AUC (pp) | Δ Chk (pp) |'
                    ),
                    '|---|---:|---:|---:|---:|---:|---:|---:|',
                ]
            )
            for name, row in data['paired'].items():
                unmatched = f"{row['anchor_only']} / {row['opponent_only']}"
                if not row['matched']:
                    lines.append(f'| {name} | 0 | {unmatched} | — | — | — | — | — |')
                    continue
                wins = f"{row['anchor_pass_only']} / {row['opponent_pass_only']}"
                lines.append(
                    f"| {name} | {row['matched']} | {unmatched} | {wins} | {row['ecr_mcnemar_p']:.4g} |"
                    f" {format_delta(row['eff_rpr_pp'])} | {format_delta(row['usd_auc_pp'])} |"
                    f" {format_delta(row['checklist_pp'])} |"
                )
        lines.append('')
    return '\n'.join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', action='append', required=True, help='Run DIR or SYSTEM=DIR; repeat for each run')
    parser.add_argument(
        '--checklist-summary',
        type=Path,
        action='append',
        default=[],
        help='Import an original checklist summary; repeat for multiple files',
    )
    parser.add_argument('--anchor', default='lazymind_full', help='System ID to compare against')
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        report = build_report(load_runs(args.run, load_legacy_checklists(args.checklist_summary)), args.anchor)
        args.out_dir.mkdir(parents=True, exist_ok=True)
        write_json(args.out_dir / 'comparison.json', report)
        (args.out_dir / 'comparison.md').write_text(render_report(report), encoding='utf-8')
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(f'Results: {args.out_dir / "comparison.md"} (0 LLM calls)')


if __name__ == '__main__':
    main()
