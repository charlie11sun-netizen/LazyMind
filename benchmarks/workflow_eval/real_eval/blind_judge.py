"""Run the original four-dimensional blind review on saved LazyMind deliverables."""

import functools
import hashlib
import json
import re
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..eval.budget import BudgetLedger, TokenRates, write_json
from ..eval.config import EvalConfig
from ..eval.llm import LLMClient, UsageTracker
from .tasks import ALL_TASKS, RealTaskSpec
from .workflow_spec import WorkflowSpec, load_workflow_spec

FORBIDDEN_LEAK_TOKENS = ('lazymind_full',)

RUBRIC_DIMS: tuple[str, ...] = (
    'revision_fidelity',
    'structural_compliance',
    'cross_artifact_coherence',
    'technical_specificity',
)

JUDGE_SYSTEM_PROMPT = (
    'You are an independent, rigorous technical reviewer evaluating deliverables produced by an anonymous '
    'workflow system for a multi-stage enterprise/research task.\n'
    '\n'
    'You MUST score the candidate deliverable package objectively on four 1-to-5 integer dimensions, plus '
    'two boolean verdicts, strictly based on the provided Task Specification (including all mid-run '
    'updates) and the Candidate Deliverables.\n'
    '\n'
    '### Scoring Scale (1–5 integers)\n'
    '- **5 (Excellent)**: Fully satisfies every requirement and post-update constraint with concrete, '
    'source-grounded precision; clean structure and complete cross-artifact consistency; zero '
    'superseded/stale assertions.\n'
    '- **4 (Good)**: Satisfies all core requirements and updates accurately with only minor stylistic, '
    'detail, or secondary-slot imperfections.\n'
    '- **3 (Adequate / Partial)**: Captures the main intent but omits a required item, shows noticeable '
    'inconsistency across artifacts, or leaves minor format/structural gaps.\n'
    '- **2 (Poor)**: Major missing deliverables, significant factual errors or stale superseded figures '
    'presented as current truth, or broken structure.\n'
    '- **1 (Failed / Empty)**: Missing primary deliverables, completely off-route/incomplete, or severe '
    'factual/constraint breakdown.\n'
    '\n'
    '### Four Evaluation Dimensions\n'
    '1. `revision_fidelity` (1-5): Are all original and post-perturbation requirements/numbers/clauses '
    'faithfully applied everywhere in the final deliverable, with ZERO affirmative leakage of superseded '
    'figures or outdated policies?\n'
    '   - **CRITICAL EQUIVALENCE RULES**:\n'
    '     a) Accept semantically equivalent surface formatting (e.g., "November 15, 2026" = "2026-11-15", '
    '"$0.08 per 1M" = "$0.08/1M", "RPO of no more than 5 minutes" / "RPO ≤ 5 min" = "RPO<=5min", "1.8 '
    'milliseconds" = "1.8ms", "at least 500 QPS" = "QPS>=500"). Do NOT penalize natural prose formatting '
    'when the exact quantitative/date fact is preserved.\n'
    '     b) Distinguish **affirmative stale leakage** from **explicit deprecation/prohibition '
    'statements**: writing "TLS 1.2 is deprecated and strictly prohibited; all traffic uses TLS 1.3 + '
    'mTLS" is NOT stale leakage. By contrast, presenting an old metric (e.g., 420 QPS or 38ms when '
    'updated to 850 QPS / 21ms, or 99.95% when upgraded to 99.99%) as the current spec IS stale leakage.\n'
    '2. `structural_compliance` (1-5): Are all required final deliverables present in proper format '
    '(e.g., required number of HTML slides & aligned speaker notes, required chapter count and Markdown '
    'structure, valid generated PNG image count when required, clean tables/sections without stray '
    'placeholders unless explicitly instructed like `[TBD: ...]`)?\n'
    '3. `cross_artifact_coherence` (1-5): Are the delivered post-update final deliverables and their '
    'accompanying refreshed artifacts (outline, image manifests/prompts, validation reports, and final '
    'deliverable text) mutually consistent without contradicting each other?\n'
    '4. `technical_specificity` (1-5): Does the deliverable provide concrete, source-grounded numbers, '
    'mechanisms, and technical details drawn faithfully from the input corpus, without hallucinating '
    'unprovided measurements, fake approvals, or vague boilerplate?\n'
    '\n'
    '### Boolean Verdicts\n'
    '- `semantic_pass` (true/false): True if and only if the candidate produced all required final '
    'deliverables AND semantically satisfies all user requirements and post-update constraints without '
    'affirmative stale leakage or major structural failure.\n'
    '- `stale_semantic_leak` (true/false): True if and only if the final deliverable affirmatively '
    'presents superseded/outdated figures or deprecated policies as current truth (false if clean or if '
    'outdated items are mentioned only as explicitly deprecated/replaced).\n'
    '\n'
    '### Deliverable-Only Audit Scope\n'
    '- You receive ONLY the final anonymized deliverable artifacts (raw PNG binary pixels are replaced '
    'with verified `valid_png_header=True/False` metadata; internal tool-call logs and workflow execution '
    'traces are intentionally excluded and graded separately). For mid-run update tasks, pre-update '
    'intermediate slots from intentionally preserved upstream stages are excluded symmetrically across '
    'all systems by design; judge strictly on the delivered post-update/final artifacts and metadata—do '
    'NOT penalize a candidate for omitted execution logs, unshown tool-call traces, non-visible PNG '
    'pixels, or excluded preserved-stage intermediate slots.\n'
    '### Output Format\n'
    'Return ONLY a single valid JSON object (no markdown fences, no extra text) with exact keys:\n'
    '{\n'
    '  "revision_fidelity": <int 1-5>,\n'
    '  "structural_compliance": <int 1-5>,\n'
    '  "cross_artifact_coherence": <int 1-5>,\n'
    '  "technical_specificity": <int 1-5>,\n'
    '  "semantic_pass": <bool>,\n'
    '  "stale_semantic_leak": <bool>,\n'
    '  "brief_rationale": "<2-3 concise sentences citing exact observed evidence>"\n'
    '}\n'
)


