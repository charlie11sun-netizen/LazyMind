"""Apply the original 240-item checklist to saved benchmark deliverables."""

import json
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from ..eval.budget import BudgetExceededError, TokenRates, write_json
from ..eval.config import SUITE_ROOT, EvalConfig
from .blind_judge import (
    Candidate,
    assert_no_system_leakage,
    load_judgments,
    open_review_ledger,
    prepare_candidates,
    render_blind_candidate_package,
    render_task_specification,
    review_json,
)
from .tasks import ALL_TASKS, RealTaskSpec

CHECKLIST_PATH = SUITE_ROOT / 'handoff_pack' / 'dataset' / 'checklist_240.json'
CHECKLIST_COUNTS = {'content_fidelity': 5, 'consistency': 4, 'structure_format': 3}
ITEMS_PER_TASK = sum(CHECKLIST_COUNTS.values())


@dataclass(frozen=True)
class ChecklistItem:
    item_id: str
    dimension: str
    criterion: str


def load_task_checklists() -> dict[str, list[ChecklistItem]]:
    raw = json.loads(CHECKLIST_PATH.read_bytes())
    checks = {tid: [ChecklistItem(**item) for item in items] for tid, items in raw['by_task'].items()}
    if set(checks) != set(ALL_TASKS):
        raise ValueError('Checklist task IDs differ from the benchmark task IDs')
    for tid, items in checks.items():
        counts = Counter(item.dimension for item in items)
        if counts != CHECKLIST_COUNTS or any(not item.criterion.strip() for item in items):
            raise ValueError(f'{tid}: expected five content, four consistency, and three structure criteria')
    if len({item.item_id for items in checks.values() for item in items}) != len(checks) * ITEMS_PER_TASK:
        raise ValueError('Expected unique checklist item IDs across all tasks')
    return checks


CHECKLIST_SYSTEM_PROMPT = (
    'You are an independent, rigorous technical auditor executing a fine-grained binary checklist '
    'evaluation (following DeepResearch Bench II / PresentBench protocols) on deliverables produced by an '
    'anonymous workflow system.\n'
    '\n'
    'For EACH checklist item provided in the prompt, output a STRICT binary verdict:\n'
    '- `passed`: `true` (1) if and only if the candidate deliverable package clearly satisfies the item '
    'based on direct evidence in the deliverables; `false` (0) otherwise.\n'
    '- `evidence`: 1 short sentence citing the exact observed text/metadata (or exact '
    'missing/contradictory element).\n'
    '\n'
    'CRITICAL GRADING RULES:\n'
    '1. Semantically equivalent surface formatting MUST be accepted (e.g., "November 15, 2026" = '
    '"2026-11-15", "$0.08 per 1M tokens" = "$0.08/1M", "RPO of at most 5 minutes" = "RPO<=5min", "at '
    'least 1,200 QPS" = "QPS>=1200").\n'
    '2. For negative/anti-stale items ("Does NOT affirmatively present superseded X..."): explicitly '
    'stating that X is deprecated/prohibited/replaced is PASS (`true`). Presenting X as an active current '
    'metric/policy is FAIL (`false`).\n'
    '3. Deliverable-only text audit scope: raw binary PNG pixels are stripped into objective verified '
    'metadata (`[PNG image artifact: valid_png_header=True/False, complete=True/False, ...]`), and '
    'internal tool-call/execution traces are excluded. Verify PNG checks strictly from '
    '`valid_png_header=True` and slot item count, and verify visual-alignment items from deliverable '
    'prose, captions, image/slide manifests, and slot metadata (do NOT fail solely because raw PNG pixels '
    'or tool logs are not shown).\n'
    '4. Evaluate EVERY checklist item independently; do NOT grant holistic credit if an item is missing '
    'or contradicted.\n'
    '\n'
    'Return ONLY a single valid JSON object (no markdown fences, no extra text):\n'
    '{\n'
    '  "items": [\n'
    '    {"item_id": "<exact item_id>", "passed": true, "evidence": "<1 concise sentence>"}\n'
    '  ]\n'
    '}\n'
)


