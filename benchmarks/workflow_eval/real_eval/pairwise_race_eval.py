"""Compare saved LazyMind deliverables with another agent using the original RACE rubric."""

import hashlib
import json
import math
import random
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from ..eval.budget import TokenRates, write_json
from ..eval.config import EvalConfig
from .blind_judge import (
    assert_no_system_leakage,
    open_review_ledger,
    render_blind_candidate_package,
    render_task_specification,
    review_json,
)
from .tasks import ALL_TASKS, RealTaskSpec

RACE_DIMS: tuple[str, ...] = (
    'comprehensiveness',
    'analysis_depth',
    'instruction_fidelity',
    'readability_organization',
)

PAIRWISE_RACE_SYSTEM_PROMPT = (
    'You are an independent, senior technical editor and domain reviewer conducting a strictly blind '
    'side-by-side quality comparison between two anonymous deliverable packages (Candidate A vs. '
    'Candidate B) produced for the exact same multi-stage writing/research/presentation/proposal task.\n'
    '\n'
    'Evaluate ONLY the intrinsic quality of the delivered content (NOT verbosity for its own sake) on '
    'FOUR 1-to-5 integer dimensions adapted from DeepResearch Bench (RACE, ICLR 2026) and '
    'LiveResearchBench DeepEval (2026):\n'
    '\n'
    '1. `comprehensiveness` (1-5): Breadth and completeness of relevant source-grounded facts, clauses, '
    'figures, and required deliverables (including visual/PNG metadata when required).\n'
    '2. `analysis_depth` (1-5): Reasoning granularity, concrete technical mechanisms, evidence-based '
    'synthesis, and insight density — penalizing vague boilerplate, shallow summaries, or hallucinated numbers.\n'
    '3. `instruction_fidelity` (1-5): Faithful adherence to ALL original and post-update user '
    'instructions, scope changes, and formatting constraints, with ZERO affirmative leakage of '
    'superseded/outdated figures or cross-artifact contradictions.\n'
    '   - Accept semantically equivalent prose formatting (e.g., "November 15, 2026" = "2026-11-15", '
    '"$0.08 per 1M" = "$0.08/1M").\n'
    '   - Explicit deprecation notices ("TLS 1.2 is deprecated and prohibited") are NOT stale leakage.\n'
    '4. `readability_organization` (1-5): Structural clarity, logical narrative flow, clean '
    'tables/headings/slide pacing, scannable formatting, and absence of stray placeholders or malformed dumps.\n'
    '\n'
    'GRADING RULES:\n'
    '- Score Candidate A and Candidate B independently on each of the 4 dimensions (1 = failed/empty, 2 = '
    'poor, 3 = adequate, 4 = good, 5 = excellent).\n'
    '- Then provide `preferred`: `"A"`, `"B"`, or `"Tie"` (use `"Tie"` if both candidates are genuinely '
    'indistinguishable in overall deliverable quality).\n'
    '- Do NOT favor Candidate A or Candidate B based on position or raw length alone; concise, accurate, '
    'contradiction-free prose beats bloated or contradictory text.\n'
    '- Deliverable-only text audit scope: raw PNG pixels are stripped into verified '
    '`valid_png_header=True/False` metadata and internal tool-call/execution traces are excluded; do NOT '
    'penalize either candidate for non-visible pixels or unshown tool logs.\n'
    'Return ONLY a single valid JSON object (no markdown fences, no extra text):\n'
    '{\n'
    '  "scores_a": {\n'
    '    "comprehensiveness": <int 1-5>,\n'
    '    "analysis_depth": <int 1-5>,\n'
    '    "instruction_fidelity": <int 1-5>,\n'
    '    "readability_organization": <int 1-5>\n'
    '  },\n'
    '  "scores_b": {\n'
    '    "comprehensiveness": <int 1-5>,\n'
    '    "analysis_depth": <int 1-5>,\n'
    '    "instruction_fidelity": <int 1-5>,\n'
    '    "readability_organization": <int 1-5>\n'
    '  },\n'
    '  "preferred": "A" | "B" | "Tie",\n'
    '  "rationale": "<2-3 concise sentences citing concrete differences between Candidate A and Candidate B>"\n'
    '}\n'
)