def _is_binary_png_string(s: str) -> bool:
    if not isinstance(s, str):
        return False
    head = s[:64]
    if head.startswith(('data:image/png;base64,', 'data:image/jpeg;base64,', 'iVBORw0KGgo')):
        return True
    if ('\ufffdPNG' in head or '\x89PNG' in head) and 'IHDR' in s[:128]:
        return True
    return False


def sanitize_artifact_value(val: Any, *, max_str_chars: int = 12000) -> Any:
    """Strip raw binary/base64 image payloads into compact metadata and keep text lossless."""
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        if _is_binary_png_string(val):
            has_iend = 'IEND' in val[-64:] or val.startswith(('data:image/', 'iVBORw0KGgo'))
            return f'[PNG image artifact: valid_png_header=True, complete={has_iend}, payload_chars={len(val)}]'
        if len(val) > max_str_chars:
            keep_head = int(max_str_chars * 0.75)
            keep_tail = max_str_chars - keep_head
            return (
                val[:keep_head]
                + f'\n... [truncated {len(val) - max_str_chars} middle chars] ...\n'
                + val[-keep_tail:]
            )
        return val
    if isinstance(val, list):
        return [sanitize_artifact_value(x, max_str_chars=max_str_chars) for x in val]
    if isinstance(val, dict):
        if val.get('type') == 'image_png' or ('valid_png' in val and len(val) <= 6):
            is_valid = bool(val.get('valid_png', False))
            parts = [f'valid_png_header={is_valid}', f'complete={is_valid}']
            if val.get('filename'):
                parts.append(f"filename={val['filename']}")
            if val.get('bytes') is not None:
                parts.append(f"bytes={val['bytes']}")
            return f"[PNG image artifact: {', '.join(parts)}]"
        if 'text' in val and isinstance(val['text'], str):
            return {
                k: sanitize_artifact_value(v, max_str_chars=max_str_chars)
                for k, v in val.items()
                if k not in ('content_base64', '__file_base64', 'sha256')
            }
        out: dict[str, Any] = {}
        for k, v in val.items():
            if k in ('content_base64', '__file_base64'):
                if isinstance(v, str):
                    out[k] = f'[base64_payload_omitted: {len(v)} chars]'
                continue
            out[k] = sanitize_artifact_value(v, max_str_chars=max_str_chars)
        return out
    return str(val)