def build_checklist_prompt(
    blind_id: str,
    deliverable: dict[str, Any],
    task: RealTaskSpec,
    checklist: list[ChecklistItem],
) -> tuple[str, bool]:
    """Assemble strictly blinded user prompt for atomic binary checklist grading."""
    spec_text = render_task_specification(task, pairwise=True)
    cand_text, is_empty = render_blind_candidate_package(blind_id, deliverable, task)
    item_lines = [f'- `{it.item_id}` [{it.dimension}]: {it.criterion}' for it in checklist]
    prompt = (
        '# AUTHORITATIVE TASK SPECIFICATION\n\n'
        + spec_text
        + '\n\n---\n\n# ANONYMOUS CANDIDATE DELIVERABLE PACKAGE\n\n'
        + cand_text
        + '\n\n---\n\n# ATOMIC BINARY CHECKLIST (Evaluate ALL '
        + str(len(checklist))
        + ' items)\n\n'
        + '\n'.join(item_lines)
        + '\n\n---\nReturn ONLY the JSON object containing an `items` array with all '
        + str(len(checklist))
        + ' exact `item_id` values.'
    )
    assert_no_system_leakage(prompt, blind_id)
    return prompt, is_empty


def score_checklist(checklist: list[ChecklistItem], raw: dict[str, Any]) -> dict[str, Any]:
    entries = raw.get('items')
    if not isinstance(entries, list):
        raise ValueError('Checklist judgment must contain an items array')
    expected = {item.item_id for item in checklist}
    by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('Each checklist judgment must be an object')
        item_id = entry.get('item_id')
        passed = entry.get('passed')
        evidence = entry.get('evidence')
        if not isinstance(item_id, str) or item_id not in expected or item_id in by_id:
            raise ValueError('Checklist judgment contains an unknown or duplicate item ID')
        if type(passed) not in (bool, int) or passed not in (0, 1):
            raise ValueError(f'{item_id}: expected a boolean or 0/1 verdict')
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError(f'{item_id}: expected non-empty evidence')
        by_id[item_id] = {'passed': bool(passed), 'evidence': evidence.strip()[:300]}
    missing = expected - by_id.keys()
    if missing:
        raise ValueError(f'Checklist judgment is missing: {", ".join(sorted(missing))}')

    ordered = [{'item_id': item.item_id, 'dimension': item.dimension, **by_id[item.item_id]} for item in checklist]
    passed_count = sum(item['passed'] for item in ordered)
    return {
        'items': ordered,
        'passed_count': passed_count,
        'total_items': len(ordered),
        'pass_rate_pct': round(100 * passed_count / len(ordered), 2),
        'by_dimension_pct': {
            dimension: round(
                100 * sum(item['passed'] for item in ordered if item['dimension'] == dimension) / count, 2
            )
            for dimension, count in CHECKLIST_COUNTS.items()
        },
    }


def prepare_checklist_candidates(
    out_dir: Path, task_ids: list[str], checklists: dict[str, list[ChecklistItem]]
) -> list[Candidate]:
    def build(blind_id: str, deliverable: dict[str, Any], task: RealTaskSpec) -> tuple[str, bool]:
        return build_checklist_prompt(blind_id, deliverable, task, checklists[task.task_id])

    return prepare_candidates(out_dir, task_ids, system_prompt=CHECKLIST_SYSTEM_PROMPT, build_prompt=build)


def checklist_judgment_dir(out_dir: Path) -> Path:
    return out_dir / 'checklist' / 'judgments'


def load_checklist_results(out_dir: Path, task_ids: list[str]) -> dict[str, dict[str, Any]]:
    return load_judgments(out_dir, task_ids, judgment_dir=checklist_judgment_dir(out_dir))


