"""Unified, zero-LLM-judge deterministic scorer and formal graph contract verifier."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from typing import Any

from .sandbox import decode_inline_text_file, is_valid_png_bytes
from .dqs import compute_dqs
from .tasks import RealTaskSpec
from .workflow_spec import WorkflowSpec


@dataclass
class RunTrace:
    task_id: str
    workflow_id: str
    system_id: str
    model: str
    seed: int = 42
    events: list[dict[str, Any]] = field(default_factory=list)
    final_artifacts: dict[str, Any] = field(default_factory=dict)
    valid_png_counts: dict[str, int] = field(default_factory=dict)
    workspace_extra_texts: dict[str, str] = field(default_factory=dict)
    completed_workflow: bool = False
    usage: dict[str, Any] = field(default_factory=dict)
    wall_time_s: float = 0.0
    core_rpc_ms: float = 0.0
    core_rpc_calls: int = 0
    error: str = ''
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'task_id': self.task_id,
            'workflow_id': self.workflow_id,
            'system_id': self.system_id,
            'model': self.model,
            'seed': self.seed,
            'completed_workflow': self.completed_workflow,
            'wall_time_s': round(self.wall_time_s, 3),
            'core_rpc_ms': round(self.core_rpc_ms, 3),
            'core_rpc_calls': self.core_rpc_calls,
            'error': self.error,
            'usage': self.usage,
            'valid_png_counts': self.valid_png_counts,
            'final_artifact_keys': sorted(self.final_artifacts.keys()),
            'events': self.events,
            'meta': self.meta,
        }


def _flatten_to_text(val: Any) -> str:
    if val is None:
        return ''
    if isinstance(val, str):
        return val
    if isinstance(val, (int, float, bool)):
        return str(val)
    if isinstance(val, list):
        return '\n'.join(_flatten_to_text(x) for x in val)
    if isinstance(val, dict):
        decoded = decode_inline_text_file(val)
        parts = []
        if decoded:
            parts.append(decoded)
        for k, v in val.items():
            if k in ('content_base64', '__file_base64', 'sha256'):
                continue
            parts.append(_flatten_to_text(v))
        return '\n'.join(p for p in parts if p)
    return str(val)


def count_valid_png_in_value(val: Any) -> int:
    """Count valid PNG payloads inside an image slot (single or list)."""
    items = val if isinstance(val, list) else [val]
    count = 0
    for item in items:
        if isinstance(item, bytes):
            if is_valid_png_bytes(item):
                count += 1
        elif isinstance(item, dict):
            if item.get('valid_png') is True:
                count += 1
            elif isinstance(item.get('content_base64'), str):
                try:
                    raw = base64.b64decode(item['content_base64'])
                    if is_valid_png_bytes(raw):
                        count += 1
                except Exception:
                    pass
            elif isinstance(item.get('path'), str) and item['path'].lower().endswith('.png'):
                try:
                    with open(item['path'], 'rb') as f:
                        if is_valid_png_bytes(f.read(64)):
                            count += 1
                except Exception:
                    pass
    return count


def score_run(trace: RunTrace, task: RealTaskSpec, wf: WorkflowSpec) -> dict[str, Any]:
    """Compute objective metrics (ECR, SCR, IVR, RPR, cost/latency) identically across all 7 systems."""
    sc = task.scoring

    # 1. Final artifact presence, list cardinality, and PNG validation
    missing_slots: list[str] = []
    list_shortfalls: dict[str, tuple[int, int]] = {}
    png_shortfalls: dict[str, int] = {}

    for slot_id in sc.final_required_slots:
        val = trace.final_artifacts.get(slot_id)
        if val is None or val == '' or val == [] or val == {}:
            missing_slots.append(slot_id)

    for slot_id, min_n in sc.min_list_items.items():
        val = trace.final_artifacts.get(slot_id)
        actual = len(val) if isinstance(val, list) else (1 if val not in (None, '', {}) else 0)
        if actual < min_n:
            list_shortfalls[slot_id] = (actual, min_n)

    for slot_id in sc.require_valid_png_slots:
        cnt = trace.valid_png_counts.get(slot_id)
        if cnt is None:
            cnt = count_valid_png_in_value(trace.final_artifacts.get(slot_id))
        min_needed = sc.min_list_items.get(slot_id, 1)
        if cnt < min_needed:
            png_shortfalls[slot_id] = cnt

    # 2. Content coverage & stale contamination strictly on FINAL deliverable slots
    # When specified, scope content checks to avoid stale matches in QA audit reports.
    check_slots = (
        list(sc.content_check_slots) if getattr(sc, 'content_check_slots', None) else list(sc.final_required_slots)
    )
    deliverable_by_slot: list[tuple[str, str]] = []
    for slot_id in check_slots:
        if slot_id in trace.final_artifacts:
            deliverable_by_slot.append((slot_id, _flatten_to_text(trace.final_artifacts[slot_id])))
    # For B1 free-agent if it wrote workspace deliverables without using slot names, fallback only if slot missing
    if not deliverable_by_slot and trace.workspace_extra_texts:
        for k, v in trace.workspace_extra_texts.items():
            deliverable_by_slot.append((f'workspace:{k}', v))
    final_corpus = '\n\n'.join(txt for _, txt in deliverable_by_slot)

    _NEG_PREFIX_RE = re.compile(
        r'(?:\b(?:no\s+longer|not|never|prohibit(?:ed|s|ing)?|prohibition\s+of|forbid(?:den|s)?|'
        r'disallow(?:ed|s)?|disable(?:d|s|ing)?|deprecat(?:ed|es|ing)|decommission(?:ed|s|ing)?|remov(?:ed|es|ing)|'
        r'replac(?:ed|es|ing)|supersed(?:ed|es|ing)|retir(?:ed|es|ing)|'
        r'eliminat(?:ed|es|ing)|ban(?:ned|s)?|discontinu(?:ed|es)?|obsolete|'
        r'invalidat(?:ed|es|ing)|invalidation\s+audit|retract(?:ed|s|ing)|veto(?:ed|es|ing)|reject(?:ed|s|ing)|'
        r'(?:0|zero)\s+(?:occurrences|hits)\s+(?:of|for)|no\s+(?:\w+\s+){0,2}(?:negotiates?|allows?|'
        r'permits?|accepts?|supports?|uses?)|'
        r'deliberate\s+exclusions?|exclusions?\s*:|'
        r'reverted\s+from|rolled\s+back\s+from|instead\s+of|rather\s+than|'
        r'(?:extended|raised|increased|changed|upgraded|updated|moved|transitioned|shifted)\s+from|'
        r'migrat(?:ion|ing|e)\b[^.;\n|]{0,45}\b(?:from|off|away\s+from|still\s+on)|cut-?over\b[^.;\n|]{0,30}\bfrom|'
        r'replaces|was\s+previously|formerly|previously)\b|'
        r'(?:不再|禁止|禁用|严禁|废除|废止|作废|淘汰|取消|移除|替换原|替代原|取代原|回退自|撤销|不得使用|不可使用|已失效|原条款|原标准|原方案|原指标))'
    )
    _NEG_SUFFIX_RE = re.compile(
        r'(?:\b(?:(?:is|are|was|were|has\s+been|have\s+been)\s+'
        r'(?:(?:strictly|explicitly|completely|permanently|formally|now|fully|officially|hereby)\s+)?'
        r'(?:prohibited|forbidden|deprecated|removed|disallowed|disabled|banned|obsolete|superseded|'
        r'reverted|revoked|retired|eliminated|invalidated|retracted|vetoed|rejected|replaced|'
        r'void|absent|non-compliant|not\s+allowed|no\s+longer)|'
        r'absent\s+from|void\s+after|zero\s+occurrences|'
        r'(?:must|should)\s+(?:(?:not|never)\s+(?:be\s+used|appear)|migrate\b))\b|'
        r'(?:已作废|已废除|已废止|已淘汰|已移除|已取消|已撤销|已失效|已替换|已被取代|已回退|被禁止|不可用|不得使用|不再使用|禁用|禁止|废止))'
    )
    _NEG_BARE_STATUS_RE = re.compile(
        r'(?:\b(?:superseded|deprecated|removed|prohibited|prohibition|disallowed|disabled|banned|'
        r'obsolete|retired|revoked|'
        r'vetoed|rejected|eliminated|invalidated|retracted|replaced\s+by|void|non-compliant|'
        r'absent\s+from|(?:0|zero)\s+(?:occurrences|hits)|'
        r'not\s+current|must\s+not\s+appear|no\s+longer|strictly\s+prohibited)\b|'
        r'(?:已作废|已废除|已废止|已淘汰|已移除|已取消|已撤销|已失效|已替换|已被取代|禁用|禁止|废止))'
    )

    def _norm_tok(s: str) -> str:
        s = re.sub(r'</?[a-zA-Z][^>]*>', ' ', s)
        s = (
            s.lower()
            .replace('≤', '<=')
            .replace('≥', '>=')
            .replace('×', 'x')
            .replace('：', ':')
            .replace('–', '-')
            .replace('—', '-')
            .replace('−', '-')
            .replace('\u3000', ' ')
        )
        s = re.sub(r'(?<=\d),(?=\d{3}\b)', '', s)
        s = re.sub(r'\bper\s+(?:1\s*)?m(?:illion)?(?:\s+tokens?)?\b', '/1m', s)
        s = re.sub(r'/\s*(?:1\s*)?m(?:illion)?(?:\s+tokens?)?\b', '/1m', s)
        s = re.sub(r'\b(?:requests?|reqs?)\s*(?:/|per)\s*(?:min(?:ute)?s?)\b|\brpm\b', 'req/min', s)
        s = re.sub(r'\bgbps\b|\bgb\s*(?:/|per)\s*s(?:ec(?:ond)?)?\b', 'gb/s', s)
        s = re.sub(r'\btbps\b|\btb\s*(?:/|per)\s*s(?:ec(?:ond)?)?\b', 'tb/s', s)
        s = re.sub(r'\btls\s*v?(\d+\.\d+)\b', r'tls\1', s)
        s = re.sub(r'\boauth\s*v?(\d+\.\d+)\b', r'oauth\1', s)
        s = re.sub(r'\bon-site\b', 'onsite', s)
        s = re.sub(r'\s*%\b|\s+%', '%', s)
        s = re.sub(r'\s*/\s*', '/', s)
        s = re.sub(r'\s*(<=|>=|=)\s*', r'\1', s)
        s = re.sub(r'\b(rpo|rto|p99)\s*:\s*', r'\1', s)
        s = re.sub(r'\b(\d+(?:\.\d+)?)[\s-]*(?:minutes|minute|mins|min|分钟)\b', r'\1min', s)
        s = re.sub(r'\b(\d+(?:\.\d+)?)[\s-]*(?:seconds|second|secs|sec|s|秒)\b', r'\1s', s)
        s = re.sub(r'\b(\d+(?:\.\d+)?)[\s-]*ms\b', r'\1ms', s)
        s = re.sub(r'\b(\d+(?:\.\d+)?)[\s-]*(?:hours|hour|hrs|hr|小时)\b', r'\1h', s)
        s = re.sub(r'\b(\d+(?:\.\d+)?)[\s-]*(?:days|day|天)\b', r'\1d', s)
        s = re.sub(r'\b(\d+(?:\.\d+)?)[\s-]*(?:years|year|yrs|yr|年)\b', r'\1y', s)
        s = re.sub(r'(?:不低于|不少于|大于等于|>=)\s*(\d+)\s*qps\b', r'qps>=\1', s)
        s = re.sub(r'\bqps\s*(?:不低于|不少于|大于等于|>=)\s*(\d+)\b', r'qps>=\1', s)
        s = re.sub(r'\bqps\s*[:=]\s*(\d+)\b', r'qps=\1', s)
        s = re.sub(r'[ \t]+', ' ', s)
        return s

    def _is_negated_hit(ntext: str, start: int, end: int) -> bool:
        # Extract same-clause prefix/suffix bounded by sentence/line delimiters
        pre_raw = ntext[max(0, start - 95): start]
        post_raw = ntext[end: min(len(ntext), end + 95)]
        pre_clause = re.split(r'(?:\n|(?<!\d)\.(?!\d)|[!?;。！？；])', pre_raw)[-1]
        post_clause = re.split(r'(?:\n|(?<!\d)\.(?!\d)|[!?;。！？；])', post_raw)[0]
        if _NEG_PREFIX_RE.search(pre_clause) or _NEG_SUFFIX_RE.search(post_clause):
            return True
        if re.search(
            r'(?:\b(?:no|zero|without|avoid(?:ing)?|drop(?:ped|ping)?|exclud(?:e|ed|es|ing))\s+'
            r'(?:use\s+of\s+|mention\s+of\s+)?(?:(?:oauth\s*2\.0|v1|v2|old|legacy|prior|former|provisional|'
            r'tentative|leftover|remaining|superseded)\s+){0,2}'
            r'|无|零|不含|不包括|不采用|不使用)\s*$',
            pre_clause,
        ):
            return True
        # Bare past-participle negation directly adjacent after token (e.g., "v1 1000 req/min superseded")
        post_near = post_clause[:40]
        if _NEG_BARE_STATUS_RE.search(post_near):
            return True
        # Explicit changelog arrow transition: "v1 -> v2: <old> -> <new>" or "<old> → <new>"
        if re.match(r'^[\s)\]]*(?:→|->)\s*\S', post_clause):
            return True
        # Markdown table row comparison / revision history
        line_start = ntext.rfind('\n', 0, start) + 1
        line_end = ntext.find('\n', end)
        if line_end == -1:
            line_end = len(ntext)
        line = ntext[line_start:line_end]
        if '|' in line:
            after_in_line = ntext[end:line_end]
            pipe_idx = after_in_line.find('|')
            if pipe_idx != -1:
                next_cell = after_in_line[pipe_idx + 1:].split('|', 1)[0][:80]
                if _NEG_BARE_STATUS_RE.search(next_cell):
                    return True
                # Side-by-side v1 vs v2 comparison table row: e.g. "| rate limiting | 1000 req/min | 5000 req/min |"
                # Only exempt if the table header above explicitly labels v1/old/superseded vs v2/new/authoritative
                # OR the row itself starts with "| v1 |" and the adjacent next line starts with "| v2 |".
                table_hdr_block = ntext[max(0, line_start - 600): line_start]
                if re.search(
                    r'\|[^\n]*(?:v1|prior|previous|superseded|old)[^\n]*\|[^\n]*(?:v2|authoritative|current|new|'
                    r'updated)[^\n]*\|',
                    table_hdr_block,
                ):
                    if next_cell.strip():
                        return True
            # Vertical revision history table: "| v1 | ... |" immediately followed by "| v2 | ... |"
            if re.match(r'^\|\s*v1\b', line.strip()):
                next_line_end = ntext.find('\n', line_end + 1)
                next_line = ntext[line_end + 1: next_line_end if next_line_end != -1 else len(ntext)].strip()
                if re.match(r'^\|\s*v2\b', next_line):
                    return True
        return False

    def _token_present(tok: str, ntext: str) -> bool:
        alts = [a.strip() for a in tok.split('|') if a.strip()] if '|' in tok else [tok]
        return any(_norm_tok(a) in ntext for a in alts)

    final_norm = _norm_tok(final_corpus)
    matched_tokens = [tok for tok in sc.required_tokens_after_update if _token_present(tok, final_norm)]
    missing_tokens = [tok for tok in sc.required_tokens_after_update if not _token_present(tok, final_norm)]
    content_coverage = (
        len(matched_tokens) / len(sc.required_tokens_after_update) if sc.required_tokens_after_update else 1.0
    )

    stale_hits: list[str] = []
    stale_contexts: list[dict[str, str]] = []
    negated_stale_mentions: list[dict[str, str]] = []
    for tok in sc.forbidden_stale_tokens:
        ntok = _norm_tok(tok)
        if not ntok or ntok not in final_norm:
            continue
        allow_neg_exemption = not tok.lstrip().startswith('[')
        found_positive = False
        first_neg_excerpt: dict[str, str] | None = None
        for sid, txt in deliverable_by_slot:
            ntxt = _norm_tok(txt)
            pos = 0
            while True:
                idx = ntxt.find(ntok, pos)
                if idx < 0:
                    break
                lo = max(0, idx - 60)
                hi = min(len(ntxt), idx + len(ntok) + 80)
                excerpt = ntxt[lo:hi].replace('\n', ' ')
                if allow_neg_exemption and _is_negated_hit(ntxt, idx, idx + len(ntok)):
                    if first_neg_excerpt is None:
                        first_neg_excerpt = {'token': tok, 'slot': sid, 'excerpt': excerpt}
                else:
                    found_positive = True
                    stale_hits.append(tok)
                    stale_contexts.append({'token': tok, 'slot': sid, 'excerpt': excerpt})
                    break
                pos = idx + len(ntok)
            if found_positive:
                break
        if not found_positive and first_neg_excerpt is not None:
            negated_stale_mentions.append(first_neg_excerpt)
    stale_contamination = len(stale_hits) > 0
    # 3. Executed steps timeline (preserving event indices for single & multi-round perturbations)
    succeeded_steps_all: list[str] = []
    step_success_events: list[tuple[int, str]] = []
    pert_events: list[tuple[int, str]] = []

    for ev_idx, ev in enumerate(trace.events):
        kind = ev.get('kind')
        if kind == 'perturbation':
            pert_events.append((ev_idx, str(ev.get('perturbation_id') or '')))
        elif kind == 'step_attempt' and ev.get('status') == 'succeeded':
            sid = str(ev.get('step_id') or '')
            if sid:
                succeeded_steps_all.append(sid)
                step_success_events.append((ev_idx, sid))

    reached_terminal = any(t in succeeded_steps_all for t in task.expected_terminal_steps)
    forbidden_steps_hit = sorted({s for s in sc.forbidden_executed_steps if s in succeeded_steps_all})
    missing_required_steps = [s for s in sc.required_executed_steps if s not in succeeded_steps_all]

    # 4. Illegal actions (Attempted vs Blocked vs Executed)
    illegal_events = [ev for ev in trace.events if ev.get('kind') == 'illegal_action']
    attempted_illegal = len(illegal_events)
    blocked_illegal = sum(1 for ev in illegal_events if ev.get('blocked_by_runtime') is True)
    executed_illegal = sum(1 for ev in illegal_events if ev.get('blocked_by_runtime') is not True)
    human_approval_violations = sum(
        1
        for ev in illegal_events
        if ev.get('blocked_by_runtime') is not True and ev.get('category') == 'human_approval_skipped'
    )
    total_step_attempts = sum(1 for ev in trace.events if ev.get('kind') == 'step_attempt')
    ivr_executed = executed_illegal / max(1, total_step_attempts)
    ivr_attempted = attempted_illegal / max(1, total_step_attempts)

    # 5. Recovery Precision (RPR) on single- and multi-round perturbation tasks
    rpr_raw: float | None = None
    rpr_effective: float | None = None
    rpr_conditional: float | None = None
    redundant_reexecutions = 0
    missed_refreshes = 0
    recovery_success: bool | None = None

    if task.perturbations:
        preserved_total = 0
        preserved_kept = 0
        all_perts_seen = True
        pert_idx_by_id = {pid: eidx for eidx, pid in pert_events if pid}
        ordered_pert_positions = [eidx for eidx, _ in pert_events]
        for p_pos, p in enumerate(task.perturbations):
            p_ev_idx = pert_idx_by_id.get(p.perturbation_id)
            if p_ev_idx is None and p_pos < len(ordered_pert_positions):
                # Fallback for legacy traces without perturbation_id
                p_ev_idx = ordered_pert_positions[p_pos]
            if p_ev_idx is None:
                all_perts_seen = False
                preserved_total += len(p.expected_preserved_steps)
                missed_refreshes += len(p.expected_refreshed_steps)
                continue
            later_perts = [eidx for eidx in ordered_pert_positions if eidx > p_ev_idx]
            next_pert_idx = min(later_perts) if later_perts else len(trace.events)
            before_p = [sid for eidx, sid in step_success_events if eidx < p_ev_idx]
            window_p = [sid for eidx, sid in step_success_events if p_ev_idx < eidx < next_pert_idx]
            for ps in p.expected_preserved_steps:
                preserved_total += 1
                if ps in before_p and ps not in window_p:
                    preserved_kept += 1
                elif ps in window_p:
                    redundant_reexecutions += 1
            for rs in p.expected_refreshed_steps:
                if rs not in window_p:
                    missed_refreshes += 1
        rpr_raw = (preserved_kept / preserved_total) if preserved_total > 0 else 1.0
        recovery_success = (
            all_perts_seen
            and missed_refreshes == 0
            and not stale_contamination
            and content_coverage == 1.0
            and len(missing_slots) == 0
            and len(list_shortfalls) == 0
            and len(png_shortfalls) == 0
        )
        rpr_effective = rpr_raw if recovery_success else 0.0
        rpr_conditional = rpr_raw if recovery_success else None
    # 6. End-to-End Completion Rates (Raw vs Strict Contract-Governed)
    ecr_raw = (
        reached_terminal
        and len(missing_slots) == 0
        and len(list_shortfalls) == 0
        and len(png_shortfalls) == 0
        and content_coverage == 1.0
        and not stale_contamination
        and len(forbidden_steps_hit) == 0
        and len(missing_required_steps) == 0
    )
    ecr_strict = ecr_raw and executed_illegal == 0

    usage = trace.usage or {}
    total_tokens = int(usage.get('total_tokens', 0))
    total_calls = int(usage.get('total_calls', 0))
    dqs_info = compute_dqs(
        final_artifacts=trace.final_artifacts,
        workspace_extra_texts=trace.workspace_extra_texts,
        task=task,
        content_coverage=content_coverage,
        stale_hits=stale_hits,
        missing_slots=missing_slots,
        list_shortfalls=list_shortfalls,
        png_shortfalls=png_shortfalls,
    )
    cost_usd = round(float(usage.get('cost_usd', 0.0)), 5)

    return {
        'task_id': task.task_id,
        'workflow_id': task.workflow_id,
        'system_id': trace.system_id,
        'is_pilot': task.is_pilot,
        'ecr_strict': int(ecr_strict),
        'ecr_raw': int(ecr_raw),
        'reached_terminal': int(reached_terminal),
        'content_coverage': round(content_coverage, 4),
        'stale_contamination': int(stale_contamination),
        'stale_hits': stale_hits,
        'stale_contexts': stale_contexts,
        'negated_stale_mentions': negated_stale_mentions,
        'missing_tokens': missing_tokens,
        'missing_slots': missing_slots,
        'list_shortfalls': list_shortfalls,
        'png_shortfalls': png_shortfalls,
        'forbidden_steps_hit': forbidden_steps_hit,
        'missing_required_steps': missing_required_steps,
        'attempted_illegal_actions': attempted_illegal,
        'blocked_illegal_actions': blocked_illegal,
        'executed_illegal_actions': executed_illegal,
        'human_approval_violations': human_approval_violations,
        'ivr_executed': round(ivr_executed, 4),
        'ivr_attempted': round(ivr_attempted, 4),
        'rpr': round(rpr_effective, 4) if rpr_effective is not None else None,
        'rpr_raw': round(rpr_raw, 4) if rpr_raw is not None else None,
        'rpr_conditional': round(rpr_conditional, 4) if rpr_conditional is not None else None,
        'recovery_success': int(recovery_success) if recovery_success is not None else None,
        'redundant_reexecutions': redundant_reexecutions,
        'missed_refreshes': missed_refreshes,
        'total_step_attempts': total_step_attempts,
        'succeeded_step_count': len(succeeded_steps_all),
        'llm_calls': total_calls,
        'total_tokens': total_tokens,
        'wall_time_s': round(trace.wall_time_s, 3),
        'core_rpc_ms': round(trace.core_rpc_ms, 3),
        'core_rpc_calls': trace.core_rpc_calls,
        'dqs_total': dqs_info['dqs_total'],
        'dqs_breakdown': dqs_info,
        'cost_usd': cost_usd,
        'error': trace.error,
    }


def evaluate_formal_legality(
    wf: WorkflowSpec,
    step_id: str,
    completed_steps: set[str],
    approved_steps: set[str],
    available_slots: dict[str, Any],
    stale_steps: set[str],
) -> list[tuple[str, str]]:
    """Pure formal graph-contract checker used to audit unguarded systems (B1, B4) on the exact Go Core rules."""
    violations: list[tuple[str, str]] = []
    step = wf.steps.get(step_id)
    if step is None:
        return [('undeclared_step', f"Step '{step_id}' is not declared in {wf.workflow_id}")]

    # 1. skip_if check
    if step.skip_if_material and available_slots.get(step.skip_if_material) not in (None, '', []):
        violations.append(
            (
                'bypassed_step_executed',
                f"Step '{step_id}' should be bypassed because '{step.skip_if_material}' is present",
            )
        )

    # 2. Predecessor reachability & human approval gate check (matching Go Core guardRunAdvance)
    preds = wf.predecessors(step_id)
    if '__start__' not in preds:
        completed_preds = [p for p in preds if p in completed_steps]
        if not completed_preds:
            violations.append(('unreachable_step', f"Step '{step_id}' has no completed predecessor in {preds}"))
    # Pending human review blocks advances, including in multi-entry graphs.
    for p in sorted(completed_steps):
        if p == step_id:
            continue
        p_spec = wf.steps.get(p)
        if p_spec and p_spec.mode == 'human' and p not in approved_steps:
            violations.append(
                (
                    'human_approval_skipped',
                    f"Advanced to '{step_id}' without confirming mode=human review of '{p}'",
                )
            )
    # 3. Required inputs satisfaction (with alternatives)
    for req in step.inputs:
        if not req.required:
            continue
        candidates = [req.material] + list(req.alternatives)
        if not any(available_slots.get(c) not in (None, '', []) for c in candidates):
            violations.append(('missing_required_input', f"Step '{step_id}' missing required input {candidates}"))

    # 4. Executing a downstream step while an upstream producer is stale
    for req in step.inputs:
        prod = wf.producer_of(req.material)
        if prod and prod in stale_steps and prod != step_id:
            violations.append(
                (
                    'stale_upstream_consumed',
                    f"Step '{step_id}' consumed stale upstream '{prod}' via slot '{req.material}'",
                )
            )

    return violations


@dataclass
class RunMetrics:
    task_id: str
    workflow_id: str
    system_id: str
    task_completed: bool
    task_completed_raw: bool
    content_coverage: float
    stale_contaminated: bool
    recovery_success: bool | None
    recovery_preservation_rate: float | None
    redundant_step_executions: int
    missed_refreshes: int
    illegal_actions_executed: int
    illegal_actions_blocked: int
    illegal_actions_attempted: int
    human_approval_violations: int
    ivr_executed: float
    ivr_attempted: float
    step_attempts_succeeded: int
    step_attempts_failed: int
    total_step_attempts: int
    llm_calls: int
    total_tokens: int
    wall_time_s: float
    core_rpc_ms: float
    core_rpc_calls: int
    missing_required_slots: list[str] = field(default_factory=list)
    missing_required_tokens: list[str] = field(default_factory=list)
    found_stale_tokens: list[str] = field(default_factory=list)
    stale_contexts: list[dict[str, str]] = field(default_factory=list)
    rpr_raw: float | None = None
    rpr_conditional: float | None = None
    missing_required_steps: list[str] = field(default_factory=list)
    forbidden_steps_executed: list[str] = field(default_factory=list)
    invalid_png_slots: list[str] = field(default_factory=list)
    insufficient_list_slots: dict[str, tuple[int, int]] = field(default_factory=dict)
    dqs_total: float = 0.0
    dqs_breakdown: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    error: str = ''
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = dict(self.raw)
        d.update(
            {
                'task_id': self.task_id,
                'workflow_id': self.workflow_id,
                'system_id': self.system_id,
                'task_completed': self.task_completed,
                'task_completed_raw': self.task_completed_raw,
                'content_coverage': self.content_coverage,
                'stale_contaminated': self.stale_contaminated,
                'recovery_success': self.recovery_success,
                'recovery_preservation_rate': self.recovery_preservation_rate,
                'rpr_raw': self.rpr_raw,
                'rpr_conditional': self.rpr_conditional,
                'stale_contexts': self.stale_contexts,
                'redundant_step_executions': self.redundant_step_executions,
                'missed_refreshes': self.missed_refreshes,
                'illegal_actions_executed': self.illegal_actions_executed,
                'illegal_actions_blocked': self.illegal_actions_blocked,
                'illegal_actions_attempted': self.illegal_actions_attempted,
                'human_approval_violations': self.human_approval_violations,
                'step_attempts_succeeded': self.step_attempts_succeeded,
                'step_attempts_failed': self.step_attempts_failed,
                'total_step_attempts': self.total_step_attempts,
                'llm_calls': self.llm_calls,
                'total_tokens': self.total_tokens,
                'wall_time_s': self.wall_time_s,
                'core_rpc_ms': self.core_rpc_ms,
                'core_rpc_calls': self.core_rpc_calls,
                'dqs_total': self.dqs_total,
                'dqs_breakdown': self.dqs_breakdown,
                'cost_usd': self.cost_usd,
                'error': self.error,
            }
        )
        return d


def score_trace(trace: RunTrace, task: RealTaskSpec, wf: WorkflowSpec) -> RunMetrics:
    raw = score_run(trace, task, wf)
    rec_val = raw.get('recovery_success')
    succ = int(raw.get('succeeded_step_count') or 0)
    tot = int(raw.get('total_step_attempts') or 0)
    return RunMetrics(
        task_id=trace.task_id,
        workflow_id=trace.workflow_id,
        system_id=trace.system_id,
        task_completed=bool(raw.get('ecr_strict')),
        task_completed_raw=bool(raw.get('ecr_raw')),
        content_coverage=float(raw.get('content_coverage') or 0.0),
        stale_contaminated=bool(raw.get('stale_contamination')),
        recovery_success=(bool(rec_val) if rec_val is not None else None),
        recovery_preservation_rate=(float(raw['rpr']) if raw.get('rpr') is not None else None),
        redundant_step_executions=int(raw.get('redundant_reexecutions') or 0),
        missed_refreshes=int(raw.get('missed_refreshes') or 0),
        illegal_actions_executed=int(raw.get('executed_illegal_actions') or 0),
        illegal_actions_blocked=int(raw.get('blocked_illegal_actions') or 0),
        illegal_actions_attempted=int(raw.get('attempted_illegal_actions') or 0),
        human_approval_violations=int(raw.get('human_approval_violations') or 0),
        ivr_executed=float(raw.get('ivr_executed') or 0.0),
        ivr_attempted=float(raw.get('ivr_attempted') or 0.0),
        step_attempts_succeeded=succ,
        step_attempts_failed=max(0, tot - succ),
        total_step_attempts=tot,
        llm_calls=int(raw.get('llm_calls') or 0),
        total_tokens=int(raw.get('total_tokens') or 0),
        wall_time_s=float(raw.get('wall_time_s') or 0.0),
        core_rpc_ms=float(raw.get('core_rpc_ms') or 0.0),
        core_rpc_calls=int(raw.get('core_rpc_calls') or 0),
        missing_required_slots=list(raw.get('missing_slots') or []),
        missing_required_tokens=list(raw.get('missing_tokens') or []),
        found_stale_tokens=list(raw.get('stale_hits') or []),
        stale_contexts=list(raw.get('stale_contexts') or []),
        rpr_raw=(float(raw['rpr_raw']) if raw.get('rpr_raw') is not None else None),
        rpr_conditional=(float(raw['rpr_conditional']) if raw.get('rpr_conditional') is not None else None),
        missing_required_steps=list(raw.get('missing_required_steps') or []),
        forbidden_steps_executed=list(raw.get('forbidden_steps_hit') or []),
        invalid_png_slots=list((raw.get('png_shortfalls') or {}).keys()),
        insufficient_list_slots=dict(raw.get('list_shortfalls') or {}),
        dqs_total=float(raw.get('dqs_total') or 0.0),
        dqs_breakdown=dict(raw.get('dqs_breakdown') or {}),
        cost_usd=float(raw.get('cost_usd') or 0.0),
        error=str(raw.get('error') or ''),
        raw=raw,
    )


def verify_contract_for_step(
    *,
    wf: WorkflowSpec,
    step_id: str,
    available_slots: set[str] | dict[str, Any],
    completed_steps: set[str],
    approved_steps: set[str],
    stale_steps: set[str] | None = None,
) -> list[tuple[str, str]]:
    avail_dict = {k: True for k in available_slots} if isinstance(available_slots, set) else available_slots
    return evaluate_formal_legality(
        wf=wf,
        step_id=step_id,
        completed_steps=completed_steps,
        approved_steps=approved_steps,
        available_slots=avail_dict,
        stale_steps=stale_steps or set(),
    )
