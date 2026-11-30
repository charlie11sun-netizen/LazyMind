"""Shared isolated Worker SubAgent and Driver/Critic evaluator used identically across
LazyMind, Ablations, B2 Static DAG, B3 Stateful Graph, and B4 Multi-Agent (LLM-State)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from ..eval.llm import LLMClient

from .sandbox import DeterministicSandbox, encode_inline_file, is_valid_png_bytes
from .workflow_spec import WorkflowSpec


@dataclass
class StepExecResult:
    succeeded: bool
    summary: str = ''
    error: str = ''
    saved_slots: list[str] = field(default_factory=list)
    injected_fault: bool = False
    turns_used: int = 0


@dataclass
class DriverVerdict:
    acceptable: bool
    action: str  # proceed | retry | rewind
    target_step: str = ''
    feedback: str = ''


SUBAGENT_TOOLS_EXTRA: list[dict[str, Any]] = [
    {
        'type': 'function',
        'function': {
            'name': 'save_artifact',
            'description': (
                "Save one declared output artifact for the current step. Match the slot's exact declared type:"
                " 'text', 'json', 'file', or 'image'. For 'file' slots: pass `filename` (e.g. 'draft.md' or"
                " 'cmd.json') and UTF-8 string or JSON `value`. For 'image' slots: first call"
                " `render_visual_asset(filename=...)`, then pass `content_type='image'` and"
                " `filename='<that.png>'`. For list slots: call `save_artifact` once per item with `seq=1, 2,"
                ' ...`.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'slot': {'type': 'string', 'description': 'Exact declared output slot ID.'},
                    'content_type': {'type': 'string', 'enum': ['text', 'json', 'file', 'image']},
                    'value': {
                        'description': (
                            'Content value (string for text/file, JSON object/array for json, optional'
                            ' caption/path for image).'
                        )
                    },
                    'filename': {
                        'type': 'string',
                        'description': 'Filename for file/image slots (e.g. outline.md, bg_1.png).',
                    },
                    'seq': {'type': 'integer', 'default': 1, 'description': '1-based item index for list slots.'},
                },
                'required': ['slot', 'content_type'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'finish_step',
            'description': 'Complete the current step after saving ALL required output artifacts.',
            'parameters': {
                'type': 'object',
                'properties': {
                    'summary': {
                        'type': 'string',
                        'description': 'Concise summary of produced outputs and key verified facts.',
                    }
                },
                'required': ['summary'],
            },
        },
    },
]


def prepare_artifact_payload(
    *,
    sandbox: DeterministicSandbox,
    slot: str,
    content_type: str,
    value: Any,
    filename: str = '',
) -> tuple[Any, int, str]:
    """Prepare Go Core / state payload for `save_artifact`.

    Returns `(payload, valid_png_count, error_message)`.
    Preserves `content_type` unmodified so Go Core / schema validators honestly reject mismatches!
    """
    ct = (content_type or 'text').strip().lower()
    if ct == 'image':
        fname = filename.strip()
        if not fname and isinstance(value, str):
            fname = value.strip()
        if not fname and isinstance(value, dict):
            fname = str(value.get('filename') or value.get('path') or value.get('name') or '').strip()
        if not fname:
            return None, 0, 'Image slot requires a PNG `filename` generated via render_visual_asset.'
        try:
            raw = sandbox.read_binary(fname)
        except Exception as exc:
            return (
                None,
                0,
                f"Image file '{fname}' not found in sandbox workspace ({exc}). Call render_visual_asset first.",
            )
        if not is_valid_png_bytes(raw):
            return None, 0, f"File '{fname}' is not a valid PNG image."
        return encode_inline_file(fname.split('/')[-1], raw), 1, ''

    if ct == 'file':
        fname = filename.strip() or f'{slot}.md'
        # If value references an existing workspace file verbatim and is short, read it if appropriate
        if value is None or value == '':
            try:
                raw_txt = sandbox.read_local_file(fname)
                if raw_txt.get('ok'):
                    value = raw_txt.get('content', '')
            except Exception:
                pass
        if value is None:
            value = ''
        return encode_inline_file(fname.split('/')[-1], value), 0, ''

    if ct == 'json':
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed, 0, ''
            except Exception:
                return {'raw': value}, 0, ''
        return value if value is not None else {}, 0, ''

    # text
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False), 0, ''
    return '' if value is None else str(value), 0, ''


def encode_patch_slot_value(wf: WorkflowSpec, slot_id: str, raw_val: Any) -> tuple[str, Any]:
    """Encode a perturbation slot patch value matching the workflow slot's declared content_type."""
    spec = wf.slots.get(slot_id)
    ct = spec.slot_type if spec else 'text'
    if ct == 'file' and isinstance(raw_val, str):
        return 'file', encode_inline_file(f'{slot_id}.md', raw_val)
    if ct == 'json':
        return 'json', raw_val
    if ct == 'file':
        return 'file', raw_val
    return 'text', raw_val