def build_pairwise_prompt(
    *,
    pair_id: str,
    order: str,
    deliv_a: dict[str, Any],
    deliv_b: dict[str, Any],
    task: RealTaskSpec,
    max_chars_per_candidate: int = 16000,
) -> tuple[str, bool, bool]:
    """Assemble strictly blinded side-by-side prompt for Candidate A vs Candidate B."""
    spec_text = render_task_specification(task, pairwise=True)
    txt_a, empty_a = render_blind_candidate_package(
        f'{pair_id}-A', deliv_a, task, max_total_chars=max_chars_per_candidate
    )
    txt_b, empty_b = render_blind_candidate_package(
        f'{pair_id}-B', deliv_b, task, max_total_chars=max_chars_per_candidate
    )
    prompt = (
        '# AUTHORITATIVE TASK SPECIFICATION\n\n'
        + spec_text
        + '\n\n==================================================\n'
        + '# CANDIDATE A (ANONYMOUS DELIVERABLE PACKAGE)\n'
        + '==================================================\n\n'
        + txt_a
        + '\n\n==================================================\n'
        + '# CANDIDATE B (ANONYMOUS DELIVERABLE PACKAGE)\n'
        + '==================================================\n\n'
        + txt_b
        + '\n\n==================================================\n'
        + 'Compare Candidate A and Candidate B strictly according to the 4 RACE content-quality dimensions '
        + 'and output ONLY the JSON object.'
    )
    assert_no_system_leakage(prompt, f'{pair_id}__{order}')
    return prompt, empty_a, empty_b