def judge_checklist(
    candidates: list[Candidate],
    checklists: dict[str, list[ChecklistItem]],
    out_dir: Path,
    config: EvalConfig,
    rates: TokenRates,
    budget_usd: float,
    resume: bool,
    stop_on_error: bool,
) -> int:
    directory = checklist_judgment_dir(out_dir)
    if not resume and any((directory / f'{candidate.task_id}.json').exists() for candidate in candidates):
        raise ValueError('Output already contains checklist judgments for selected tasks. Use --resume')
    ledger = open_review_ledger(directory, config, rates, budget_usd)
    errors = 0
    for candidate in candidates:
        path = directory / f'{candidate.task_id}.json'
        if resume and path.is_file():
            saved = json.loads(path.read_bytes())
            if (
                saved.get('prompt_hash') == candidate.prompt_hash
                and saved.get('deliverable_hash') == candidate.deliverable_hash
            ):
                print(f'[CHK RESUME] {candidate.task_id}')
                continue
        checklist = checklists[candidate.task_id]
        try:
            if candidate.is_empty:
                raw = {
                    'items': [
                        {'item_id': item.item_id, 'passed': False, 'evidence': 'Empty deliverable package.'}
                        for item in checklist
                    ]
                }
                usage = {'cost_usd': 0.0, 'total_calls': 0}
            else:
                raw, usage = review_json(config, ledger, 'checklist', CHECKLIST_SYSTEM_PROMPT, candidate.prompt)
            result = score_checklist(checklist, raw)
            write_json(
                path,
                {
                    'task_id': candidate.task_id,
                    'blind_id': candidate.blind_id,
                    'judge_model': config.model,
                    'deliverable_hash': candidate.deliverable_hash,
                    'prompt_hash': candidate.prompt_hash,
                    'result': result,
                    'usage': usage,
                },
            )
        except BudgetExceededError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            errors += 1
            print(f'[CHK ERROR] {candidate.task_id}: {exc}', file=sys.stderr)
            if stop_on_error:
                break
        else:
            print(f"[CHK] {candidate.task_id}: {result['passed_count']}/{result['total_items']}")
    return int(errors > 0)


def aggregate_checklist_results(judgments: list[dict[str, Any]]) -> dict[str, Any]:
    if not judgments:
        return {'n': 0}
    results = [judgment['result'] for judgment in judgments]
    pass_rates = [row['pass_rate_pct'] for row in results]
    perfect_count = sum(row['passed_count'] == row['total_items'] for row in results)
    return {
        'n': len(results),
        'total_items': sum(row['total_items'] for row in results),
        'passed_items': sum(row['passed_count'] for row in results),
        'pass_rate_mean': mean(pass_rates),
        'pass_rate_std': stdev(pass_rates) if len(pass_rates) >= 2 else 0.0,
        'by_dimension_pct': {
            dim: mean(row['by_dimension_pct'][dim] for row in results) for dim in CHECKLIST_COUNTS
        },
        'perfect_count': perfect_count,
        'perfect_rate': 100 * perfect_count / len(results),
    }


def write_checklist_report(out_dir: Path, task_ids: list[str]) -> None:
    judgments = load_checklist_results(out_dir, task_ids)
    checked = list(judgments.values())
    reviewer = checked[0]['judge_model'] if checked else None
    slices = {
        'All': aggregate_checklist_results(checked),
        'Regime A': aggregate_checklist_results(
            [row for row in checked if not ALL_TASKS[row['task_id']].perturbations]
        ),
        'Regime B': aggregate_checklist_results(
            [row for row in checked if ALL_TASKS[row['task_id']].perturbations]
        ),
    }
    directory = out_dir / 'checklist'
    directory.mkdir(exist_ok=True)
    cost = round(sum(row['usage']['cost_usd'] for row in checked), 5)
    write_json(
        directory / 'checklist_summary.json',
        {
            'planned': len(task_ids),
            'judged': len(checked),
            'cost_usd': cost,
            'judge_model': reviewer,
            'by_regime': slices,
            'tasks': {tid: row['result'] for tid, row in judgments.items()},
        },
    )
    lines = [
        '# Atomic checklist blind review',
        '',
        f'Judged {len(checked)}/{len(task_ids)} selected tasks. Judge cost: ${cost:.5f}.',
        '',
        '| Regime | N | Chk (%) | Content (%) | Consistency (%) | Structure (%) | 12/12 Perfect (%) |',
        '|---|---:|---:|---:|---:|---:|---:|',
    ]
    for label, row in slices.items():
        if not row['n']:
            continue
        dims = row['by_dimension_pct']
        lines.append(
            f"| {label} | {row['n']} | {row['pass_rate_mean']:.1f} ± {row['pass_rate_std']:.1f} |"
            f" {dims['content_fidelity']:.1f} | {dims['consistency']:.1f} | {dims['structure_format']:.1f} |"
            f" {row['perfect_rate']:.1f} |"
        )
    (directory / 'checklist_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