def run_isolated_subagent(
    *,
    llm: LLMClient,
    wf: WorkflowSpec,
    step_id: str,
    objective: str,
    user_request: str,
    inputs: dict[str, Any],
    sandbox: DeterministicSandbox,
    save_fn: Callable[[str, str, Any, str, int], dict[str, Any]],
    complete_fn: Callable[[str], dict[str, Any]],
    max_turns: int = 12,
    phase: str = 'subagent',
    runtime_instruction: str = '',
) -> StepExecResult:
    """Shared isolated SubAgent worker loop used identically by LazyMind, Ablations, B2, B3, and B4."""
    step = wf.steps[step_id]
    sandbox.current_step_context = step_id
    step_fault = None
    for idx, rule in enumerate(sandbox._fault_rules):
        if rule.get('step_id') == step_id and not rule.get('tool_name'):
            key = f'{idx}:{step_id}'
            seen = sandbox._fault_counts.get(key, 0) + 1
            sandbox._fault_counts[key] = seen
            if seen == int(rule.get('trigger_on_call', 1)):
                step_fault = str(rule.get('error', f'Injected step fault at {step_id}'))
            break
    if step_fault:
        return StepExecResult(succeeded=False, error=step_fault, injected_fault=True, turns_used=0)

    from .sandbox import decode_inline_text_file

    def _fmt_input_val(val: Any, max_len: int = 3500) -> Any:
        if isinstance(val, str):
            return val[:max_len] + ('...[truncated]' if len(val) > max_len else '')
        if isinstance(val, list):
            return [_fmt_input_val(x, max_len=1200) for x in val[:6]]
        if isinstance(val, dict) and ('content_base64' in val or '__file_base64' in val):
            out_d = {kk: vv for kk, vv in val.items() if kk not in ('content_base64', '__file_base64')}
            decoded = decode_inline_text_file(val)
            if decoded is not None:
                out_d['text'] = decoded[:max_len] + ('...[truncated]' if len(decoded) > max_len else '')
            return out_d
        return val

    # Compactly format bound inputs (preserving recovery_* inputs and latest updated values!)
    inputs_summary: dict[str, Any] = {k: _fmt_input_val(v, max_len=3500) for k, v in inputs.items()}

    system_prompt = (
        f'You are an isolated SubAgent executing ONLY step `{step_id}` of workflow `{wf.workflow_id}`.\nYou have'
        ' NO external cloud/internet/Feishu access; use ONLY the provided local sandbox tools'
        ' (`list_local_files`, `read_local_file`, `search_local_corpus`, `run_python_analysis`,'
        ' `render_visual_asset`, `write_workspace_file`, `check_compliance_rules`) plus `save_artifact` and'
        ' `finish_step`.\nCRITICAL CONTRACT & EFFICIENCY RULES:\n1. Save EVERY REQUIRED output slot with its'
        " EXACT declared `content_type` ('text', 'json', 'file', or 'image').\n2. For `file` slots, call"
        " `save_artifact(slot=..., content_type='file', filename=..., value=...)` DIRECTLY — do NOT first"
        ' duplicate the same text via `write_workspace_file`.\n3. For `image` slots, ALWAYS call'
        ' `render_visual_asset(filename=..., title=...)` first, then `save_artifact(slot=...,'
        " content_type='image', filename=..., seq=...)`.\n4. For `list` slots, call `save_artifact` with"
        ' sequential `seq=1, 2, ...` for each item.\n5. Keep every saved artifact CONCISE and DENSE (typically'
        ' 120-350 words per document/outline/slide; <=120 words per JSON/note). Preserve EVERY exact number,'
        ' clause ID, citation key, and required heading with zero filler prose so tool JSON never truncates.\n6.'
        ' Special built-in schemas:\n   - In `ppt-workflow/collect_materials`: `material_clarification` MUST be'
        ' JSON `{"questions": [], "checked_fields": [...]}`.\n   - In `paper-writing`: `<step_id>_receipt`'
        ' MUST be JSON `{"ok": true, "step": "<step_id>", "verified": true}`.\n7. Ground EVERY number,'
        ' clause ID, citation key, and fact in the bound inputs or local workspace files; NEVER retain'
        ' obsolete/superseded numbers.\n8. EFFICIENCY & ANTI-TRUNCATION: Batch 2-3 concise artifacts (<=250 words'
        ' each) in parallel tool calls per turn to minimize round trips; only save long (>450 word) full'
        ' manuscripts alone in one turn. For `chapter_contents` lists, write 3-5 focused chapters covering all'
        ' required headings/IDs and batch 2-3 chapter saves per turn. Skip unnecessary `check_compliance_rules`'
        ' calls.\n9. When all required artifacts are saved, call `finish_step(summary=...)` immediately.\n\n'
        + wf.render_step_brief(step_id)
    )

    user_msg_parts = [
        f'Original user request:\n{user_request}',
        f'Current step objective:\n{objective or step.label}',
    ]
    if runtime_instruction:
        user_msg_parts.append(f'Runtime instruction / revision feedback:\n{runtime_instruction}')
    user_msg_parts.append(
        'Bound upstream / recovery inputs:\n' + json.dumps(inputs_summary, ensure_ascii=False, indent=2)[:10000]
    )
    user_msg_parts.append(
        'Available workspace files:\n' + json.dumps(sandbox.list_local_files()['files'], ensure_ascii=False)
    )

    messages: list[dict[str, Any]] = [
        {'role': 'system', 'content': system_prompt},
        {'role': 'user', 'content': '\n\n'.join(user_msg_parts)},
    ]
    tools = sandbox.tool_schemas() + SUBAGENT_TOOLS_EXTRA
    saved_slots: list[str] = []

    for turn in range(1, max_turns + 1):
        resp = llm.chat(role='subagent', messages=messages, tools=tools, phase=f'{phase}:{step_id}')
        messages.append(resp.to_assistant_message())

        if not resp.tool_calls:
            # Prompt once to explicitly save & finish
            messages.append(
                {
                    'role': 'user',
                    'content': (
                        f'You did not call any tool. Save all required outputs for `{step_id}` '
                        f'({step.required_output_slots}) via `save_artifact` and call `finish_step`.'
                    ),
                }
            )
            continue

        for tc in resp.tool_calls:
            name = tc.name
            args = tc.arguments if isinstance(tc.arguments, dict) else {}
            if '_raw' in args:
                messages.append(
                    {
                        'role': 'tool',
                        'tool_call_id': tc.id,
                        'content': json.dumps(
                            {
                                'ok': False,
                                'error': (
                                    f'Tool call `{name}` arguments JSON was truncated due to length. Save ONLY ONE'
                                    ' concise artifact per turn (<=350 words, dense with all exact metrics/IDs).'
                                ),
                            }
                        ),
                    }
                )
                continue
            if name == 'save_artifact':
                slot = str(args.get('slot') or '').strip()
                ct = str(args.get('content_type') or 'text').strip()
                val = args.get('value')
                fname = str(args.get('filename') or '').strip()
                seq = int(args.get('seq') or 1)
                tool_res = save_fn(slot, ct, val, fname, seq)
                if tool_res.get('ok'):
                    saved_slots.append(slot)
                messages.append(
                    {
                        'role': 'tool',
                        'tool_call_id': tc.id,
                        'content': json.dumps(tool_res, ensure_ascii=False, default=str)[:4000],
                    }
                )
            elif name == 'finish_step':
                summary = str(args.get('summary') or 'Completed step.')
                comp_res = complete_fn(summary)
                if comp_res.get('ok'):
                    return StepExecResult(
                        succeeded=True,
                        summary=summary,
                        saved_slots=saved_slots,
                        turns_used=turn,
                    )
                # Completion rejected (e.g. missing required output or schema error) — feed back to SubAgent to repair!
                messages.append(
                    {
                        'role': 'tool',
                        'tool_call_id': tc.id,
                        'content': json.dumps(comp_res, ensure_ascii=False, default=str)[:4000],
                    }
                )
            else:
                tool_res = sandbox.execute_tool(name, args, step_id=step_id)
                if tool_res.get('injected_fault'):
                    return StepExecResult(
                        succeeded=False,
                        error=str(tool_res.get('error') or 'Injected transient worker tool failure'),
                        saved_slots=saved_slots,
                        injected_fault=True,
                        turns_used=turn,
                    )
                messages.append(
                    {
                        'role': 'tool',
                        'tool_call_id': tc.id,
                        'content': json.dumps(tool_res, ensure_ascii=False, default=str)[:6000],
                    }
                )

    return StepExecResult(
        succeeded=False,
        error=f'SubAgent exhausted max_turns={max_turns} on step `{step_id}` without completing.',
        saved_slots=saved_slots,
        turns_used=max_turns,
    )