def validate_pairwise_payload(raw_obj: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for side in ('scores_a', 'scores_b'):
        sub = raw_obj.get(side)
        if not isinstance(sub, dict):
            raise ValueError(f"Missing '{side}' object in pairwise JSON: {str(raw_obj)[:200]}")
        cleaned: dict[str, int] = {}
        for dim in RACE_DIMS:
            if dim not in sub:
                raise ValueError(f"Missing dimension '{dim}' in '{side}': {sub}")
            v = int(round(float(sub[dim])))
            if v < 1 or v > 5:
                raise ValueError(f'Score out of [1,5] for {side}.{dim}: {v}')
            cleaned[dim] = v
        out[side] = cleaned
    pref_raw = str(raw_obj.get('preferred') or '').strip().lower()
    if pref_raw in ('a', 'candidate a'):
        pref = 'A'
    elif pref_raw in ('b', 'candidate b'):
        pref = 'B'
    elif pref_raw in ('tie', 'draw', 'equal', 'neither'):
        pref = 'Tie'
    else:
        raise ValueError(f"Invalid 'preferred' verdict: {raw_obj.get('preferred')!r}")
    out['preferred'] = pref
    out['sum_a'] = sum(out['scores_a'].values())
    out['sum_b'] = sum(out['scores_b'].values())
    out['rationale'] = str(raw_obj.get('rationale') or '').strip()[:1000]
    return out


def combine_swapped_pair(ab: dict[str, Any], ba: dict[str, Any], tie_threshold: float = 1.0) -> dict[str, Any]:
    """Merge AB (A=anchor, B=opponent) and BA (A=opponent, B=anchor) judgments.

    Implements BOTH:
      1. DeepEval Sec. 4.2 score-based outcome: average swapped scores across the 4 RACE dims
         (range 4-20 each); Win if diff > tie_threshold, Loss if diff < -tie_threshold, else Tie.
      2. Strict position-invariant verdict outcome: Win iff anchor wins both orders or wins 1 & ties 1;
         Loss iff opponent wins both or wins 1 & ties 1; Tie if both tie or AB/BA contradict (order_flip).
    """
    anc_dims: dict[str, float] = {}
    opp_dims: dict[str, float] = {}
    delta_dims: dict[str, float] = {}
    for d in RACE_DIMS:
        a_score = 0.5 * (ab['scores_a'][d] + ba['scores_b'][d])
        o_score = 0.5 * (ab['scores_b'][d] + ba['scores_a'][d])
        anc_dims[d] = round(a_score, 3)
        opp_dims[d] = round(o_score, 3)
        delta_dims[d] = round(a_score - o_score, 3)

    anc_total = round(sum(anc_dims.values()), 3)
    opp_total = round(sum(opp_dims.values()), 3)
    score_diff = round(anc_total - opp_total, 3)
    if score_diff > tie_threshold:
        score_outcome = 'win'
    elif score_diff < -tie_threshold:
        score_outcome = 'loss'
    else:
        score_outcome = 'tie'

    # Map AB / BA verdicts into anchor-centric space: anchor | opponent | tie
    v_ab = 'anchor' if ab['preferred'] == 'A' else ('opponent' if ab['preferred'] == 'B' else 'tie')
    v_ba = 'anchor' if ba['preferred'] == 'B' else ('opponent' if ba['preferred'] == 'A' else 'tie')
    order_flip = (v_ab == 'anchor' and v_ba == 'opponent') or (v_ab == 'opponent' and v_ba == 'anchor')
    if v_ab == v_ba:
        verdict_outcome = 'win' if v_ab == 'anchor' else ('loss' if v_ab == 'opponent' else 'tie')
    elif order_flip:
        verdict_outcome = 'tie'
    elif 'anchor' in (v_ab, v_ba):
        verdict_outcome = 'win'
    else:
        verdict_outcome = 'loss'

    return {
        'anchor_dims': anc_dims,
        'opponent_dims': opp_dims,
        'delta_dims': delta_dims,
        'anchor_total_20': anc_total,
        'opponent_total_20': opp_total,
        'score_diff': score_diff,
        'score_outcome': score_outcome,
        'verdict_ab': v_ab,
        'verdict_ba': v_ba,
        'verdict_outcome': verdict_outcome,
        'position_consistent': not order_flip,
        'exact_order_agreement': v_ab == v_ba,
    }


def _paired_permutation_p(diffs: list[float], n_perm: int = 10000, seed: int = 2027) -> float:
    """Exact (when len<=14) or Monte Carlo two-sided paired sign-flip permutation p-value."""
    nz = [d for d in diffs if abs(d) > 1e-12]
    n = len(nz)
    if n == 0:
        return 1.0
    obs = abs(sum(nz))
    if n <= 14:
        total = 1 << n
        ge = 0
        for mask in range(total):
            s = 0.0
            for i, d in enumerate(nz):
                s += d if (mask & (1 << i)) else -d
            if abs(s) >= obs - 1e-12:
                ge += 1
        return ge / total
    rng = random.Random(seed)
    ge = 0
    for _ in range(n_perm):
        s = sum(d if rng.random() < 0.5 else -d for d in nz)
        if abs(s) >= obs - 1e-12:
            ge += 1
    return (ge + 1) / (n_perm + 1)


def sign_test_exact_p(wins: int, losses: int) -> float:
    """Exact two-sided binomial sign test p-value for decisive wins vs losses (ties excluded)."""
    n = wins + losses
    if n == 0:
        return 1.0
    k = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2**n)
    return min(1.0, 2.0 * tail)


@dataclass(frozen=True)
class Pair:
    task_id: str
    pair_id: str
    prompts: dict[str, str]
    both_empty: bool


