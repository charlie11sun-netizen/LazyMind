"""Run the 20-task controlled workflow benchmark on LazyMind Go Core."""

import argparse
import concurrent.futures
import json
import math
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..eval.budget import BudgetLedger, TokenRates, write_json
from ..eval.config import EVALCORE_BIN, RUNS_DIR, EvalConfig
from ..eval.core_client import CoreClient
from ..real_eval.blind_judge import judge_candidates, load_judgments, prepare_candidates
from ..real_eval.checklist_eval import (
    ITEMS_PER_TASK,
    judge_checklist,
    load_checklist_results,
    load_task_checklists,
    prepare_checklist_candidates,
    write_checklist_report,
)
from ..real_eval.dqs import extract_deliverables_bundle
from ..real_eval.pairwise_race_eval import prepare_pairs, run_pairwise
from ..real_eval.report import render_summary
from ..real_eval.runner_lazymind import run_lazymind_task
from ..real_eval.scorer import score_trace
from ..real_eval.tasks import ALL_TASK_IDS, ALL_TASKS
from ..real_eval.workflow_spec import load_workflow_spec
from .export_dataset import DATASET_DIR, fixture_contents, task_bundle


def validate_dataset() -> None:
    bundle = json.loads((DATASET_DIR / 'tasks_20.json').read_text(encoding='utf-8'))
    rows = (DATASET_DIR / 'tasks_20.jsonl').read_text(encoding='utf-8').splitlines()
    if bundle != task_bundle() or [json.loads(row) for row in rows] != bundle['tasks']:
        raise ValueError('Task exports differ from the benchmark specifications')
    expected = {f'{group}{i}' for group in 'PWRB' for i in range(1, 6)}
    counts = [
        len(ALL_TASKS),
        len(bundle['splits']['regime_a_clean_routing_9']),
        len(bundle['splits']['regime_b_perturbation_recovery_11']),
    ]
    if set(ALL_TASKS) != expected or counts != [20, 9, 11]:
        raise ValueError('Expected 20 tasks with a 9/11 Regime A/B split')

    load_task_checklists()

    fixtures = {name: text for task in ALL_TASKS.values() for name, text in fixture_contents(task).items()}
    actual = {p.relative_to(DATASET_DIR).as_posix() for p in (DATASET_DIR / 'fixtures').rglob('*') if p.is_file()}
    if len(fixtures) != 51 or actual != set(fixtures):
        raise ValueError('Expected exactly the 51 declared offline fixtures')
    for name, text in fixtures.items():
        if (DATASET_DIR / name).read_text(encoding='utf-8') != text:
            raise ValueError(f'Fixture differs from its specification: {name}')


def preflight() -> None:
    validate_dataset()
    print('[PASS] 20 tasks (Regime A: 9, Regime B: 11), 240 checklist items and 51 fixtures')
    with CoreClient() as core:
        pong = core.call('ping')
        if pong.get('pong') is not True:
            raise ValueError(f'Unexpected Go Core heartbeat response: {pong}')
        print('[PASS] Go Core JSON-RPC heartbeat')
        for workflow_id in task_bundle()['workflows']:
            workflow = load_workflow_spec(workflow_id)
            published = core.publish_workflow(workflow.workflow_dir)
            if published.get('workflow_id') != workflow_id:
                raise ValueError(f'Go Core failed to publish {workflow_id}')
            print(f'[PASS] {workflow_id} ({len(workflow.steps)} steps, {len(workflow.slots)} slots)')
    print('Preflight PASS (0 LLM calls)')


@contextmanager
def lock_output(out_dir: Path):
    """Prevent two processes from using the same ledger and checkpoints concurrently."""
    if os.name == 'nt':
        from msvcrt import LK_NBLCK, locking
    else:
        from fcntl import LOCK_EX, LOCK_NB, flock

    with (out_dir / '.run.lock').open('a+b') as lock:
        try:
            if os.name == 'nt':
                lock.seek(0)
                locking(lock.fileno(), LK_NBLCK, 1)
            else:
                flock(lock.fileno(), LOCK_EX | LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f'Output directory is already locked: {out_dir}') from exc
        yield