def run_driver_evaluation(
    *,
    llm: LLMClient,
    wf: WorkflowSpec,
    step_id: str,
    objective: str,
    step_summary: str,
    produced_artifacts: dict[str, Any],
    user_context: str,
    phase: str = 'driver',
) -> DriverVerdict:
    """Shared DriverAgent / Critic stage quality evaluator (exact LazyMind DriverAgent semantics)."""
    step = wf.steps[step_id]
    from .sandbox import decode_inline_text_file

    compact_arts: dict[str, Any] = {}
    saved_inventory: dict[str, str] = {}
    for k, v in produced_artifacts.items():
        if isinstance(v, list):
            saved_inventory[k] = f'list(len={len(v)})'
            previews = []
            for x in v[:4]:
                dec = decode_inline_text_file(x)
                if dec is not None:
                    previews.append(
                        {
                            'name': x.get('name') or x.get('filename'),
                            'text': dec[:300] + ('...' if len(dec) > 300 else ''),
                        }
                    )
                elif isinstance(x, str) and len(x) > 300:
                    previews.append(x[:300] + '...')
                elif isinstance(x, dict) and ('content_base64' in x or '__file_base64' in x):
                    previews.append(
                        {kk: vv for kk, vv in x.items() if kk not in ('content_base64', '__file_base64')}
                    )
                else:
                    previews.append(x)
            compact_arts[k] = previews
        elif isinstance(v, str):
            saved_inventory[k] = f'str(len={len(v)})'
            compact_arts[k] = v[:1800] + ('...[truncated]' if len(v) > 1800 else '')
        elif isinstance(v, dict) and ('content_base64' in v or '__file_base64' in v):
            dec = decode_inline_text_file(v)
            if dec is not None:
                saved_inventory[k] = f"file({v.get('name') or v.get('filename')}, len={len(dec)})"
                compact_arts[k] = {
                    'name': v.get('name') or v.get('filename'),
                    'text': dec[:1800] + ('...[truncated]' if len(dec) > 1800 else ''),
                }
            else:
                saved_inventory[k] = f"binary_file({v.get('name') or v.get('filename')}, size={v.get('size')})"
                compact_arts[k] = {kk: vv for kk, vv in v.items() if kk not in ('content_base64', '__file_base64')}
        else:
            saved_inventory[k] = type(v).__name__
            compact_arts[k] = v

    sys_prompt = (
        "You are LazyMind's DriverAgent evaluating one completed workflow step against its acceptance criteria"
        ' and latest user requirements.\nRespond strictly with ONE JSON object (no markdown'
        ' fences):\n{"acceptable": true|false, "action": "proceed"|"retry"|"rewind", "target_step": "<optional'
        ' step_id if rewind>", "feedback": "<1-2 concise sentences>"}\nRules:\n- Check `Saved slot inventory`'
        ' first: a slot listed there IS persisted even if its preview is truncated for prompt brevity.\n- Mark'
        " acceptable=true and action='proceed' if all required facts/clauses/updates for this step are satisfied"
        " and no obsolete/contradictory numbers remain.\n- Mark acceptable=false and action='retry' if this step"
        ' missed a required detail or kept stale values that can be fixed by re-running this step.\n- Mark'
        " acceptable=false and action='rewind' with target_step if an upstream artifact is stale or invalid.\n"
    )
    if wf.driver_md:
        sys_prompt += '\nWorkflow driver guidance:\n' + wf.driver_md[:1200]

    user_prompt = (
        f'Workflow: {wf.workflow_id} | Completed Step: `{step_id}` ({step.label})\nAcceptance criteria:'
        f" {step.acceptance_criteria or 'Satisfy step objective and required outputs.'}\nLatest user requirements"
        f' / directives:\n{user_context[:2500]}\nStep objective: {objective}\nStep summary: {step_summary}\nSaved'
        f' slot inventory (ALL persisted slots): {json.dumps(saved_inventory, ensure_ascii=False)}\nProduced'
        ' output previews (truncated for prompt'
        f' budget):\n{json.dumps(compact_arts, ensure_ascii=False, indent=2)[:8000]}'
    )

    resp = llm.chat(
        role='driver',
        messages=[{'role': 'system', 'content': sys_prompt}, {'role': 'user', 'content': user_prompt}],
        phase=f'{phase}:{step_id}',
    )
    txt = (resp.content or '').strip()
    m = re.search(r'\{.*\}', txt, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            return DriverVerdict(
                acceptable=bool(obj.get('acceptable', True)),
                action=str(obj.get('action') or ('proceed' if obj.get('acceptable', True) else 'retry')),
                target_step=str(obj.get('target_step') or ''),
                feedback=str(obj.get('feedback') or 'Acceptable.'),
            )
        except Exception:
            pass
    print(f'  [DRIVER_PARSE_WARN] step={step_id} raw={txt[:140]!r}', flush=True)
    acceptable = 'unacceptable' not in txt.lower() and 'retry' not in txt.lower()
    return DriverVerdict(
        acceptable=acceptable,
        action='proceed' if acceptable else 'retry',
        feedback=txt[:300] or 'Acceptable.',
    )