def load_bundle(path: Path, task: RealTaskSpec) -> dict[str, Any]:
    bundle = json.loads(path.read_bytes())
    if not isinstance(bundle, dict) or bundle.get('task_id') != task.task_id:
        raise ValueError(f'{path.name}: expected a deliverable bundle for {task.task_id}')
    artifacts = bundle.get('artifacts')
    workspace = bundle.get('workspace_extra_texts', {})
    if not isinstance(artifacts, dict) or not isinstance(workspace, dict):
        raise ValueError(f'{path.name}: artifacts and workspace_extra_texts must be JSON objects')
    return {
        'artifacts': artifacts,
        'workspace_extra_texts': workspace,
        'required_final_slots': task.scoring.final_required_slots,
        'primary_deliverable_slots': task.scoring.content_check_slots or task.scoring.final_required_slots,
    }


def prepare_pairs(
    local_deliverables: Path, other_deliverables: Path, task_ids: list[str], *, require_all: bool
) -> list[Pair]:
    if not local_deliverables.is_dir() or not other_deliverables.is_dir():
        raise ValueError('Pairwise comparison requires two existing deliverables directories')
    pairs = []
    missing = []
    for tid in task_ids:
        left_file = local_deliverables / f'{tid}__lazymind_full.json'
        right_files = [path for path in other_deliverables.glob(f'{tid}__*.json') if path.is_file()]
        bare = other_deliverables / f'{tid}.json'
        if bare.is_file():
            right_files.append(bare)
        if not left_file.is_file() or not right_files:
            missing.append(tid)
            continue
        if len(right_files) != 1:
            raise ValueError(f'{tid}: provide exactly one opposing bundle')
        task = ALL_TASKS[tid]
        left, right = load_bundle(left_file, task), load_bundle(right_files[0], task)
        package = json.dumps([tid, left, right], ensure_ascii=False, sort_keys=True)
        pair_id = 'PAIR-' + hashlib.sha256(package.encode()).hexdigest()[:12].upper()
        ab, empty_left, empty_right = build_pairwise_prompt(
            pair_id=pair_id, order='AB', deliv_a=left, deliv_b=right, task=task
        )
        ba, _, _ = build_pairwise_prompt(pair_id=pair_id, order='BA', deliv_a=right, deliv_b=left, task=task)
        pairs.append(Pair(tid, pair_id, {'AB': ab, 'BA': ba}, empty_left and empty_right))
    if require_all and missing:
        raise ValueError('Missing a candidate for: ' + ', '.join(missing))
    if not pairs:
        raise ValueError('The two directories contain no matching task deliverables')
    return pairs


def pair_statistics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {'n': 0}
    n = len(rows)
    sw, st, sl = (sum(row['score_outcome'] == value for row in rows) for value in ('win', 'tie', 'loss'))
    vw, vt, vl = (sum(row['verdict_outcome'] == value for row in rows) for value in ('win', 'tie', 'loss'))
    diffs = [row['score_diff'] for row in rows]
    return {
        'n': n,
        'score_wtl': [sw, st, sl],
        'verdict_wtl': [vw, vt, vl],
        'score_win_rate': sw / n,
        'verdict_win_rate': vw / n,
        'decisive_score_win_rate': sw / (sw + sl) if sw + sl else None,
        'decisive_verdict_win_rate': vw / (vw + vl) if vw + vl else None,
        'score_sign_p': sign_test_exact_p(sw, sl),
        'verdict_sign_p': sign_test_exact_p(vw, vl),
        'position_consistent_rate': mean(row['position_consistent'] for row in rows),
        'mean_lazymind_20': mean(row['anchor_total_20'] for row in rows),
        'mean_other_20': mean(row['opponent_total_20'] for row in rows),
        'mean_score_diff': mean(diffs),
        'std_score_diff': stdev(diffs) if n >= 2 else 0.0,
        'perm_p': _paired_permutation_p(diffs),
        'delta_dims': {dim: mean(row['delta_dims'][dim] for row in rows) for dim in RACE_DIMS},
    }


