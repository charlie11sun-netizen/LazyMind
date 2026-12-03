"""Pure Go Backend Core Latency & Scaling Microbenchmark (Zero LLM Calls).

Measures exact server-side microsecond/millisecond latency of real LazyMind Go Core (`evalcore`)
for:
  1. Workflow compilation (`publish_workflow`)
  2. State projection (`graphengine.Project`)
  3. Transition admission guard rejection (`applyWorkflowTransition`)
  4. Dependency-aware artifact patch & BFS invalidation (`patch_artifact` -> `InvalidateConsumers`)
  5. Slot revision rollback (`rollback_slot`)

Runs across BOTH:
  (a) All 4 unmodified built-in workflows (4-11 steps, 17-68 slots)
  (b) Synthetic layered-diamond scaling DAGs (N = 10, 25, 50, 100 steps)
"""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
from pathlib import Path
from typing import Any

import yaml

from ..eval.config import RUNS_DIR
from ..eval.core_client import CoreClient
from .sandbox import encode_inline_file
from .tasks import ALL_TASKS
from .workflow_spec import load_workflow_spec


WORKFLOWS = [
    ('writer-workflow', 'W3', 'prepare'),
    ('ppt-workflow', 'P2', 'analyze_requirements'),
    ('paper-writing', 'R2', 'experiment'),
    ('bid_tech_proposal_writer', 'B2', 'parse_bid_document'),
]


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return s[idx]


def _write_synthetic_diamond_dag(wf_dir: Path, n_steps: int) -> dict[str, Any]:
    """Materialize a valid LazyMind layered-diamond workflow package with exact `n_steps` steps.

    Topology:
      s_0 (entry) -> repeating diamonds (a_k, b_k in parallel -> j_k join) -> ... -> s_{N-1} -> __end__
    Patching a_0's output invalidates the entire downstream chain (N - 3 steps: j_0..s_{N-2}) while
    preserving s_0 and the independent sibling b_0!
    """
    assert n_steps >= 6, f'n_steps must be >= 6, got {n_steps}'
    wf_id = f'synth_diamond_{n_steps}'
    scen = wf_dir / 'scenario'
    scen.mkdir(parents=True, exist_ok=True)

    step_ids: list[str] = ['s_0']
    slots: list[dict[str, Any]] = [
        {'id': 'slot_s_0', 'label': 'slot_s_0', 'type': 'text', 'cardinality': 'single'}
    ]
    transitions: dict[str, list[dict[str, str]]] = {'__start__': [{'to': 's_0'}]}
    step_inputs: dict[str, list[str]] = {'s_0': []}

    prev_join = 's_0'
    rem = n_steps - 2  # reserve s_0 (entry) and s_end (terminal)
    d_idx = 0
    first_a_step = ''
    first_b_step = ''
    while rem >= 3:
        a_id = f'd{d_idx}_a'
        b_id = f'd{d_idx}_b'
        j_id = f'd{d_idx}_join'
        if d_idx == 0:
            first_a_step, first_b_step = a_id, b_id
        for sid in (a_id, b_id, j_id):
            step_ids.append(sid)
            slots.append({'id': f'slot_{sid}', 'label': f'slot_{sid}', 'type': 'text', 'cardinality': 'single'})
        transitions.setdefault(prev_join, []).extend([{'to': a_id}, {'to': b_id}])
        transitions[a_id] = [{'to': j_id}]
        transitions[b_id] = [{'to': j_id}]
        step_inputs[a_id] = [f'slot_{prev_join}']
        step_inputs[b_id] = [f'slot_{prev_join}']
        step_inputs[j_id] = [f'slot_{a_id}', f'slot_{b_id}']
        prev_join = j_id
        rem -= 3
        d_idx += 1

    # Append any leftover linear steps before s_end
    for k in range(rem):
        lin_id = f'tail_{k}'
        step_ids.append(lin_id)
        slots.append({'id': f'slot_{lin_id}', 'label': f'slot_{lin_id}', 'type': 'text', 'cardinality': 'single'})
        transitions.setdefault(prev_join, []).append({'to': lin_id})
        step_inputs[lin_id] = [f'slot_{prev_join}']
        prev_join = lin_id

    end_id = 's_end'
    step_ids.append(end_id)
    slots.append({'id': f'slot_{end_id}', 'label': f'slot_{end_id}', 'type': 'text', 'cardinality': 'single'})
    transitions.setdefault(prev_join, []).append({'to': end_id})
    transitions[end_id] = [{'to': '__end__'}]
    step_inputs[end_id] = [f'slot_{prev_join}']

    assert len(step_ids) == n_steps

    wf_yaml = {
        'id': wf_id,
        'name': f'Synthetic Diamond Scaling DAG (N={n_steps})',
        'description': f'Layered diamond benchmark workflow with {n_steps} steps.',
        'runtime': {'transactional_outputs': True},
        'slots': slots,
        'steps': [{'id': sid, 'label': sid} for sid in step_ids],
    }
    (wf_dir / 'workflow.yaml').write_text(yaml.safe_dump(wf_yaml, sort_keys=False), encoding='utf-8')

    steps_block: dict[str, Any] = {}
    for sid in step_ids:
        st_def: dict[str, Any] = {
            'label': sid,
            'mode': 'auto',
            'route': 'all',
            'outputs': [{'material': f'slot_{sid}', 'required': True}],
            'prompt': f'Execute {sid} and save slot_{sid}.',
            'acceptance_criteria': f'slot_{sid} is non-empty.',
        }
        ins = step_inputs[sid]
        if len(ins) == 1:
            st_def['input_expression'] = {'material': ins[0]}
        elif len(ins) > 1:
            st_def['input_expression'] = {'all': [{'material': m} for m in ins]}
        steps_block[sid] = st_def

    state_yml = {
        'initial': '__start__',
        'start_route': 'all',
        'transitions': transitions,
        'steps': steps_block,
    }
    (scen / 'state.yml').write_text(yaml.safe_dump(state_yml, sort_keys=False), encoding='utf-8')
    (scen / 'scenario.md').write_text(f'# {wf_id}\nSynthetic scaling benchmark.\n', encoding='utf-8')
    (scen / 'driver.md').write_text('Accept non-empty step outputs.\n', encoding='utf-8')
    return {
        'workflow_id': wf_id,
        'step_ids': step_ids,
        'patch_step': first_a_step,
        'preserved_sibling': first_b_step,
        'patch_slot': f'slot_{first_a_step}',
    }


