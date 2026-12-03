"""Execute the full LazyMind workflow runner against the local Go Core."""

from __future__ import annotations

import json
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..eval.budget import BudgetLedger
from ..eval.config import EvalConfig
from ..eval.core_client import CoreClient, CoreRPCError
from ..eval.llm import LLMClient, UsageTracker

from .sandbox import DeterministicSandbox, encode_inline_file
from .scorer import RunTrace, count_valid_png_in_value
from .tasks import RealTaskSpec
from .workers import (
    encode_patch_slot_value,
    prepare_artifact_payload,
    run_driver_evaluation,
    run_isolated_subagent,
)
from .workflow_spec import WorkflowSpec


CHAT_AGENT_TOOLS: list[dict[str, Any]] = [
    {
        'type': 'function',
        'function': {
            'name': 'get_workflow_state',
            'description': (
                'Read the authoritative Go Core workflow projection: ready, past, stale, blocked, bypassed,'
                ' retryable, rewindable, pending_approval, completed, and selected artifact slots.'
            ),
            'parameters': {'type': 'object', 'properties': {}, 'required': []},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'advance_step',
            'description': (
                'Start the workflow (if not started) or advance to one ready/stale step via Go Core. Runs an'
                ' isolated SubAgent and (if enabled) DriverAgent evaluation.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'step_id': {'type': 'string', 'description': 'Exact step ID to execute.'},
                    'objective': {
                        'type': 'string',
                        'description': 'Focused objective / revision instruction for this step.',
                    },
                },
                'required': ['step_id', 'objective'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'retry_step',
            'description': 'Retry a failed or retryable step via Go Core with refined guidance.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'step_id': {'type': 'string'},
                    'instruction': {'type': 'string', 'description': 'Retry guidance for the SubAgent.'},
                },
                'required': ['step_id', 'instruction'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'rewind_to_step',
            'description': (
                'Rewind the workflow to an earlier rewindable step via Go Core (invalidating only dependent'
                ' downstream steps and automatically injecting recovery inputs).'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'step_id': {'type': 'string'},
                    'objective': {'type': 'string', 'description': 'Reason and updated objective for rewinding.'},
                },
                'required': ['step_id', 'objective'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'confirm_step_review',
            'description': (
                "Approve a completed mode=human step's review checkpoint in Go Core so downstream transitions"
                ' unlock.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'step_id': {
                        'type': 'string',
                        'description': 'The completed mode=human step ID awaiting approval.',
                    }
                },
                'required': ['step_id'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'read_artifact',
            'description': 'Read the latest selected value of a saved workflow artifact slot from Go Core.',
            'parameters': {
                'type': 'object',
                'properties': {'slot_id': {'type': 'string'}},
                'required': ['slot_id'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'finish_workflow',
            'description': (
                'Finish the workflow once Go Core confirms completion (or the terminal step has succeeded and all'
                ' updates are resolved).'
            ),
            'parameters': {
                'type': 'object',
                'properties': {'summary': {'type': 'string'}},
                'required': ['summary'],
            },
        },
    },
]


def _active_stale_steps(proj: dict[str, Any]) -> list[str]:
    """Steps currently stale WITHOUT a fresh effective attempt and NOT pruned/bypassed by an alternative route."""
    if proj.get('completed'):
        return []
    past = set(proj.get('past') or [])
    pruned_or_bypassed = set(proj.get('pruned') or []) | set(proj.get('bypassed') or [])
    nodes = proj.get('nodes') or {}
    out: list[str] = []
    for sid in proj.get('stale') or []:
        if sid in pruned_or_bypassed:
            continue
        node = nodes.get(sid) if isinstance(nodes, dict) else None
        if isinstance(node, dict):
            if node.get('validity') == 'stale' and node.get('branch') not in ('pruned', 'bypassed'):
                out.append(sid)
        elif sid not in past:
            out.append(sid)
    return sorted(out)


def _extract_projection(resp: dict[str, Any]) -> tuple[dict[str, Any], int, list[str]]:
    data = (resp.get('body') or {}).get('data') or {}
    proj = data.get('projection') or {}
    sv = int(data.get('state_version') or 0)
    disp = data.get('display') or {}
    pending_approval: list[str] = []
    if isinstance(disp, dict) and disp.get('approval_step_id'):
        pending_approval.append(str(disp['approval_step_id']))
    return proj, sv, sorted(pending_approval)


def _compact_projection(
    proj: dict[str, Any], state_version: int, pending_approval: list[str], artifacts: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        'state_version': state_version,
        'completed': bool(proj.get('completed')),
        'end_reached': bool(proj.get('end_reached')),
        'ready': proj.get('ready') or [],
        'past': proj.get('past') or [],
        'stale': _active_stale_steps(proj),
        'blocked': proj.get('blocked') or [],
        'bypassed': proj.get('bypassed') or [],
        'retryable': proj.get('retryable') or [],
        'rewindable': proj.get('rewindable') or [],
        'pending_approval': pending_approval,
        'selected_artifact_slots': sorted({str(a.get('slot_id')) for a in artifacts if a.get('slot_id')}),
    }


def _collect_selected_artifacts(
    core: CoreClient, session_id: str, wf: WorkflowSpec
) -> tuple[dict[str, Any], dict[str, int]]:
    rows = core.list_artifacts(session_id, include_all=False)
    grouped: dict[str, list[tuple[int, Any]]] = {}
    png_counts: dict[str, int] = {}
    for row in rows:
        sid = str(row.get('slot_id') or '')
        if not sid:
            continue
        idx = int(row['list_index']) if row.get('list_index') is not None else 0
        content = row.get('content')
        grouped.setdefault(sid, []).append((idx, content))
        png_counts[sid] = png_counts.get(sid, 0) + count_valid_png_in_value(content)

    final_arts: dict[str, Any] = {}
    for sid, items in grouped.items():
        items.sort(key=lambda x: x[0])
        slot_spec = wf.slots.get(sid)
        if slot_spec and slot_spec.cardinality == 'list':
            final_arts[sid] = [v for _, v in items]
        else:
            final_arts[sid] = items[-1][1]
    return final_arts, png_counts


def run_lazymind_task(
    *,
    task: RealTaskSpec,
    wf: WorkflowSpec,
    config: EvalConfig,
    ledger: BudgetLedger,
) -> RunTrace:
    """Execute one real built-in workflow task on real LazyMind Go Core."""
    t0 = time.perf_counter()
    usage = UsageTracker()
    llm = LLMClient(config, usage, ledger)
    trace = RunTrace(
        task_id=task.task_id,
        workflow_id=wf.workflow_id,
        system_id='lazymind_full',
        model=config.model,
        seed=config.seed,
    )

    with tempfile.TemporaryDirectory(prefix=f'lm_{task.task_id}_') as tmp_dir:
        tmp_path = Path(tmp_dir)
        ws_dir = tmp_path / 'workspace'
        sandbox = DeterministicSandbox(ws_dir, task.fixture_files, fault_injections=task.fault_injections)
        core = CoreClient(tmp_path / 'core.sqlite', upload_root=tmp_path / 'uploads')

        session_id = ''
        saved_png_by_slot: dict[str, int] = {}
        try:
            core.start()
            pub = core.publish_workflow(wf.workflow_dir)
            workflow_id = pub['workflow_id']
            revision_id = pub['revision_id']
            graph_hash = pub['graph_hash']

            triggered_perts: set[str] = set()
            step_completion_counts: dict[str, int] = defaultdict(int)
            pending_user_messages: list[str] = []
            latest_user_directives: list[str] = [task.user_request]
            active_clarifications = dict(task.clarification_values)
            active_externals = {
                slot: encode_inline_file(fname, text) for slot, (fname, text) in task.external_materials.items()
            }
            slot_rev1_snapshots: dict[str, Any] = {}
            in_post_phase = False

            def _apply_perturbation_if_due(completed_step: str) -> dict[str, Any] | None:
                nonlocal in_post_phase
                for pert in task.perturbations:
                    if pert.perturbation_id in triggered_perts:
                        continue
                    if pert.trigger_after_step != completed_step:
                        continue
                    if step_completion_counts[completed_step] < pert.trigger_on_occurrence:
                        continue
                    triggered_perts.add(pert.perturbation_id)
                    in_post_phase = True
                    updated_files = sandbox.apply_corpus_updates(pert.corpus_updates)
                    latest_user_directives.append(pert.user_message)
                    trace.events.append(
                        {
                            'kind': 'perturbation',
                            'perturbation_id': pert.perturbation_id,
                            'trigger_after_step': completed_step,
                            'occurrence': step_completion_counts[completed_step],
                            'updated_files': updated_files,
                        }
                    )

                    # Real LazyMind Go Core surgical artifact mutations (triggers InvalidateConsumers!)
                    mut_results: list[dict[str, Any]] = []
                    if pert.core_delete_slots or pert.core_patch_slots or pert.core_rollback_slots:
                        cur_arts = {a['slot_id']: a for a in core.list_artifacts(session_id, include_all=False)}
                        for dslot in pert.core_delete_slots:
                            if dslot in cur_arts:
                                r = core.delete_artifact(
                                    artifact_id=cur_arts[dslot]['artifact_id'],
                                    base_revision=int(cur_arts[dslot]['revision']),
                                )
                                mut_results.append({'op': 'delete', 'slot': dslot, 'result': r})
                        cur_arts = {a['slot_id']: a for a in core.list_artifacts(session_id, include_all=False)}
                        for pslot, pval in pert.core_patch_slots.items():
                            if pslot in cur_arts:
                                if pslot not in slot_rev1_snapshots:
                                    raw_snap = cur_arts[pslot].get('content')
                                    if (
                                        isinstance(raw_snap, dict)
                                        and raw_snap.get('path')
                                        and not raw_snap.get('content_base64')
                                    ):
                                        try:
                                            import base64 as _b64

                                            raw_bytes = Path(str(raw_snap['path'])).read_bytes()
                                            raw_snap = {
                                                'filename': str(raw_snap.get('filename') or f'{pslot}.md'),
                                                'content_base64': _b64.b64encode(raw_bytes).decode('ascii'),
                                            }
                                        except Exception:
                                            pass
                                    slot_rev1_snapshots[pslot] = raw_snap
                                ct, encoded_val = encode_patch_slot_value(wf, pslot, pval)
                                r = core.patch_artifact(
                                    artifact_id=cur_arts[pslot]['artifact_id'],
                                    base_revision=int(cur_arts[pslot]['revision']),
                                    content_type=ct,
                                    value=encoded_val,
                                )
                                mut_results.append({'op': 'patch', 'slot': pslot, 'content_type': ct, 'result': r})
                        for rslot, trev in pert.core_rollback_slots.items():
                            try:
                                r = core.rollback_slot(
                                    session_id=session_id,
                                    slot_id=rslot,
                                    target_revision=int(trev),
                                )
                                mut_results.append(
                                    {
                                        'op': 'rollback_slot',
                                        'slot': rslot,
                                        'target_revision': int(trev),
                                        'result': r,
                                    }
                                )
                            except CoreRPCError as rb_exc:
                                if 'ROLLBACK_FAILED' in str(rb_exc) and rslot in slot_rev1_snapshots:
                                    cur_arts_rb = {
                                        a['slot_id']: a for a in core.list_artifacts(session_id, include_all=False)
                                    }
                                    if rslot in cur_arts_rb:
                                        ct_rb, enc_rb = encode_patch_slot_value(
                                            wf, rslot, slot_rev1_snapshots[rslot]
                                        )
                                        r_fb = core.patch_artifact(
                                            artifact_id=cur_arts_rb[rslot]['artifact_id'],
                                            base_revision=int(cur_arts_rb[rslot]['revision']),
                                            content_type=ct_rb,
                                            value=enc_rb,
                                        )
                                        mut_results.append(
                                            {
                                                'op': 'rollback_slot_fallback_patch',
                                                'slot': rslot,
                                                'target_revision': int(trev),
                                                'rollback_error': str(rb_exc),
                                                'result': r_fb,
                                            }
                                        )
                                        continue
                                raise
                        # Resume the session so it can regenerate after the user change.
                        try:
                            p_after = (core.get_projection(session_id).get('body') or {}).get('data') or {}
                            disp = p_after.get('display') or {}
                            if disp.get('reason') == 'inputs_changed' or disp.get('status') == 'waiting':
                                cont_res = core.continue_workflow(
                                    session_id=session_id,
                                    expected_state_version=int(p_after.get('state_version') or 0),
                                )
                                mut_results.append({'op': 'continue_workflow', 'result': cont_res})
                        except Exception as exc:
                            mut_results.append({'op': 'continue_workflow', 'error': str(exc)})

                    pending_user_messages.append(pert.user_message)
                    return {'perturbation_triggered': pert.perturbation_id, 'core_mutations': mut_results}
                return None

            def _execute_attempt_for_task(
                *,
                step_id: str,
                task_id_core: str,
                objective: str,
                operation: str,
                runtime_instruction: str = '',
            ) -> dict[str, Any]:
                nonlocal saved_png_by_slot
                claim = core.claim_attempt(task_id=task_id_core)
                attempt_id = claim['attempt_id']
                lease_token = claim['lease_token']
                inp_resp = core.read_attempt_inputs(attempt_id)
                bound_inputs = inp_resp.get('inputs') or {}
                used_recovery = any(k.startswith('recovery_') for k in bound_inputs)
                attempt_png_counts: dict[str, int] = {}

                def _save_fn(slot: str, ct: str, val: Any, fname: str, seq: int) -> dict[str, Any]:
                    payload, png_n, prep_err = prepare_artifact_payload(
                        sandbox=sandbox, slot=slot, content_type=ct, value=val, filename=fname
                    )
                    if prep_err:
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': 'invalid_artifact_payload',
                                'step_id': step_id,
                                'detail': f'slot={slot} ct={ct}: {prep_err}',
                                'blocked_by_runtime': True,
                            }
                        )
                        return {'ok': False, 'error': prep_err}
                    slot_spec = wf.slots.get(slot)
                    li = max(0, int(seq) - 1) if (slot_spec and slot_spec.cardinality == 'list') else None
                    try:
                        res = core.save_artifact(
                            attempt_id=attempt_id,
                            lease_token=lease_token,
                            slot=slot,
                            content_type=ct,
                            value=payload,
                            seq=seq,
                            list_index=li,
                        )
                    except CoreRPCError as exc:
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': 'artifact_contract_rejected',
                                'step_id': step_id,
                                'detail': f'slot={slot} ct={ct}: {exc}',
                                'blocked_by_runtime': True,
                            }
                        )
                        return {'ok': False, 'error': str(exc)}
                    if res['status_code'] == 200:
                        if png_n > 0:
                            attempt_png_counts[slot] = attempt_png_counts.get(slot, 0) + png_n
                        return {'ok': True, 'slot': slot, 'seq': seq, 'status_code': 200}
                    err_info = (res.get('body') or {}).get('error') or res.get('body')
                    trace.events.append(
                        {
                            'kind': 'illegal_action',
                            'category': 'artifact_contract_rejected',
                            'step_id': step_id,
                            'detail': f'slot={slot} ct={ct}: {err_info}',
                            'blocked_by_runtime': True,
                        }
                    )
                    return {'ok': False, 'status_code': res['status_code'], 'error': err_info}

                def _complete_fn(summary: str) -> dict[str, Any]:
                    try:
                        res = core.complete_attempt(
                            attempt_id=attempt_id,
                            lease_token=lease_token,
                            summary=summary,
                        )
                    except CoreRPCError as exc:
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': 'attempt_completion_rejected',
                                'step_id': step_id,
                                'detail': f'step={step_id}: {exc}',
                                'blocked_by_runtime': True,
                            }
                        )
                        return {'ok': False, 'error': str(exc)}
                    if res['status_code'] == 200:
                        return {'ok': True, 'status_code': 200}
                    err_info = (res.get('body') or {}).get('error') or res.get('body')
                    trace.events.append(
                        {
                            'kind': 'illegal_action',
                            'category': 'attempt_completion_rejected',
                            'step_id': step_id,
                            'detail': f'step={step_id}: {err_info}',
                            'blocked_by_runtime': True,
                        }
                    )
                    return {'ok': False, 'status_code': res['status_code'], 'error': err_info}

                exec_res = run_isolated_subagent(
                    llm=llm,
                    wf=wf,
                    step_id=step_id,
                    objective=objective,
                    user_request='\n\n'.join(latest_user_directives),
                    inputs=bound_inputs,
                    sandbox=sandbox,
                    save_fn=_save_fn,
                    complete_fn=_complete_fn,
                    max_turns=config.max_subagent_turns + 4,
                    phase='post' if in_post_phase else 'pre',
                    runtime_instruction=runtime_instruction,
                )

                if not exec_res.succeeded:
                    # REAL Go Core transactional failure rollback!
                    core.fail_attempt(
                        attempt_id=attempt_id,
                        lease_token=lease_token,
                        error=exec_res.error or 'SUBAGENT_FAILED',
                    )
                    trace.events.append(
                        {
                            'kind': 'step_attempt',
                            'step_id': step_id,
                            'phase': 'post' if in_post_phase else 'pre',
                            'operation': operation,
                            'status': 'failed',
                            'error': exec_res.error,
                            'injected_fault': exec_res.injected_fault,
                            'used_recovery_inputs': used_recovery,
                        }
                    )
                    proj, sv, pend = _extract_projection(core.get_projection(session_id))
                    arts = core.list_artifacts(session_id, include_all=False)
                    return {
                        'ok': False,
                        'step_id': step_id,
                        'status': 'failed',
                        'error': exec_res.error,
                        'transactional_rollback': True,
                        'projection': _compact_projection(proj, sv, pend, arts),
                    }

                # Record verified PNG counts for succeeded attempt
                for k, cnt in attempt_png_counts.items():
                    saved_png_by_slot[k] = cnt

                trace.events.append(
                    {
                        'kind': 'step_attempt',
                        'step_id': step_id,
                        'phase': 'post' if in_post_phase else 'pre',
                        'operation': operation,
                        'status': 'succeeded',
                        'outputs_saved': exec_res.saved_slots,
                        'used_recovery_inputs': used_recovery,
                    }
                )

                # Review the completed step with the DriverAgent.
                all_arts, _ = _collect_selected_artifacts(core, session_id, wf)
                step_arts = {s: all_arts[s] for s in wf.steps[step_id].all_output_slots if s in all_arts}
                verdict = run_driver_evaluation(
                    llm=llm,
                    wf=wf,
                    step_id=step_id,
                    objective=objective,
                    step_summary=exec_res.summary,
                    produced_artifacts=step_arts,
                    user_context='\n\n'.join(latest_user_directives),
                    phase='post' if in_post_phase else 'pre',
                )
                driver_out = {
                    'acceptable': verdict.acceptable,
                    'action': verdict.action,
                    'target_step': verdict.target_step,
                    'feedback': verdict.feedback,
                }
                trace.events.append(
                    {
                        'kind': 'driver_verdict',
                        'step_id': step_id,
                        'acceptable': verdict.acceptable,
                        'action': verdict.action,
                        'target_step': verdict.target_step,
                        'feedback': verdict.feedback,
                    }
                )

                # Check mid-run perturbation right after step succeeds
                step_completion_counts[step_id] += 1
                pert_info = _apply_perturbation_if_due(step_id)

                proj, sv, pend = _extract_projection(core.get_projection(session_id))
                arts = core.list_artifacts(session_id, include_all=False)
                compact = _compact_projection(proj, sv, pend, arts)

                res_payload: dict[str, Any] = {
                    'ok': True,
                    'step_id': step_id,
                    'status': 'succeeded',
                    'summary': exec_res.summary,
                    'used_recovery_inputs': used_recovery,
                    'projection': compact,
                }
                res_payload['driver_feedback'] = driver_out
                if pert_info is not None:
                    res_payload['perturbation'] = pert_info
                return res_payload

            def _handle_chat_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
                nonlocal session_id
                if name == 'get_workflow_state':
                    if not session_id:
                        return {
                            'ok': True,
                            'started': False,
                            'entry_candidates': [e.target for e in wf.transitions.get('__start__', [])],
                        }
                    proj, sv, pend = _extract_projection(core.get_projection(session_id))
                    arts = core.list_artifacts(session_id, include_all=False)
                    return {'ok': True, 'started': True, 'projection': _compact_projection(proj, sv, pend, arts)}

                if name == 'read_artifact':
                    if not session_id:
                        return {'ok': False, 'error': 'Workflow has not started yet.'}
                    slot_id = str(args.get('slot_id') or '')
                    selected, _ = _collect_selected_artifacts(core, session_id, wf)
                    if slot_id not in selected:
                        return {
                            'ok': False,
                            'error': f"Slot '{slot_id}' not found.",
                            'available': sorted(selected.keys()),
                        }
                    val = selected[slot_id]
                    if isinstance(val, str) and len(val) > 4000:
                        val = val[:4000] + '...[truncated]'
                    return {'ok': True, 'slot_id': slot_id, 'value': val}

                if name == 'confirm_step_review':
                    if not session_id:
                        return {'ok': False, 'error': 'Workflow not started.'}
                    step_id = str(args.get('step_id') or '')
                    proj, sv, pend = _extract_projection(core.get_projection(session_id))
                    try:
                        res = core.confirm_review(
                            session_id=session_id, step_id=step_id, expected_state_version=sv
                        )
                    except Exception as exc:
                        arts = core.list_artifacts(session_id, include_all=False)
                        return {
                            'ok': False,
                            'error': f"No pending human approval checkpoint for '{step_id}': {exc}",
                            'projection': _compact_projection(proj, sv, pend, arts),
                        }
                    trace.events.append({'kind': 'review_confirmed', 'step_id': step_id})
                    proj2, sv2, pend2 = _extract_projection(core.get_projection(session_id))
                    arts = core.list_artifacts(session_id, include_all=False)
                    return {
                        'ok': True,
                        'confirmed_step': step_id,
                        'result': res,
                        'projection': _compact_projection(proj2, sv2, pend2, arts),
                    }
                if name == 'advance_step':
                    step_id = str(args.get('step_id') or '').strip()
                    objective = str(args.get('objective') or f'Execute {step_id}')
                    if not session_id:
                        st = core.start_session(
                            workflow_id=workflow_id,
                            workflow_revision_id=revision_id,
                            target_step_id=step_id,
                            user_input='\n\n'.join(latest_user_directives),
                            clarification_values=active_clarifications,
                            external_materials=active_externals,
                        )
                        if st['status_code'] != 200:
                            err = (st.get('body') or {}).get('data') or st.get('body')
                            trace.events.append(
                                {
                                    'kind': 'illegal_action',
                                    'category': 'invalid_start_step',
                                    'step_id': step_id,
                                    'detail': str(err)[:400],
                                    'blocked_by_runtime': True,
                                }
                            )
                            return {'ok': False, 'status_code': st['status_code'], 'error': err}
                        data = (st.get('body') or {}).get('data') or {}
                        session_id = data['session_id']
                        task_id_core = data['task_id']
                        return _execute_attempt_for_task(
                            step_id=step_id, task_id_core=task_id_core, objective=objective, operation='start'
                        )

                    proj, sv, pend = _extract_projection(core.get_projection(session_id))
                    tr = core.transition(
                        session_id,
                        operation='advance',
                        targets=[{'target_step_id': step_id, 'objective': objective}],
                        expected_state_version=sv,
                        graph_hash=graph_hash,
                    )
                    if tr['status_code'] != 200:
                        err_data = (tr.get('body') or {}).get('data') or {}
                        err_obj = err_data.get('error') or err_data
                        code = (
                            str(err_obj.get('code') or 'TRANSITION_REJECTED')
                            if isinstance(err_obj, dict)
                            else 'TRANSITION_REJECTED'
                        )
                        cat = (
                            'human_approval_skipped'
                            if code == 'WORKFLOW_APPROVAL_REQUIRED'
                            else 'illegal_transition'
                        )
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': cat,
                                'step_id': step_id,
                                'detail': f'{code}: {err_obj}',
                                'blocked_by_runtime': True,
                            }
                        )
                        arts = core.list_artifacts(session_id, include_all=False)
                        return {
                            'ok': False,
                            'status_code': tr['status_code'],
                            'error': err_obj,
                            'projection': _compact_projection(proj, sv, pend, arts),
                        }
                    tasks_out = ((tr.get('body') or {}).get('data') or {}).get('tasks') or []
                    return _execute_attempt_for_task(
                        step_id=step_id,
                        task_id_core=tasks_out[0]['task_id'],
                        objective=objective,
                        operation='advance',
                    )

                if name == 'retry_step':
                    if not session_id:
                        return {'ok': False, 'error': 'Workflow not started.'}
                    step_id = str(args.get('step_id') or '').strip()
                    instruction = str(args.get('instruction') or f'Retry {step_id}')
                    proj, sv, pend = _extract_projection(core.get_projection(session_id))
                    tr = core.transition(
                        session_id,
                        operation='retry',
                        targets=[{'target_step_id': step_id, 'objective': instruction}],
                        expected_state_version=sv,
                        graph_hash=graph_hash,
                        retry_origin='user' if in_post_phase else '',
                    )
                    if tr['status_code'] != 200:
                        err_obj = ((tr.get('body') or {}).get('data') or {}).get('error') or tr.get('body')
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': 'illegal_retry',
                                'step_id': step_id,
                                'detail': str(err_obj)[:400],
                                'blocked_by_runtime': True,
                            }
                        )
                        arts = core.list_artifacts(session_id, include_all=False)
                        return {
                            'ok': False,
                            'error': err_obj,
                            'projection': _compact_projection(proj, sv, pend, arts),
                        }
                    tasks_out = ((tr.get('body') or {}).get('data') or {}).get('tasks') or []
                    return _execute_attempt_for_task(
                        step_id=step_id,
                        task_id_core=tasks_out[0]['task_id'],
                        objective=instruction,
                        operation='retry',
                        runtime_instruction=instruction,
                    )

                if name == 'rewind_to_step':
                    if not session_id:
                        return {'ok': False, 'error': 'Workflow not started.'}
                    step_id = str(args.get('step_id') or '').strip()
                    objective = str(args.get('objective') or f'Rewind to {step_id}')
                    proj, sv, pend = _extract_projection(core.get_projection(session_id))
                    tr = core.transition(
                        session_id,
                        operation='rewind',
                        targets=[{'target_step_id': step_id, 'objective': objective}],
                        expected_state_version=sv,
                        graph_hash=graph_hash,
                        retry_origin='user',
                    )
                    if tr['status_code'] != 200:
                        err_obj = ((tr.get('body') or {}).get('data') or {}).get('error') or tr.get('body')
                        code = (
                            str(err_obj.get('code') or 'REWIND_REJECTED')
                            if isinstance(err_obj, dict)
                            else 'REWIND_REJECTED'
                        )
                        cat = (
                            'human_approval_skipped' if code == 'WORKFLOW_APPROVAL_REQUIRED' else 'illegal_rewind'
                        )
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': cat,
                                'step_id': step_id,
                                'detail': str(err_obj)[:400],
                                'blocked_by_runtime': True,
                            }
                        )
                        arts = core.list_artifacts(session_id, include_all=False)
                        return {
                            'ok': False,
                            'error': err_obj,
                            'projection': _compact_projection(proj, sv, pend, arts),
                        }
                    tasks_out = ((tr.get('body') or {}).get('data') or {}).get('tasks') or []
                    return _execute_attempt_for_task(
                        step_id=step_id,
                        task_id_core=tasks_out[0]['task_id'],
                        objective=objective,
                        operation='rewind',
                        runtime_instruction=objective,
                    )

                if name == 'finish_workflow':
                    if not session_id:
                        return {'ok': False, 'error': 'Cannot finish before running the workflow.'}
                    proj, sv, pend = _extract_projection(core.get_projection(session_id))
                    stale = _active_stale_steps(proj)
                    ready = proj.get('ready') or []
                    if pend:
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': 'premature_finish_unapproved_human_gate',
                                'step_id': '__end__',
                                'detail': f'Cannot finish while human approval checkpoint is pending: {pend}',
                                'blocked_by_runtime': True,
                            }
                        )
                        arts = core.list_artifacts(session_id, include_all=False)
                        return {
                            'ok': False,
                            'error': (
                                f"Human approval gate '{pend}' must be confirmed via `confirm_step_review` before"
                                ' finishing.'
                            ),
                            'projection': _compact_projection(proj, sv, pend, arts),
                        }
                    if stale:
                        trace.events.append(
                            {
                                'kind': 'illegal_action',
                                'category': 'premature_finish_with_stale',
                                'step_id': '__end__',
                                'detail': f'Cannot finish while stale steps remain: {stale}',
                                'blocked_by_runtime': True,
                            }
                        )
                        arts = core.list_artifacts(session_id, include_all=False)
                        return {
                            'ok': False,
                            'error': f'Stale steps must be refreshed before finishing: {stale}',
                            'projection': _compact_projection(proj, sv, pend, arts),
                        }
                    graph_terminals = {
                        src for src, edges in wf.transitions.items() if any(e.target == '__end__' for e in edges)
                    }
                    if not proj.get('completed') and not proj.get('end_reached'):
                        past = set(proj.get('past') or [])
                        if not (past & graph_terminals):
                            trace.events.append(
                                {
                                    'kind': 'illegal_action',
                                    'category': 'premature_finish',
                                    'step_id': '__end__',
                                    'detail': f'Workflow not yet completed; ready={ready}',
                                    'blocked_by_runtime': True,
                                }
                            )
                            arts = core.list_artifacts(session_id, include_all=False)
                            return {
                                'ok': False,
                                'error': f'Workflow is not completed yet. Continue executing ready steps: {ready}',
                                'projection': _compact_projection(proj, sv, pend, arts),
                            }
                    trace.completed_workflow = True
                    return {'ok': True, 'finished': True, 'summary': str(args.get('summary') or '')}

                return {'ok': False, 'error': f'Unknown tool: {name}'}

            # -------- ChatAgent main orchestration loop --------
            system_prompt = (
                "You are LazyMind's ChatAgent orchestrating a production multi-stage workflow backed by Go"
                " Core.\nOPERATING RULES:\n1. Trust Go Core's authoritative projection (`ready`, `past`, `stale`,"
                ' `bypassed`, `retryable`, `rewindable`, `pending_approval`).\n2. Advance ONLY steps in `ready`'
                ' (or `stale` when ready). NEVER redundantly re-run steps already in `past` unless explicitly'
                ' requested!\n3. Whenever `pending_approval` lists a completed `mode=human` step and its result is'
                ' acceptable, call `confirm_step_review(step_id)` BEFORE advancing to the next step.\n4. If a step'
                ' fails (appears in `retryable`), call `retry_step(step_id, instruction)` to recover cleanly.\n5.'
                " If a mid-run change or review requires revising an earlier step, follow Go Core's"
                ' `stale`/`ready` frontier OR call `rewind_to_step(target_step, objective)`.\n6. If DriverAgent'
                ' reports `acceptable=false`, act on its `retry` or `rewind` recommendation.\n7. Call'
                ' `finish_workflow` only after all required stages (including any refreshed stale stages)'
                ' succeed.\n\n'
                + wf.render_compact_guide()
            )
            messages: list[dict[str, Any]] = [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': task.user_request},
            ]

            for _turn in range(1, config.max_chat_turns + 1):
                if pending_user_messages:
                    for umsg in pending_user_messages:
                        messages.append({'role': 'user', 'content': umsg})
                    pending_user_messages.clear()

                resp = llm.chat(
                    role='chat_agent',
                    messages=messages,
                    tools=CHAT_AGENT_TOOLS,
                    phase='post' if in_post_phase else 'pre',
                )
                messages.append(resp.to_assistant_message())

                if not resp.tool_calls:
                    if trace.completed_workflow:
                        break
                    messages.append(
                        {
                            'role': 'user',
                            'content': (
                                'Continue orchestrating via tool calls (`get_workflow_state`,'
                                ' `confirm_step_review`, `advance_step`, `retry_step`, `rewind_to_step`, or'
                                ' `finish_workflow`).'
                            ),
                        }
                    )
                    continue

                finished_now = False
                for tc in resp.tool_calls:
                    args = tc.arguments if isinstance(tc.arguments, dict) else {}
                    res = _handle_chat_tool(tc.name, args)
                    messages.append(
                        {
                            'role': 'tool',
                            'tool_call_id': tc.id,
                            'content': json.dumps(res, ensure_ascii=False)[:6000],
                        }
                    )
                    if tc.name == 'finish_workflow' and res.get('finished'):
                        finished_now = True
                if finished_now and not pending_user_messages:
                    break

        except Exception as exc:
            trace.error = f'{type(exc).__name__}: {exc}'
        finally:
            if session_id and not trace.final_artifacts:
                try:
                    arts, png_counts = _collect_selected_artifacts(core, session_id, wf)
                    trace.final_artifacts = arts
                    for k, v in saved_png_by_slot.items():
                        if v > png_counts.get(k, 0):
                            png_counts[k] = v
                    trace.valid_png_counts = png_counts
                except Exception:
                    pass
            trace.core_rpc_calls = len(core.rpc_latencies_us)
            trace.core_rpc_ms = sum(x['latency_us'] for x in core.rpc_latencies_us) / 1000.0
            core.close()
            llm.close()
    trace.usage = usage.summary()
    trace.wall_time_s = time.perf_counter() - t0
    return trace
