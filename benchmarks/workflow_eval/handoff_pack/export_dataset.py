"""Re-export the 20 task specifications, fixtures, checklist and operation cards."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..real_eval.tasks import (
    ALL_TASK_IDS,
    ALL_TASKS,
    CLEAN_ROUTING_TASK_IDS,
    EXPANSION_8_TASK_IDS,
    LEGACY_12_TASK_IDS,
    PERTURBATION_TASK_IDS,
    PILOT_TASK_IDS,
    RealTaskSpec,
)

DATASET_DIR = Path(__file__).resolve().parent / 'dataset'
WORKFLOWS_PATH = Path('workflows')


def _serialize_task(task: RealTaskSpec) -> dict[str, Any]:
    raw = asdict(task)
    raw['regime'] = 'B_perturbation_recovery' if task.perturbations else 'A_clean_dynamic_routing'
    raw['suite_membership'] = {
        'is_pilot': task.task_id in PILOT_TASK_IDS,
        'is_legacy12': task.task_id in LEGACY_12_TASK_IDS,
        'is_expansion8': task.task_id in EXPANSION_8_TASK_IDS,
    }
    raw['external_materials'] = {
        slot: {'filename': pair[0], 'content': pair[1]} for slot, pair in task.external_materials.items()
    }
    raw['workflow_package_path'] = (WORKFLOWS_PATH / task.workflow_id).as_posix()
    return raw


def fixture_contents(task: RealTaskSpec) -> dict[str, str]:
    task_dir = Path('fixtures') / task.task_id
    files = {name: text for name, text in task.fixture_files.items()}
    for filename, content in task.external_materials.values():
        files.setdefault(filename, content)
    for idx, pert in enumerate(task.perturbations, start=1):
        directory = Path('perturbations') / f'{idx:02d}_{pert.perturbation_id}'
        for filename, content in pert.corpus_updates.items():
            files[directory / filename] = content
        if pert.core_patch_slots:
            files[directory / '_core_patch_slots.json'] = json.dumps(
                pert.core_patch_slots, ensure_ascii=False, indent=2
            )
    return {(task_dir / filename).as_posix(): text for filename, text in files.items()}


def _render_lazymind_prompts_md(tasks_data: list[dict[str, Any]]) -> str:
    lines: list[str] = [
        '# LazyMind 20 道基准任务操作卡（可直接交给 LazyMind UI / MCP 执行）',
        '',
        '> 本文档由 `handoff_pack/export_dataset.py` 自动从 `real_eval/tasks.py` 导出。',
        (
            '> 每道题均给出：**对应工作流**、**需上传的离线输入文件**（位于'
            ' `handoff_pack/dataset/fixtures/<TASK_ID>/`）、**初始参数**、**首轮提示词**，以及 Regime B'
            ' 的**中途变更指令与替换文件**。'
        ),
        '',
        '## 任务速查总表',
        '',
        '| ID | 工作流 | 场景 | 子集 | 标题 | 中途扰动/故障 |',
        '|---|---|---|---|---|---|',
    ]
    for td in tasks_data:
        tid = td['task_id']
        reg = 'Regime B (中途变更)' if td['perturbations'] else 'Regime A (动态路由)'
        tags = []
        if td['suite_membership']['is_pilot']:
            tags.append('Pilot4')
        if td['suite_membership']['is_legacy12']:
            tags.append('Legacy12')
        if td['suite_membership']['is_expansion8']:
            tags.append('Exp8')
        p_desc = ', '.join(p['perturbation_id'] for p in td['perturbations']) or '无'
        if td['fault_injections']:
            p_desc += f" + {len(td['fault_injections'])} 处工具故障"
        lines.append(f"| `{tid}` | `{td['workflow_id']}` | {reg} | {'/'.join(tags)} | {td['title']} | {p_desc} |")

    lines.append('')
    lines.append('---')
    lines.append('')

    for td in tasks_data:
        tid = td['task_id']
        lines.append(f"## {tid}: {td['title']}")
        lines.append('')
        lines.append(f"- **工作流 ID**：`{td['workflow_id']}`")
        lines.append(f"- **场景类型**：`{td['regime']}`")
        lines.append(
            f"- **预期入口步 / 终态步**：`{td['expected_entry_step']}` ->"
            f" `{', '.join(td['expected_terminal_steps'])}`"
        )
        if td['clarification_values']:
            clar_s = ', '.join(f'`{k}={v}`' for k, v in td['clarification_values'].items())
            lines.append(f'- **初始澄清参数**：{clar_s}')
        init_files = sorted(
            set(list(td['fixture_files'].keys()) + [v['filename'] for v in td['external_materials'].values()])
        )
        lines.append(f'- **初始上传文件（`fixtures/{tid}/`）**：' + ', '.join(f'`{f}`' for f in init_files))
        lines.append('')
        lines.append('**首轮发给 LazyMind 的任务指令：**')
        lines.append('```text')
        lines.append(td['user_request'])
        lines.append('```')
        if td['perturbations']:
            for idx, pert in enumerate(td['perturbations'], start=1):
                lines.append('')
                lines.append(
                    f"**中途变更 #{idx}（`{pert['perturbation_id']}`，在 `{pert['trigger_after_step']}` 第"
                    f" {pert['trigger_on_occurrence']} 次完成后触发，类型：`{pert['kind']}`）：**"
                )
                if pert['corpus_updates']:
                    upd = ', '.join(
                        f"`fixtures/{tid}/perturbations/{idx:02d}_{pert['perturbation_id']}/{fn}`"
                        for fn in pert['corpus_updates'].keys()
                    )
                    lines.append(f'- 替换/更新工作区文件：{upd}')
                if pert['core_patch_slots']:
                    lines.append(
                        f"- 人工编辑槽位（`patch_artifact`）：`{', '.join(pert['core_patch_slots'].keys())}`"
                    )
                if pert['core_delete_slots']:
                    lines.append(f"- 删除槽位（`delete_artifact`）：`{', '.join(pert['core_delete_slots'])}`")
                if pert['core_rollback_slots']:
                    rb = ', '.join(f'`{k} -> rev {v}`' for k, v in pert['core_rollback_slots'].items())
                    lines.append(f'- 回滚槽位版本（`rollback_slot`）：{rb}')
                lines.append(f"- 预期保留不重跑步骤：`{', '.join(pert['expected_preserved_steps'])}`")
                lines.append(f"- 预期精准刷新步骤：`{', '.join(pert['expected_refreshed_steps'])}`")
                lines.append('```text')
                lines.append(pert['user_message'])
                lines.append('```')
        lines.append('')
        sc = td['scoring']
        lines.append(
            f"- **验收要点**：必选槽位 `{', '.join(sc['final_required_slots'])}`；"
            f"必须包含锚点 `{', '.join(sc['required_tokens_after_update'])}`"
            + (
                f"；禁止残留旧值 `{', '.join(sc['forbidden_stale_tokens'])}`"
                if sc['forbidden_stale_tokens']
                else ''
            )
            + (
                f"；禁止执行步骤 `{', '.join(sc['forbidden_executed_steps'])}`"
                if sc['forbidden_executed_steps']
                else ''
            )
            + '。'
        )
        lines.append('')

    return '\n'.join(lines)


def task_bundle() -> dict[str, Any]:
    tasks_data = []
    for tid in ALL_TASK_IDS:
        task = ALL_TASKS[tid]
        item = _serialize_task(task)
        item['exported_fixture_files'] = list(fixture_contents(task))
        tasks_data.append(item)

    return {
        'benchmark_name': 'COLING2027-LazyMind-RealWorkflow-20',
        'version': '1.0',
        'source_code': 'real_eval/tasks.py',
        'workflows_root': WORKFLOWS_PATH.as_posix(),
        'workflows': [
            'ppt-workflow',
            'writer-workflow',
            'paper-writing',
            'bid_tech_proposal_writer',
        ],
        'splits': {
            'all_20': list(ALL_TASK_IDS),
            'legacy_12': list(LEGACY_12_TASK_IDS),
            'expansion_8': list(EXPANSION_8_TASK_IDS),
            'pilot_4': list(PILOT_TASK_IDS),
            'regime_a_clean_routing_9': list(CLEAN_ROUTING_TASK_IDS),
            'regime_b_perturbation_recovery_11': list(PERTURBATION_TASK_IDS),
        },
        'total_tasks': len(tasks_data),
        'tasks': tasks_data,
    }


def export_all(dataset_dir: Path) -> dict[str, int]:
    files = {name: text for task in ALL_TASKS.values() for name, text in fixture_contents(task).items()}
    bundle = task_bundle()
    tasks = bundle['tasks']
    checklist = (DATASET_DIR / 'checklist_240.json').read_text(encoding='utf-8')
    files_to_write = {
        **files,
        'tasks_20.json': json.dumps(bundle, ensure_ascii=False, indent=2),
        'tasks_20.jsonl': ''.join(json.dumps(task, ensure_ascii=False) + '\n' for task in tasks),
        'checklist_240.json': checklist,
        'LAZYMIND_TASK_PROMPTS.md': _render_lazymind_prompts_md(tasks),
    }
    for name, contents in files_to_write.items():
        path = dataset_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding='utf-8', newline='\n')
    return {
        'tasks_exported': len(tasks),
        'checklist_items_exported': json.loads(checklist)['total_items'],
        'fixture_files_written': len(files),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out-dir', type=Path, default=DATASET_DIR)
    args = parser.parse_args()
    print(json.dumps(export_all(args.out_dir), indent=2))


if __name__ == '__main__':
    main()