def save_pairwise_summary(out_dir: Path, pairs: list[Pair], rows: list[dict[str, Any]]) -> None:
    slices = {
        'All': pair_statistics(rows),
        'Regime A': pair_statistics([row for row in rows if not ALL_TASKS[row['task_id']].perturbations]),
        'Regime B': pair_statistics([row for row in rows if ALL_TASKS[row['task_id']].perturbations]),
    }
    write_json(
        out_dir / 'pairwise_summary.json',
        {
            'planned_pairs': len(pairs),
            'complete_pairs': len(rows),
            'tie_threshold': 1.0,
            'total_cost_usd': round(sum(row['cost_usd'] for row in rows), 5),
            'by_regime': slices,
            'pairs': rows,
        },
    )
    lines = [
        '# LazyMind pairwise blind review',
        '',
        f'Completed {len(rows)}/{len(pairs)} matched pairs.',
        'Both review orders must be available for a pair to count.',
        '',
        '| Tasks | N | Score W/T/L | Strict verdict W/T/L | Decisive win | Mean Δ (/20) | Position consistent |',
        '|---|---:|---|---|---:|---:|---:|',
    ]
    for label, row in slices.items():
        if row['n'] == 0:
            continue
        score_wtl = ' / '.join(map(str, row['score_wtl']))
        verdict_wtl = ' / '.join(map(str, row['verdict_wtl']))
        decisive = row['decisive_score_win_rate']
        decisive_label = f'{decisive:.1%}' if decisive is not None else '—'
        lines.append(
            f"| {label} | {row['n']} | {score_wtl} | {verdict_wtl} | {decisive_label} |"
            f" {row['mean_score_diff']:+.2f} | {row['position_consistent_rate']:.1%} |"
        )
    (out_dir / 'pairwise_summary.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f'Results: {out_dir / "pairwise_summary.md"}')


def run_pairwise(
    pairs: list[Pair],
    out_dir: Path,
    config: EvalConfig,
    rates: TokenRates,
    budget_usd: float,
    resume: bool,
) -> None:
    judgment_dir = out_dir / 'judgments'
    if not resume and any((judgment_dir / f'{pair.task_id}__AB.json').is_file() for pair in pairs):
        raise ValueError('Output already contains pairwise judgments. Use --resume')
    ledger = open_review_ledger(judgment_dir, config, rates, budget_usd)
    rows = []
    try:
        for pair in pairs:
            judgments = {}
            costs = []
            for order, prompt in pair.prompts.items():
                path = judgment_dir / f'{pair.task_id}__{order}.json'
                prompt_hash = hashlib.sha256((PAIRWISE_RACE_SYSTEM_PROMPT + prompt).encode()).hexdigest()
                cached = json.loads(path.read_bytes()) if resume and path.is_file() else {}
                if cached.get('prompt_hash') == prompt_hash:
                    verdict = cached
                else:
                    if pair.both_empty:
                        ones = dict.fromkeys(RACE_DIMS, 1)
                        payload = {
                            'scores_a': ones,
                            'scores_b': ones,
                            'preferred': 'Tie',
                            'rationale': 'Both deliverable packages are empty.',
                        }
                        usage = {'cost_usd': 0.0, 'total_calls': 0}
                    else:
                        payload, usage = review_json(
                            config, ledger, 'pairwise', PAIRWISE_RACE_SYSTEM_PROMPT, prompt
                        )
                    verdict = {
                        'pair_id': pair.pair_id,
                        'order': order,
                        'prompt_hash': prompt_hash,
                        'result': validate_pairwise_payload(payload),
                        'usage': usage,
                    }
                    write_json(path, verdict)
                judgments[order] = verdict['result']
                costs.append(verdict['usage']['cost_usd'])
            result = combine_swapped_pair(judgments['AB'], judgments['BA'])
            rows.append({'task_id': pair.task_id, 'pair_id': pair.pair_id, 'cost_usd': sum(costs), **result})
            print(f"[PAIRWISE] {pair.task_id}: {result['score_outcome']} / {result['verdict_outcome']}")
    finally:
        save_pairwise_summary(out_dir, pairs, rows)