def load_metrics(out_dir: Path, task_ids: list[str], *, require_all: bool = False) -> dict[str, dict[str, Any]]:
    metrics = {}
    for tid in task_ids:
        checkpoint = out_dir / 'traces' / f'{tid}__lazymind_full.json'
        if checkpoint.is_file():
            metrics[tid] = json.loads(checkpoint.read_bytes())['metrics']
    if not metrics:
        raise ValueError('No saved LazyMind traces match the selected tasks')
    if require_all and len(metrics) != len(task_ids):
        missing = ', '.join(tid for tid in task_ids if tid not in metrics)
        raise ValueError(f'Missing saved traces for: {missing}. Use --tasks to select a completed subset')
    return metrics


def write_summary(
    args: argparse.Namespace,
    task_ids: list[str],
    metrics: dict[str, dict[str, Any]],
    ledger: BudgetLedger | None = None,
) -> None:
    judgments = load_judgments(args.out_dir, list(metrics))
    checklists = load_checklist_results(args.out_dir, list(metrics))
    lines = render_summary(task_ids, metrics, judgments, args.token_auc_max, args.usd_auc_max, checklists)
    if ledger is not None:
        reserved = sum(ledger.reservations.values())
        lines.extend(['', f'Accounted cost: ${ledger.spent_usd:.4f}. Unreconciled estimates: ${reserved:.4f}.'])
    (args.out_dir / 'summary.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(f"Results: {args.out_dir / 'summary.md'}")


def run_tasks(args: argparse.Namespace, task_ids: list[str], config: EvalConfig, rates: TokenRates) -> int:
    out_dir = args.out_dir
    traces = out_dir / 'traces'
    deliverables = out_dir / 'deliverables'
    traces.mkdir(exist_ok=True)
    deliverables.mkdir(exist_ok=True)
    ledger = BudgetLedger(out_dir / 'usd_ledger.json', args.budget_usd, rates)
    workflows = {name: load_workflow_spec(name) for name in {ALL_TASKS[tid].workflow_id for tid in task_ids}}
    run_signature = {
        'model': config.model,
        'seed': config.seed,
        'temperature': config.temperature,
        'max_tokens': config.max_tokens,
        'token_limit_field': config.token_limit_field,
    }
    # Credentials and the provider URL stay out of all persisted outputs.
    metrics: dict[str, dict[str, Any]] = {}
    pending = []
    for tid in task_ids:
        filename = f'{tid}__lazymind_full.json'
        checkpoint = traces / filename
        if checkpoint.exists():
            if not args.resume:
                raise ValueError('Output already contains traces. Use --resume or choose another --out-dir')
            saved = json.loads(checkpoint.read_text(encoding='utf-8'))
            if saved.get('run_config') != run_signature:
                raise ValueError(f'{tid} uses different model or run settings. Choose another --out-dir')
            if not saved['metrics']['error'] and (deliverables / filename).is_file():
                metrics[tid] = saved['metrics']
                print(f'[RESUME] {tid}')
                continue
        pending.append(tid)

    def execute(tid: str) -> dict[str, Any]:
        task = ALL_TASKS[tid]
        workflow = workflows[task.workflow_id]
        trace = run_lazymind_task(task=task, wf=workflow, config=config, ledger=ledger)
        result = score_trace(trace, task, workflow).to_dict()
        filename = f'{tid}__lazymind_full.json'
        bundle = extract_deliverables_bundle(
            task=task,
            final_artifacts=trace.final_artifacts,
            workspace_extra_texts=trace.workspace_extra_texts,
            system_id=trace.system_id,
            model=trace.model,
            seed=trace.seed,
        )
        write_json(deliverables / filename, bundle)
        write_json(traces / filename, {'trace': trace.to_dict(), 'metrics': result, 'run_config': run_signature})
        return result

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(execute, tid): tid for tid in pending}
        for future in concurrent.futures.as_completed(futures):
            if future.cancelled():
                continue
            tid = futures[future]
            result = future.result()
            metrics[tid] = result
            if result['error']:
                print(f"[ERROR] {tid}: {result['error']}", file=sys.stderr)
                if args.stop_on_error or result['error'].startswith('BudgetExceededError:'):
                    for item in futures:
                        item.cancel()
            else:
                print(f"[DONE] {tid}: completed={result['task_completed']}, LLM calls={result['llm_calls']}")

    write_summary(args, task_ids, metrics, ledger)
    return int(len(metrics) != len(task_ids) or any(item['error'] for item in metrics.values()))