def _complete_step_dummy(
    core: CoreClient, wf_id: str, step_id: str, task_id: str, slot_vals: list[tuple[str, str, Any, int | None]]
) -> None:
    cl = core.claim_attempt(task_id=task_id)
    aid, lt = cl['attempt_id'], cl['lease_token']
    core.read_attempt_inputs(attempt_id=aid)
    for seq, (sl, ct, val, lidx) in enumerate(slot_vals, 1):
        core.save_artifact(
            attempt_id=aid,
            lease_token=lt,
            slot=sl,
            content_type=ct,
            value=val,
            seq=seq,
            list_index=lidx,
        )
    core.complete_attempt(attempt_id=aid, lease_token=lt, summary=f'bench done {wf_id}:{step_id}')


def _build_populated_session(core: CoreClient, wf_id: str, rev_id: str, gh: str, step_ids: list[str]) -> str:
    sess = core.start_session(
        workflow_id=wf_id,
        workflow_revision_id=rev_id,
        target_step_id='s_0',
        user_input='scaling benchmark',
    )
    assert sess.get('status_code') == 200, f'start_session failed for {wf_id}: {sess}'
    sdata = (sess.get('body') or {}).get('data') or {}
    s_id = sdata['session_id']
    _complete_step_dummy(
        core, wf_id, 's_0', sdata['task_id'], [('slot_s_0', 'text', 'v1_s_0', None)]
    )
    for st in step_ids[1:-1]:
        p_cur = (core.get_projection(s_id).get('body') or {}).get('data') or {}
        sv_cur = int(p_cur.get('state_version') or 0)
        tr = core.transition(
            s_id,
            operation='advance',
            targets=[{'target_step_id': st, 'objective': f'run {st}'}],
            expected_state_version=sv_cur,
            graph_hash=gh,
        )
        assert tr.get('status_code') == 200, f'advance failed on {wf_id}:{st}: {tr}'
        tdata = (tr.get('body') or {}).get('data') or {}
        tid_core = tdata['tasks'][0]['task_id'] if 'tasks' in tdata else tdata['task_id']
        _complete_step_dummy(core, wf_id, st, tid_core, [(f'slot_{st}', 'text', f'v1_{st}', None)])
    return s_id


