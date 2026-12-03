"""Loader and canonical digest generator for unmodified LazyMind built-in workflows."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


from ..eval.config import REPO_ROOT

LAZYMIND_WORKFLOWS_ROOT = REPO_ROOT / 'workflows'


@dataclass(frozen=True)
class SlotSpec:
    id: str
    slot_type: str  # text | json | file | image
    cardinality: str  # single | list
    external: bool = False
    description: str = ''


@dataclass(frozen=True)
class InputRequirement:
    material: str
    required: bool = True
    alternatives: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutputSpec:
    material: str
    required: bool = True


@dataclass(frozen=True)
class EdgeSpec:
    source: str
    target: str
    when: str = ''


@dataclass(frozen=True)
class StepSpec:
    id: str
    label: str
    mode: str  # auto | human
    prompt: str
    acceptance_criteria: str
    inputs: tuple[InputRequirement, ...]
    outputs: tuple[OutputSpec, ...]
    skip_if_material: str = ''
    tools: tuple[str, ...] = ()

    @property
    def required_output_slots(self) -> list[str]:
        return [o.material for o in self.outputs if o.required]

    @property
    def all_output_slots(self) -> list[str]:
        return [o.material for o in self.outputs]


@dataclass
class WorkflowSpec:
    workflow_id: str
    workflow_dir: Path
    name: str
    description: str
    slots: dict[str, SlotSpec]
    steps: dict[str, StepSpec]
    transitions: dict[str, list[EdgeSpec]]
    clarification_fields: list[dict[str, Any]] = field(default_factory=list)
    scenario_md: str = ''
    driver_md: str = ''
    start_route: str = 'all'

    def step_order_bfs(self) -> list[str]:
        """Deterministic BFS topological order of declared steps."""
        seen: list[str] = []
        queue: list[str] = ['__start__']
        visited = {'__start__'}
        while queue:
            cur = queue.pop(0)
            for edge in self.transitions.get(cur, []):
                nxt = edge.target
                if nxt == '__end__':
                    continue
                if nxt not in visited and nxt in self.steps:
                    visited.add(nxt)
                    seen.append(nxt)
                    queue.append(nxt)
        for sid in self.steps:
            if sid not in visited:
                seen.append(sid)
        return seen

    def predecessors(self, step_id: str) -> list[str]:
        return [src for src, edges in self.transitions.items() for e in edges if e.target == step_id]

    def successors(self, step_id: str) -> list[EdgeSpec]:
        return list(self.transitions.get(step_id, []))

    def producer_of(self, slot_id: str) -> str | None:
        for sid, step in self.steps.items():
            if any(o.material == slot_id for o in step.outputs):
                return sid
        return None

    def consumers_of(self, slot_id: str) -> list[str]:
        out: list[str] = []
        for sid, step in self.steps.items():
            for inp in step.inputs:
                if inp.material == slot_id or slot_id in inp.alternatives:
                    out.append(sid)
                    break
        return out

    def render_compact_guide(self) -> str:
        """Render a faithful, concise specification digest shared symmetrically across systems."""
        lines: list[str] = [
            f'# Workflow Specification: {self.workflow_id} ({self.name})',
            f'Description: {self.description}',
            '',
            '## Transitions (Directed Control Graph)',
        ]
        for src in ['__start__'] + self.step_order_bfs():
            edges = self.transitions.get(src, [])
            if not edges:
                continue
            parts = []
            for e in edges:
                if e.when:
                    cond = ' '.join(e.when.split())
                    if len(cond) > 160:
                        cond = cond[:157] + '...'
                    parts.append(f'{e.target} [when: {cond}]')
                else:
                    parts.append(e.target)
            lines.append(f'- {src} -> ' + ' | '.join(parts))

        lines.append('')
        lines.append('## Steps, Modes, Skip Rules & Artifact Contracts')
        for sid in self.step_order_bfs():
            st = self.steps[sid]
            flags = [f'mode={st.mode}']
            if st.skip_if_material:
                flags.append(f'skip_if={st.skip_if_material} present')
            lines.append(f"### Step `{sid}` ({st.label}) [{', '.join(flags)}]")
            req_in = []
            for i in st.inputs:
                if i.required:
                    if i.alternatives:
                        req_in.append(f"{i.material} (or {'/'.join(i.alternatives)})")
                    else:
                        req_in.append(i.material)
            opt_in = [i.material for i in st.inputs if not i.required and not i.material.startswith('recovery_')]
            rec_in = [i.material for i in st.inputs if i.material.startswith('recovery_')]
            if req_in:
                lines.append(f"  Required inputs: {', '.join(req_in)}")
            if opt_in:
                lines.append(f"  Optional inputs: {', '.join(opt_in[:10])}")
            if rec_in:
                lines.append(f"  Recovery inputs (auto-bound on rewind): {', '.join(rec_in[:6])}")

            req_out = []
            opt_out = []
            for o in st.outputs:
                sl = self.slots.get(o.material)
                meta = f'{sl.slot_type}/{sl.cardinality}' if sl else 'text/single'
                entry = f'{o.material} ({meta})'
                if o.required:
                    req_out.append(entry)
                else:
                    opt_out.append(entry)
            if req_out:
                lines.append(f"  Required outputs: {', '.join(req_out)}")
            if opt_out:
                lines.append(f"  Optional outputs: {', '.join(opt_out)}")
            if st.acceptance_criteria:
                ac = ' '.join(st.acceptance_criteria.split())
                if len(ac) > 300:
                    ac = ac[:297] + '...'
                lines.append(f'  Acceptance: {ac}')

        return '\n'.join(lines)

    def render_step_brief(self, step_id: str, max_prompt_chars: int = 2400) -> str:
        """Concise, faithful step execution contract derived from unmodified state.yml."""
        st = self.steps[step_id]
        prompt_text = st.prompt.strip()
        if len(prompt_text) > max_prompt_chars:
            prompt_text = prompt_text[:max_prompt_chars] + '\n...[truncated for concise offline execution]'
        out_lines = []
        for o in st.outputs:
            sl = self.slots.get(o.material)
            stype = sl.slot_type if sl else 'text'
            card = sl.cardinality if sl else 'single'
            req_tag = 'REQUIRED' if o.required else 'optional'
            desc = f' — {sl.description}' if (sl and sl.description) else ''
            out_lines.append(f'- `{o.material}` [{req_tag}, type={stype}, cardinality={card}]{desc}')
        ac_block = f'\nAcceptance criteria:\n{st.acceptance_criteria.strip()}\n' if st.acceptance_criteria else ''
        return (
            f'Step `{st.id}` ({st.label}, mode={st.mode})\nDeclared output slots:\n'
            + '\n'.join(out_lines)
            + '\n'
            + ac_block
            + f'\nUpstream workflow step instructions (adapt to local offline sandbox tools):\n{prompt_text}'
        )


def load_workflow_spec(workflow_id: str, root: Path | None = None) -> WorkflowSpec:
    wf_root = root or LAZYMIND_WORKFLOWS_ROOT
    wf_dir = wf_root / workflow_id
    if not wf_dir.is_dir():
        raise FileNotFoundError(f'Workflow directory not found: {wf_dir}')
    wy = yaml.safe_load((wf_dir / 'workflow.yaml').read_text(encoding='utf-8')) or {}
    st = yaml.safe_load((wf_dir / 'scenario' / 'state.yml').read_text(encoding='utf-8')) or {}
    scen_p = wf_dir / 'scenario' / 'scenario.md'
    drv_p = wf_dir / 'scenario' / 'driver.md'
    scenario_md = scen_p.read_text(encoding='utf-8') if scen_p.exists() else ''
    driver_md = drv_p.read_text(encoding='utf-8') if drv_p.exists() else ''

    slots: dict[str, SlotSpec] = {}
    for raw in wy.get('slots') or []:
        sid = str(raw['id'])
        slots[sid] = SlotSpec(
            id=sid,
            slot_type=str(raw.get('type', 'text')),
            cardinality=str(raw.get('cardinality', 'single')),
            external=bool(raw.get('external', False)),
            description=str(raw.get('description') or '').strip(),
        )

    transitions: dict[str, list[EdgeSpec]] = {}
    for src, edges in (st.get('transitions') or {}).items():
        transitions[str(src)] = [
            EdgeSpec(
                source=str(src),
                target=str(e['to']),
                when=str(e.get('when') or '').strip(),
            )
            for e in (edges or [])
        ]

    steps: dict[str, StepSpec] = {}
    for sid, cfg in (st.get('steps') or {}).items():
        inputs: list[InputRequirement] = []
        for raw_in in cfg.get('inputs') or []:
            alts = tuple(
                str(a['material']) if isinstance(a, dict) else str(a) for a in (raw_in.get('alternatives') or [])
            )
            inputs.append(
                InputRequirement(
                    material=str(raw_in['material']),
                    required=bool(raw_in.get('required', True)),
                    alternatives=alts,
                )
            )
        outputs = tuple(
            OutputSpec(
                material=str(raw_out['material']),
                required=bool(raw_out.get('required', True)),
            )
            for raw_out in (cfg.get('outputs') or [])
        )
        skip_cfg = cfg.get('skip_if') or {}
        skip_mat = str(skip_cfg.get('material') or '') if isinstance(skip_cfg, dict) else ''
        steps[str(sid)] = StepSpec(
            id=str(sid),
            label=str(cfg.get('label') or sid),
            mode=str(cfg.get('mode') or 'auto'),
            prompt=str(cfg.get('prompt') or ''),
            acceptance_criteria=str(cfg.get('acceptance_criteria') or ''),
            inputs=tuple(inputs),
            outputs=outputs,
            skip_if_material=skip_mat,
            tools=tuple(str(t) for t in (cfg.get('tools') or [])),
        )

    return WorkflowSpec(
        workflow_id=str(wy.get('id') or workflow_id),
        workflow_dir=wf_dir,
        name=str(wy.get('name') or workflow_id),
        description=str(wy.get('description') or '').strip(),
        slots=slots,
        steps=steps,
        transitions=transitions,
        clarification_fields=list(wy.get('clarification_fields') or []),
        scenario_md=scenario_md,
        driver_md=driver_md,
        start_route=str(st.get('start_route') or 'all'),
    )