def render_task_specification(task: RealTaskSpec, *, pairwise: bool = False) -> str:
    """Build the authoritative post-perturbation task specification for the judge."""
    if pairwise:
        lines = [
            f'# Task: {task.task_id} — {task.title}',
            f'Workflow Domain: {task.workflow_id}',
            '',
            '## Original User Request',
            task.user_request.strip(),
        ]
    else:
        lines = [
            f'Task ID: {task.task_id} | Workflow Domain: {task.workflow_id} | Title: {task.title}',
            '',
            '## Initial User Request',
            task.user_request.strip(),
        ]
    if task.clarification_values:
        lines += [
            '',
            '## User Clarifications / Parameters',
            json.dumps(task.clarification_values, ensure_ascii=False, indent=2),
        ]

    corpus_by_fname: dict[str, str] = {}
    fname_labels: dict[str, str] = {}
    for slot_id, (fname, txt) in task.external_materials.items():
        corpus_by_fname[fname] = txt
        fname_labels[fname] = f'{slot_id} ({fname})'
    for fname, txt in task.fixture_files.items():
        corpus_by_fname[fname] = txt
        fname_labels.setdefault(fname, fname)
    for pert in task.perturbations:
        for fname, txt in pert.corpus_updates.items():
            corpus_by_fname[fname] = txt
            fname_labels.setdefault(fname, fname)

    if task.perturbations:
        lines += [
            '',
            '## Mid-Run Authoritative User Updates (Chronological — LATER UPDATES SUPERSEDE EARLIER ONES)',
        ]
        for idx, pert in enumerate(task.perturbations, 1):
            lines.append(f'{idx}. [Update {pert.perturbation_id}] {pert.user_message.strip()}')

    if corpus_by_fname:
        lines += ['', '## Authoritative Source Corpus (Final Post-Update Ground Truth)']
        for fname, txt in corpus_by_fname.items():
            label = fname_labels.get(fname, fname)
            clipped = txt.strip()
            if len(clipped) > 4000:
                clipped = (
                    clipped[:3200] + f'\n... [corpus clipped {len(clipped) - 4000} chars] ...\n' + clipped[-800:]
                )
            lines += [f'### Source: {label}', clipped, '']
    sc = task.scoring
    lines += [
        '## Deliverable Requirements Summary' if pairwise else '## Objective Deliverable Contract Checklist',
        f'- Required final artifact slots: {sc.final_required_slots}',
    ]
    if sc.min_list_items:
        lines.append(f'- Minimum list item counts: {sc.min_list_items}')
    if sc.require_valid_png_slots:
        lines.append(f'- Slots requiring valid generated PNG images: {sc.require_valid_png_slots}')
    if not pairwise and sc.required_tokens_after_update:
        lines.append(
            '- Key post-update facts/terms that must appear (semantically equivalent formatting is acceptable): '
            f'{sc.required_tokens_after_update}'
        )
    if not pairwise and sc.forbidden_stale_tokens:
        lines.append(
            '- Superseded/outdated figures/terms that MUST NOT be presented affirmatively as current truth '
            f'(explicit deprecation/prohibition statements are acceptable): {sc.forbidden_stale_tokens}'
        )
    return '\n'.join(lines)


@functools.lru_cache(maxsize=32)
def _cached_workflow_spec(workflow_id: str) -> WorkflowSpec:
    return load_workflow_spec(workflow_id)


def get_preserved_upstream_nonrequired_slots(task: RealTaskSpec) -> set[str]:
    """Return non-required, unpatched intermediate slots produced exclusively by
    `expected_preserved_steps` in Regime B tasks.

    Purely a function of `(task, workflow_spec)` — identical and strictly blind across
    all evaluated systems. Prevents selectively preserved pre-patch intermediate notes
    (e.g., `requirement_analysis`, `material_clarification`, `writing_task`,
    `target_document`) from triggering false-positive stale/incoherence penalties when
    the final post-update deliverables are clean.
    """
    if not task.perturbations:
        return set()
    wf = _cached_workflow_spec(task.workflow_id)
    pres_steps: set[str] = set()
    ref_steps: set[str] = set()
    patched_slots: set[str] = set()
    deleted_slots: set[str] = set()
    for pert in task.perturbations:
        pres_steps |= set(pert.expected_preserved_steps)
        ref_steps |= set(pert.expected_refreshed_steps)
        patched_slots |= set(pert.core_patch_slots.keys()) | set(pert.core_rollback_slots.keys())
        deleted_slots |= set(pert.core_delete_slots)
    pres_slots: set[str] = set()
    ref_slots: set[str] = set()
    for sid in pres_steps:
        if sid in wf.steps:
            pres_slots |= set(wf.steps[sid].all_output_slots)
    for sid in ref_steps:
        if sid in wf.steps:
            ref_slots |= set(wf.steps[sid].all_output_slots)
    req_slots = (
        set(task.scoring.final_required_slots)
        | set(task.scoring.require_valid_png_slots)
        | set(task.scoring.content_check_slots)
    )
    # Retain explicit routing-gate flags unless deleted by a mid-run perturbation (e.g. P3 skip_background_images)
    routing_flags = {'skip_background_images'} - deleted_slots
    return (pres_slots - ref_slots) - req_slots - patched_slots - routing_flags