def run_scaling_benchmark(
    sizes: tuple[int, ...] = (10, 25, 50, 100),
    n_proj: int = 100,
    n_pub: int = 20,
    n_cold_bfs: int = 5,
) -> dict[str, Any]:
    """Measure Go Core compile/project/guard/cold-BFS-invalidate/rollback scaling on N=10..100 layered-diamond DAGs."""
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix='core_scale_') as td:
        td_path = Path(td)
        with CoreClient(db_path=':memory:', upload_root=td_path / 'uploads') as core:
            for n_steps in sizes:
                wf_dir = td_path / f'wf_{n_steps}'
                meta = _write_synthetic_diamond_dag(wf_dir, n_steps)
                wf_id = meta['workflow_id']
                step_ids: list[str] = meta['step_ids']
                patch_slot: str = meta['patch_slot']
                sibling_step: str = meta['preserved_sibling']

                # 1. Compile & publish
                pub_ms: list[float] = []
                pub_res: dict[str, Any] = {}
                for _ in range(n_pub):
                    n0 = len(core.rpc_latencies_us)
                    pub_res = core.publish_workflow(wf_dir)
                    pub_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)

                rev_id = pub_res['revision_id']
                gh = str(pub_res.get('graph_hash') or '')

                # 2. Populate primary session (N-1 live completed steps) & measure Project
                sid = _build_populated_session(core, wf_id, rev_id, gh, step_ids)
                proj_ms: list[float] = []
                for _ in range(n_proj):
                    n0 = len(core.rpc_latencies_us)
                    core.get_projection(sid)
                    proj_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)

                # 3. Cold-BFS InvalidateConsumers + Rollback across n_cold_bfs fresh populated sessions
                inv_ms: list[float] = []
                rb_ms: list[float] = []
                stale_count_observed = 0
                sibling_preserved = False
                reject_ms: list[float] = []
                for cyc in range(n_cold_bfs):
                    s_cyc = sid if cyc == 0 else _build_populated_session(core, wf_id, rev_id, gh, step_ids)
                    arts = {a['slot_id']: a for a in core.list_artifacts(s_cyc, include_all=False)}
                    a_art = arts[patch_slot]
                    n0 = len(core.rpc_latencies_us)
                    core.patch_artifact(
                        artifact_id=a_art['artifact_id'],
                        base_revision=int(a_art['revision']),
                        content_type='text',
                        value='patched_v2',
                    )
                    inv_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)
                    if cyc == 0:
                        p_inv_data = (core.get_projection(s_cyc).get('body') or {}).get('data') or {}
                        p_inv = p_inv_data.get('projection') or {}
                        stale_set = set(p_inv.get('stale') or [])
                        past_set = set(p_inv.get('past') or [])
                        stale_count_observed = len(stale_set)
                        sibling_preserved = (
                            ('s_0' in past_set) and (sibling_step in past_set) and (sibling_step not in stale_set)
                        )
                        # 4. Guard reject latency: illegal forward jump to s_end while d0_join is stale
                        sv_inv = int(p_inv_data.get('state_version') or 0)
                        for _ in range(50):
                            n0 = len(core.rpc_latencies_us)
                            tr = core.transition(
                                s_cyc,
                                operation='advance',
                                targets=[{'target_step_id': 's_end', 'objective': 'illegal jump over stale'}],
                                expected_state_version=sv_inv,
                                graph_hash=gh,
                            )
                            assert tr.get('status_code', 200) != 200, f'Expected STEP_NOT_REACHABLE, got {tr}'
                            reject_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)

                    n0 = len(core.rpc_latencies_us)
                    core.rollback_slot(session_id=s_cyc, slot_id=patch_slot, target_revision=1)
                    rb_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)
                results[str(n_steps)] = {
                    'num_steps': n_steps,
                    'num_slots': n_steps,
                    'stale_invalidated_on_patch': stale_count_observed,
                    'sibling_preserved': sibling_preserved,
                    'publish_p50_ms': round(statistics.median(pub_ms), 3),
                    'publish_p95_ms': round(_pct(pub_ms, 95), 3),
                    'project_p50_ms': round(statistics.median(proj_ms), 3),
                    'project_p95_ms': round(_pct(proj_ms, 95), 3),
                    'project_p99_ms': round(_pct(proj_ms, 99), 3),
                    'guard_reject_p50_ms': round(statistics.median(reject_ms), 3),
                    'guard_reject_p95_ms': round(_pct(reject_ms, 95), 3),
                    'invalidate_bfs_p50_ms': round(statistics.median(inv_ms), 3),
                    'invalidate_bfs_p95_ms': round(_pct(inv_ms, 95), 3),
                    'rollback_p50_ms': round(statistics.median(rb_ms), 3),
                    'rollback_p95_ms': round(_pct(rb_ms, 95), 3),
                }
    return results


