"""Paper-writing startup questions and the brief frozen at workflow launch."""

import json
import re
from decimal import Decimal


_NEW_PAPER = re.compile(
    r'^\s*(?:请\s*)?(?:帮我|给我|我想)?\s*(?:写|撰写|起草|生成|完成)\s*[一1]\s*篇'
    r'[^，。；\n]{0,80}(?:论文|研究报告)'
    r'|^\s*(?:please\s+)?(?:write|draft)\s+(?:me\s+)?(?:a|an|the)\s+[^.!?\n]{0,80}\b(?:paper|manuscript)\b',
    re.I,
)
_SIZE = re.compile(
    r'(?:大约|约|至少|至多|不超过|不少于|about\s+|around\s+|at least\s+|at most\s+)?'
    r'\s*(\d[\d,]*(?:\.\d+)?)\s*([k千万]?)'
    r'(?:\s*[-–—~～至到]\s*(\d[\d,]*(?:\.\d+)?)\s*([k千万]?))?'
    r'\s*(?:字/词|字|词|words?|(?:Chinese\s+)?characters?)?\s*(?:左右|以上|以内)?',
    re.I,
)
_CONFIRMED = '\n\nConfirmed workflow parameters:\n'
_BRIEF_FIELDS = ('target_venue', 'research_direction', 'paper_language', 'word_target')


def startup_bindings(bindings, request, previous):
    """Use explicit structured inputs and catch obvious new-paper requests."""
    bindings = dict(bindings)
    # A venue from the routing model is a suggestion, never the card answer.
    venue = bindings.pop('target_venue', '').strip()
    if ('paper_writing_scope' not in previous and not bindings.get('paper_writing_scope')
            and not any(bindings.get(key) for key in ('manuscript_file', 'manuscript_text', 'review_request'))
            and _NEW_PAPER.search(request)):
        bindings['paper_writing_scope'] = 'new_paper'
    try:
        brief = json.loads(bindings.get('paper_input') or '{}')
    except (TypeError, ValueError):
        return bindings, venue
    if isinstance(brief, dict):
        constraints = brief.get('constraints')
        if not isinstance(constraints, dict):
            constraints = {}
        for key, value in (('research_direction', brief.get('question')),
                           ('paper_language', constraints.get('paper_language')),
                           ('word_target', constraints.get('word_target'))):
            if value and not bindings.get(key):
                bindings[key] = str(value)
    return bindings, venue


def startup_questions(missing, values, proposed_options, venue):
    """Tailor the existing card using the routing call, without another model call."""
    language = values.get('paper_language')
    unit = {'zh-CN': '字', 'en': '词'}.get(language, '字/词')
    try:
        options = json.loads(proposed_options or '[]')
    except (TypeError, ValueError):
        options = []
    directions = []
    for item in options if isinstance(options, list) else []:
        if isinstance(item, str) and 0 < len(item.strip()) <= 100 and '\n' not in item.strip():
            directions.append(item.strip())
    questions = []
    for field in missing:
        if field['id'] == 'target_venue':
            if 0 < len(venue) <= 100 and '\n' not in venue and venue not in (
                    'general', '__ask_user_other__', *field['choices']):
                field = {**field, 'choices': [venue, *field['choices']]}
        elif field['id'] == 'research_direction':
            reserved = {'suggest_topics', '__ask_user_other__', *(field.get('choices') or [])}
            choices = list(dict.fromkeys(item for item in directions if item not in reserved))[:3]
            field = {**field, 'type': 'single' if choices else 'text', 'choices': choices, 'allow_other': True}
        elif field['id'] == 'word_target':
            field = {**field, 'choices': [f'约 3000 {unit}', f'6000–8000 {unit}', f'1 万{unit}以上']}
        questions.append(field)
    return questions


def confirmed_requirements(launch_request):
    """Read the canonical brief appended by workflow preparation."""
    _, marker, payload = launch_request.rpartition(_CONFIRMED)
    if not marker:
        return {}
    try:
        values, _ = json.JSONDecoder().raw_decode(payload)
    except ValueError:
        return {}
    if not isinstance(values, dict) or values.get('paper_writing_scope') != 'new_paper':
        return {}
    return {key: values[key] for key in _BRIEF_FIELDS if key in values}


def planning_target(value):
    """Translate a total or range to the existing integer planning budget."""
    match = _SIZE.fullmatch(str(value).strip())
    if not match:
        return None
    low, low_scale, high, high_scale = match.groups()
    scales = {'': 1, 'k': 1000, '千': 1000, '万': 10000}
    lower = Decimal(low.replace(',', '')) * scales[(low_scale or high_scale or '').lower()]
    upper = Decimal(high.replace(',', '')) * scales[(high_scale or low_scale).lower()] if high else lower
    return int((lower + upper) / 2) if 1 <= lower <= upper else None