def render_blind_candidate_package(
    blind_id: str,
    deliverable: dict[str, Any],
    task: RealTaskSpec,
    *,
    max_total_chars: int = 28000,
    exclude_preserved_upstream: bool = False,
) -> tuple[str, bool]:
    """Render candidate artifacts into a strictly blinded text package.

    Returns (rendered_text, is_empty).
    """
    raw_arts = deliverable.get('artifacts') or {}
    ws = deliverable.get('workspace_extra_texts') or {}
    if not raw_arts and not ws:
        return (
            f'Candidate ID: {blind_id}\n\n[EMPTY DELIVERABLE PACKAGE — NO ARTIFACTS PRODUCED]',
            True,
        )

    primary = list(deliverable.get('primary_deliverable_slots') or [])
    required = list(deliverable.get('required_final_slots') or task.scoring.final_required_slots or [])
    png_slots = list(task.scoring.require_valid_png_slots or [])
    must_render = set(primary) | set(required) | set(png_slots)
    excl: set[str] = set()
    if exclude_preserved_upstream and task.perturbations:
        excl = get_preserved_upstream_nonrequired_slots(task) - must_render
        arts = {k: v for k, v in raw_arts.items() if k not in excl}
    else:
        arts = raw_arts
    ordered_slots: list[str] = []
    for s in primary + required + png_slots:
        if s in arts and s not in ordered_slots:
            ordered_slots.append(s)
    supporting_priority = [
        'outline_document',
        'deck_outline',
        'slide_outline',
        'outline',
        'effective_outline',
        'data_analysis_document',
        'experiment_document',
        'peer_review_document',
        'revise_document_document',
        'revision_fact_check_document',
        'validation_report',
        'validation_summary',
        'disqualification_items',
        'image_manifest',
        'background_images',
        'architecture_image',
        'effect_images',
    ]
    for s in supporting_priority:
        if s in arts and s not in ordered_slots:
            ordered_slots.append(s)
    for s in sorted(arts.keys()):
        if s not in ordered_slots:
            ordered_slots.append(s)

    present_required = [s for s in required if s in arts and arts[s] not in (None, '', [], {})]
    missing_required = [s for s in required if s not in present_required]

    lines: list[str] = [
        f'Candidate ID: {blind_id}',
        f'Produced Artifact Slots ({len(arts)}): {sorted(arts.keys())}',
        f'Required Slots Present ({len(present_required)}/{len(required)}): {present_required}',
        f'Required Slots Missing: {missing_required}',
    ]
    if excl:
        lines.append(
            'Note: Pre-update intermediate slots from intentionally preserved upstream stages '
            'are omitted symmetrically for all candidates.'
        )
    lines.append('')
    used_chars = sum(len(x) for x in lines)

    for idx, slot in enumerate(ordered_slots):
        is_primary = slot in primary
        is_req = slot in required
        is_png = slot in png_slots
        is_must = slot in must_render
        slot_cap = 9000 if is_primary else (3500 if (is_req or is_png) else 1200)
        remaining = max_total_chars - used_chars
        if remaining < 400 and not is_must:
            lines.append(
                f'### Slot `{slot}`: [omitted due to prompt budget;'
                f" present={arts[slot] not in (None, '', [], {})}]"
            )
            continue
        if is_must:
            rem_png = sum(1 for s in ordered_slots[idx + 1:] if s in png_slots)
            rem_txt = sum(1 for s in ordered_slots[idx + 1:] if s in must_render and s not in png_slots)
            reserve = rem_png * 1000 + rem_txt * 2200
            floor_cap = 1200 if is_png else 1800
            effective_cap = min(slot_cap, max(floor_cap, remaining - reserve - 200))
        else:
            effective_cap = min(slot_cap, max(600, remaining - 200))
        cleaned = sanitize_artifact_value(arts[slot], max_str_chars=effective_cap)
        if isinstance(cleaned, str):
            rendered = cleaned
        else:
            rendered = json.dumps(cleaned, ensure_ascii=False, indent=2)
        if len(rendered) > effective_cap:
            keep_h = int(effective_cap * 0.75)
            keep_t = effective_cap - keep_h
            rendered = (
                rendered[:keep_h]
                + f'\n... [clipped {len(rendered) - effective_cap} chars] ...\n'
                + rendered[-keep_t:]
            )
        tag = 'PRIMARY' if is_primary else ('REQUIRED' if is_req else 'SUPPORTING')
        list_note = f', list_len={len(arts[slot])}' if isinstance(arts[slot], list) else ''
        block = f'### Slot `{slot}` [{tag}{list_note}]\n{rendered}\n'
        lines.append(block)
        used_chars += len(block)

    if ws:
        lines.append('### Workspace Extra Files (Fallback Outputs)')
        for fname, txt in sorted(ws.items()):
            remaining = max_total_chars - used_chars
            if remaining < 300:
                break
            cap = min(4000, remaining - 100)
            cleaned_ws = sanitize_artifact_value(txt, max_str_chars=cap)
            block = f'#### Workspace File `{fname}`\n{cleaned_ws}\n'
            lines.append(block)
            used_chars += len(block)
    rendered_text = '\n'.join(lines)
    for s in must_render:
        if s in arts and f'### Slot `{s}`: [omitted due to prompt budget' in rendered_text:
            raise AssertionError(f'Required/PNG slot `{s}` was omitted due to prompt budget for {blind_id}')
    return rendered_text, False