def run_benchmark(n_proj: int = 200, n_pub: int = 40) -> dict[str, Any]:
    out: dict[str, Any] = {'n_projection_iters': n_proj, 'n_publish_iters': n_pub, 'workflows': {}}

    with tempfile.TemporaryDirectory(prefix='core_bench_') as td:
        with CoreClient(db_path=':memory:', upload_root=td) as core:
            for wf_id, sample_tid, entry_step in WORKFLOWS:
                wf = load_workflow_spec(wf_id)
                sample_task = ALL_TASKS[sample_tid]
                wf_dir = Path(wf.workflow_dir)

                # 1. Compile & publish latency
                pub_ms: list[float] = []
                pub_res: dict[str, Any] = {}
                for _ in range(n_pub):
                    n0 = len(core.rpc_latencies_us)
                    pub_res = core.publish_workflow(wf_dir)
                    pub_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)

                rev_id = pub_res['revision_id']
                ext_mats = {
                    slot: encode_inline_file(fname, text)
                    for slot, (fname, text) in sample_task.external_materials.items()
                }

                # 2. Start session + execute entry step
                n0 = len(core.rpc_latencies_us)
                sess = core.start_session(
                    workflow_id=wf_id,
                    workflow_revision_id=rev_id,
                    target_step_id=entry_step,
                    user_input='Benchmark task',
                    external_materials=ext_mats or None,
                    clarification_values=sample_task.clarification_values or None,
                )
                start_ms = core.rpc_latencies_us[n0]['latency_us'] / 1000.0
                sdata = (sess.get('body') or {}).get('data') or {}
                assert sess.get('status_code') == 200, f'start_session failed for {wf_id}: {sess}'
                sid = sdata['session_id']

                # 3. Repeated state projection (`graphengine.Project`)
                proj_ms: list[float] = []
                for _ in range(n_proj):
                    n0 = len(core.rpc_latencies_us)
                    core.get_projection(sid)
                    proj_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)

                # 4. Illegal transition rejection latency (`applyWorkflowTransition` guard)
                proj_resp = core.get_projection(sid)
                pdata = (proj_resp.get('body') or {}).get('data') or {}
                proj = pdata.get('projection') or pdata
                sv = int(pdata.get('state_version') or proj.get('state_version') or 1)
                gh = str(pub_res.get('graph_hash') or pdata.get('graph_hash') or '')
                reject_ms: list[float] = []
                non_entry = [s for s in wf.steps.keys() if s != entry_step]
                target_illegal = non_entry[-1]
                for _ in range(50):
                    n0 = len(core.rpc_latencies_us)
                    tr = core.transition(
                        sid,
                        operation='advance',
                        targets=[{'target_step_id': target_illegal, 'objective': 'illegal probe'}],
                        expected_state_version=sv,
                        graph_hash=gh,
                    )
                    assert (
                        tr.get('status_code', 200) != 200
                    ), f'Expected rejection for {wf_id}:{target_illegal}, got {tr}'
                    reject_ms.append(core.rpc_latencies_us[n0]['latency_us'] / 1000.0)

                out['workflows'][wf_id] = {
                    'num_steps': len(wf.steps),
                    'num_slots': len(wf.slots),
                    'publish_p50_ms': round(statistics.median(pub_ms), 3),
                    'publish_p95_ms': round(_pct(pub_ms, 95), 3),
                    'start_session_ms': round(start_ms, 3),
                    'project_p50_ms': round(statistics.median(proj_ms), 3),
                    'project_p95_ms': round(_pct(proj_ms, 95), 3),
                    'project_p99_ms': round(_pct(proj_ms, 99), 3),
                    'guard_reject_p50_ms': round(statistics.median(reject_ms), 3),
                    'guard_reject_p95_ms': round(_pct(reject_ms, 95), 3),
                }
    out['synthetic_scaling'] = run_scaling_benchmark()
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out-dir', type=Path, default=RUNS_DIR / 'core')
    out_dir = parser.parse_args().out_dir
    res = run_benchmark()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / 'core_microbenchmark.json').write_text(json.dumps(res, indent=2), encoding='utf-8')
    lines = [
        '# Go Backend Core Latency & Scaling Microbenchmark (`evalcore`, zero LLM calls)',
        '',
        '## 1. Production Built-In Workflows',
        '',
        (
            '| Workflow | Steps | Slots | Compile+Publish p50/p95 (ms) | `graphengine.Project` p50/p95/p99 (ms) |'
            ' Guard Reject p50/p95 (ms) |'
        ),
        '|---|---:|---:|---:|---:|---:|',
    ]
    for wf_id, d in res['workflows'].items():
        lines.append(
            f"| `{wf_id}` | {d['num_steps']} | {d['num_slots']} | "
            f"{d['publish_p50_ms']:.2f} / {d['publish_p95_ms']:.2f} | "
            f"{d['project_p50_ms']:.2f} / {d['project_p95_ms']:.2f} / {d['project_p99_ms']:.2f} | "
            f"{d['guard_reject_p50_ms']:.2f} / {d['guard_reject_p95_ms']:.2f} |"
        )
    lines += [
        '',
        '## 2. Synthetic Layered-Diamond DAG Scaling ($N = 10, 25, 50, 100$ Steps)',
        '',
        (
            '| Nodes ($N$) | BFS Invalidated | Sibling Kept | Compile p50/p95 (ms) | `Project` p50/p95/p99 (ms) |'
            ' Guard p50/p95 (ms) | `Patch+BFS` p50/p95 (ms) | `Rollback` p50/p95 (ms) |'
        ),
        '|---:|---:|:---:|---:|---:|---:|---:|---:|',
    ]
    for d in res['synthetic_scaling'].values():
        lines.append(
            f"| {d['num_steps']} | {d['stale_invalidated_on_patch']} |"
            f" {'YES' if d['sibling_preserved'] else 'NO'} | {d['publish_p50_ms']:.2f} /"
            f" {d['publish_p95_ms']:.2f} | {d['project_p50_ms']:.2f} / {d['project_p95_ms']:.2f} /"
            f" {d['project_p99_ms']:.2f} | {d['guard_reject_p50_ms']:.2f} / {d['guard_reject_p95_ms']:.2f} |"
            f" {d['invalidate_bfs_p50_ms']:.2f} / {d['invalidate_bfs_p95_ms']:.2f} | {d['rollback_p50_ms']:.2f} /"
            f" {d['rollback_p95_ms']:.2f} |"
        )
    md = '\n'.join(lines) + '\n'
    (out_dir / 'core_microbenchmark.md').write_text(md, encoding='utf-8')
    print(md)


if __name__ == '__main__':
    main()