def finite_nonnegative(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError('expected a finite, non-negative number')
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--preflight', action='store_true', help='Check dataset and Go Core with zero LLM calls')
    action.add_argument('--list-tasks', action='store_true')
    action.add_argument('--report-only', action='store_true', help='Rebuild the report from saved traces')
    action.add_argument(
        '--blind-judge', action='store_true', help='Run independent blind review of saved deliverables'
    )
    action.add_argument(
        '--checklist-judge', action='store_true', help='Blind-score the 12 original checklist items per task'
    )
    action.add_argument(
        '--pairwise-against', type=Path, help='Compare with another agent’s deliverables directory'
    )
    parser.add_argument('--pairwise-out-dir', type=Path, help='Override the comparison output directory')
    parser.add_argument(
        '--dry-run', action='store_true', help='Print the run or blind-review plan with zero LLM calls'
    )
    tasks = parser.add_mutually_exclusive_group()
    tasks.add_argument('--tasks', help='Comma-separated task IDs, for example P2,B2')
    tasks.add_argument('--preset', choices=['all20'], default='all20')
    parser.add_argument('--out-dir', type=Path, default=RUNS_DIR / 'eval')
    parser.add_argument('--model', default=os.getenv('OPENAI_MODEL', ''), help='Overrides OPENAI_MODEL')
    parser.add_argument('--judge-model', default=os.getenv('OPENAI_JUDGE_MODEL', ''), help='Blind review model')
    parser.add_argument('--base-url', help='Overrides the OpenAI-compatible base URL')
    parser.add_argument('--token-auc-max', type=int, help='Common token limit for report AUC')
    parser.add_argument('--usd-auc-max', type=finite_nonnegative, help='Common USD limit for report AUC')
    parser.add_argument('--input-usd-per-million', type=finite_nonnegative)
    parser.add_argument('--output-usd-per-million', type=finite_nonnegative)
    parser.add_argument('--budget-usd', type=finite_nonnegative, default=5.0)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--seed', type=int, default=42, help='Trace metadata for the run')
    parser.add_argument('--temperature', type=finite_nonnegative)
    parser.add_argument('--max-tokens', type=int, default=8192)
    parser.add_argument(
        '--token-limit-field', choices=['max_completion_tokens', 'max_tokens'], default='max_completion_tokens'
    )
    parser.add_argument('--max-run-wall-s', type=finite_nonnegative, default=3600.0)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--stop-on-error', action='store_true')
    args = parser.parse_args()

    task_ids = list(dict.fromkeys(part.strip() for part in args.tasks.split(','))) if args.tasks else ALL_TASK_IDS
    unknown = set(task_ids).difference(ALL_TASKS)
    if unknown:
        parser.error(f"Unknown task IDs: {', '.join(sorted(unknown))}")
    if min(args.workers, args.max_tokens, args.max_run_wall_s) <= 0:
        parser.error('--workers, --max-tokens and --max-run-wall-s must be positive')

    if (args.token_auc_max is not None and args.token_auc_max <= 0) or args.usd_auc_max == 0:
        parser.error('AUC upper bounds must be positive')
    reviewing = args.blind_judge or args.checklist_judge or args.pairwise_against is not None
    if args.pairwise_out_dir is not None and args.pairwise_against is None:
        parser.error('--pairwise-out-dir requires --pairwise-against')
    if args.dry_run and (args.preflight or args.list_tasks or args.report_only):
        parser.error('--dry-run can preview an evaluation or blind review')

    if args.list_tasks:
        for tid in ALL_TASK_IDS:
            task = ALL_TASKS[tid]
            regime = 'B' if task.perturbations else 'A'
            print(f'{tid:<3}  {task.workflow_id:<26}  {regime}  {task.title}')
        return 0
    try:
        if args.preflight:
            preflight()
            return 0
        if args.report_only:
            with lock_output(args.out_dir):
                write_summary(args, task_ids, load_metrics(args.out_dir, task_ids))
            return 0
        model = args.judge_model if reviewing else args.model
        if args.dry_run:
            if args.pairwise_against is not None:
                pairs = prepare_pairs(
                    args.out_dir / 'deliverables',
                    args.pairwise_against,
                    task_ids,
                    require_all=bool(args.tasks),
                )
                print(f'[PASS] {len(pairs)} matched pairs, {2 * len(pairs)} blinded prompts (0 LLM calls)')
            elif args.blind_judge:
                metrics = load_metrics(args.out_dir, task_ids)
                candidates = prepare_candidates(args.out_dir, list(metrics))
                print(f'[PASS] {len(candidates)} blinded prompts checked (0 LLM calls)')
            elif args.checklist_judge:
                load_metrics(args.out_dir, task_ids, require_all=True)
                checklists = load_task_checklists()
                candidates = prepare_checklist_candidates(args.out_dir, task_ids, checklists)
                print(
                    f'[PASS] {len(candidates)} blinded prompts, {ITEMS_PER_TASK * len(candidates)} checklist items'
                    ' (0 LLM calls)'
                )
            else:
                print(
                    json.dumps(
                        {
                            'system': 'lazymind_full',
                            'tasks': task_ids,
                            'model': model or None,
                            'out_dir': str(args.out_dir),
                            'workers': args.workers,
                            'budget_usd': args.budget_usd,
                            'resume': args.resume,
                            'llm_calls': 0,
                        },
                        indent=2,
                    )
                )
            return 0

        api_key = os.getenv('OPENAI_API_KEY')
        base_url = os.getenv('OPENAI_BASE_URL')
        if reviewing:
            api_key = os.getenv('OPENAI_JUDGE_API_KEY') or api_key
            base_url = os.getenv('OPENAI_JUDGE_BASE_URL') or base_url
            if not model:
                parser.error('Set OPENAI_JUDGE_MODEL or --judge-model for blind review')
        elif not model:
            parser.error('Set OPENAI_MODEL or --model for a live run')
        if not api_key:
            parser.error('Set OPENAI_API_KEY (or OPENAI_JUDGE_API_KEY for blind review)')
        if args.input_usd_per_million is None or args.output_usd_per_million is None:
            parser.error("Set --input-usd-per-million and --output-usd-per-million to your provider's USD rates")
        if not reviewing and not EVALCORE_BIN.is_file():
            parser.error('Build evalcore first (see the benchmark README)')
        config = EvalConfig(
            model=model,
            api_key=api_key,
            base_url=args.base_url or base_url,
            seed=args.seed,
            temperature=args.temperature,
            max_tokens=args.max_tokens,
            token_limit_field=args.token_limit_field,
            max_run_wall_s=args.max_run_wall_s,
        )
        rates = TokenRates(args.input_usd_per_million, args.output_usd_per_million)
        if not reviewing:
            args.out_dir.mkdir(parents=True, exist_ok=True)
        with lock_output(args.out_dir):
            if args.pairwise_against is not None:
                pairs = prepare_pairs(
                    args.out_dir / 'deliverables',
                    args.pairwise_against,
                    task_ids,
                    require_all=bool(args.tasks),
                )
                pairwise_out = args.pairwise_out_dir or args.out_dir / 'pairwise'
                if pairwise_out.resolve() in {args.out_dir.resolve(), args.pairwise_against.resolve()}:
                    raise ValueError('Choose a separate directory for pairwise results')
                pairwise_out.mkdir(parents=True, exist_ok=True)
                with lock_output(pairwise_out):
                    run_pairwise(pairs, pairwise_out, config, rates, args.budget_usd, args.resume)
                return 0
            if args.blind_judge:
                metrics = load_metrics(args.out_dir, task_ids)
                candidates = prepare_candidates(args.out_dir, list(metrics))
                try:
                    judge_candidates(candidates, args.out_dir, config, rates, args.budget_usd, args.resume)
                finally:
                    write_summary(args, task_ids, metrics)
                return 0
            if args.checklist_judge:
                metrics = load_metrics(args.out_dir, task_ids, require_all=True)
                checklists = load_task_checklists()
                candidates = prepare_checklist_candidates(args.out_dir, task_ids, checklists)
                try:
                    return judge_checklist(
                        candidates,
                        checklists,
                        args.out_dir,
                        config,
                        rates,
                        args.budget_usd,
                        args.resume,
                        args.stop_on_error,
                    )
                finally:
                    write_checklist_report(args.out_dir, task_ids)
                    write_summary(args, task_ids, metrics)
            return run_tasks(args, task_ids, config, rates)
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        print(f'[FAIL] {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