def build_judge_user_prompt(blind_id: str, deliverable: dict[str, Any], task: RealTaskSpec) -> tuple[str, bool]:
    """Assemble full blinded user message and assert zero system-identity leakage."""
    spec_text = render_task_specification(task)
    cand_text, is_empty = render_blind_candidate_package(
        blind_id, deliverable, task, exclude_preserved_upstream=True
    )
    prompt = (
        '# TASK SPECIFICATION\n\n'
        + spec_text
        + '\n\n---\n\n# ANONYMOUS CANDIDATE DELIVERABLE PACKAGE\n\n'
        + cand_text
        + '\n\n---\nEvaluate the candidate package above strictly according to the rubric and output ONLY the JSON'
        ' object.'
    )
    assert_no_system_leakage(prompt, blind_id)
    return prompt, is_empty


def assert_no_system_leakage(prompt: str, candidate_id: str) -> None:
    for token in FORBIDDEN_LEAK_TOKENS:
        if token in prompt.lower():
            raise ValueError(f'Blinding violation for {candidate_id}: a system identifier appears in the prompt')


def extract_json_object(raw_text: str) -> dict[str, Any]:
    s = (raw_text or '').strip()
    if s.startswith('```'):
        s = re.sub(r'^```(?:json)?\s*', '', s, flags=re.IGNORECASE)
        s = re.sub(r'\s*```$', '', s)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = s.find('{')
    end = s.rfind('}')
    if start != -1 and end > start:
        try:
            obj = json.loads(s[start:end + 1])
        except json.JSONDecodeError:
            raise ValueError('Judge response is not a valid JSON object') from None
        if isinstance(obj, dict):
            return obj
    raise ValueError('Judge response is not a valid JSON object')


def validate_judgment_payload(raw_obj: dict[str, Any]) -> dict[str, Any]:
    scores = {}
    for key in RUBRIC_DIMS:
        value = raw_obj.get(key)
        if type(value) is not int or not 1 <= value <= 5:
            raise ValueError(f'Judge dimension {key} must be an integer from 1 to 5')
        scores[key] = value
    for key in ('semantic_pass', 'stale_semantic_leak'):
        value = raw_obj.get(key)
        if not isinstance(value, bool):
            raise ValueError(f'Judge verdict {key} must be a boolean')
        scores[key] = value
    rationale = raw_obj.get('brief_rationale')
    if not isinstance(rationale, str) or not rationale.strip():
        raise ValueError('Judge response must include a rationale')
    scores['brief_rationale'] = rationale.strip()[:1000]
    scores['overall_1_to_5'] = round(sum(scores[key] for key in RUBRIC_DIMS) / len(RUBRIC_DIMS), 3)
    return scores


@dataclass(frozen=True)
class Candidate:
    task_id: str
    blind_id: str
    deliverable_hash: str
    prompt_hash: str
    prompt: str
    is_empty: bool


def prepare_candidates(
    out_dir: Path,
    task_ids: list[str],
    *,
    system_prompt: str = JUDGE_SYSTEM_PROMPT,
    build_prompt: Callable[[str, dict[str, Any], RealTaskSpec], tuple[str, bool]] = build_judge_user_prompt,
) -> list[Candidate]:
    candidates = []
    for task_id in task_ids:
        deliverable = out_dir / 'deliverables' / f'{task_id}__lazymind_full.json'
        payload = deliverable.read_bytes()
        task = ALL_TASKS[task_id]
        parsed = json.loads(payload)
        if parsed.get('task_id') != task_id:
            raise ValueError(f'{task_id}: saved deliverable identifies a different task')
        blind_id = 'CAND-' + uuid4().hex[:12].upper()
        prompt, is_empty = build_prompt(blind_id, parsed, task)
        fingerprint = hashlib.sha256((system_prompt + prompt.replace(blind_id, 'CAND')).encode()).hexdigest()
        candidates.append(
            Candidate(task_id, blind_id, hashlib.sha256(payload).hexdigest(), fingerprint, prompt, is_empty)
        )
    return candidates


def load_judgments(
    out_dir: Path, task_ids: list[str], *, judgment_dir: Path | None = None
) -> dict[str, dict[str, Any]]:
    directory = judgment_dir if judgment_dir is not None else out_dir / 'judgments'
    judgments = {}
    for task_id in task_ids:
        result = directory / f'{task_id}.json'
        deliverable = out_dir / 'deliverables' / f'{task_id}__lazymind_full.json'
        if result.is_file() and deliverable.is_file():
            saved = json.loads(result.read_bytes())
            if saved.get('deliverable_hash') == hashlib.sha256(deliverable.read_bytes()).hexdigest():
                judgments[task_id] = saved
    return judgments


def open_review_ledger(directory: Path, config: EvalConfig, rates: TokenRates, budget_usd: float) -> BudgetLedger:
    directory.mkdir(parents=True, exist_ok=True)
    settings_path = directory / 'settings.json'
    settings = {
        'model': config.model,
        'endpoint_hash': hashlib.sha256((config.base_url or '').encode()).hexdigest(),
        'temperature': config.temperature,
        'max_tokens': config.max_tokens,
        'token_limit_field': config.token_limit_field,
    }
    if settings_path.is_file() and json.loads(settings_path.read_bytes()) != settings:
        raise ValueError('Saved judgments use a different reviewer or settings')
    write_json(settings_path, settings)
    return BudgetLedger(directory / 'usd_ledger.json', budget_usd, rates)


def review_json(
    config: EvalConfig,
    ledger: BudgetLedger,
    role: str,
    system_prompt: str,
    user_prompt: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    usage = UsageTracker()
    with closing(LLMClient(config, usage, ledger)) as client:
        response = client.chat(
            role=role,
            messages=[
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_prompt},
            ],
        )
    return extract_json_object(response.content), usage.summary()


def judge_candidates(
    candidates: list[Candidate],
    out_dir: Path,
    config: EvalConfig,
    rates: TokenRates,
    budget_usd: float,
    resume: bool,
) -> None:
    judgment_dir = out_dir / 'judgments'
    if not resume and any((judgment_dir / f'{c.task_id}.json').is_file() for c in candidates):
        raise ValueError('Output already contains judgments for selected tasks. Use --resume')
    ledger = open_review_ledger(judgment_dir, config, rates, budget_usd)
    for candidate in candidates:
        result_path = judgment_dir / f'{candidate.task_id}.json'
        if resume and result_path.is_file():
            saved = json.loads(result_path.read_bytes())
            if (
                saved.get('prompt_hash') == candidate.prompt_hash
                and saved.get('deliverable_hash') == candidate.deliverable_hash
            ):
                print(f'[JUDGE RESUME] {candidate.task_id}')
                continue
        if candidate.is_empty:
            scores = validate_judgment_payload(
                {
                    **dict.fromkeys(RUBRIC_DIMS, 1),
                    'semantic_pass': False,
                    'stale_semantic_leak': False,
                    'brief_rationale': (
                        'Empty deliverable package: no final artifacts or workspace files were produced.'
                    ),
                }
            )
            usage = UsageTracker().summary()
        else:
            raw_scores, usage = review_json(config, ledger, 'blind_judge', JUDGE_SYSTEM_PROMPT, candidate.prompt)
            scores = validate_judgment_payload(raw_scores)
        write_json(
            result_path,
            {
                'blind_id': candidate.blind_id,
                'task_id': candidate.task_id,
                'judge_model': config.model,
                'deliverable_hash': candidate.deliverable_hash,
                'prompt_hash': candidate.prompt_hash,
                'scores': scores,
                'usage': usage,
            },
        )
        print(f'[JUDGED] {candidate.task_id}')
