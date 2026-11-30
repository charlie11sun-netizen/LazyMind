"""Deterministic Document Quality & Cross-Artifact Consistency Scorer (DQS, 0-100)
plus Deliverable Extraction for offline LLM-as-a-Judge & human evaluation.

Zero LLM calls, zero judge bias, identical across all 7 systems.
"""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Any

from .sandbox import decode_inline_text_file, is_valid_png_bytes
from .tasks import RealTaskSpec


_PLACEHOLDER_PATTERNS = [
    re.compile(r'\bTODO\b'),
    re.compile(r'\bTBD\b'),
    re.compile(r'\[TBD[:\]]', re.IGNORECASE),
    re.compile(r'\bFIXME\b'),
    re.compile(r'lorem ipsum', re.IGNORECASE),
    re.compile(r'<\s*insert\b[^>]*>', re.IGNORECASE),
    re.compile(r'\[\s*placeholder\s*\]', re.IGNORECASE),
]


def _extract_item_deliverable(val: Any) -> Any:
    """Convert raw artifact payload into readable text/JSON or compact PNG metadata (never raw binary blobs)."""
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        raw_b64 = ''
        if s.startswith('data:image/png;base64,'):
            raw_b64 = s.split(',', 1)[1]
        elif len(s) > 200 and s.startswith('iVBORw0KGgo'):
            raw_b64 = s
        if raw_b64:
            try:
                raw = base64.b64decode(raw_b64)
            except Exception:
                raw = b''
            if is_valid_png_bytes(raw):
                return {
                    'type': 'image_png',
                    'bytes': len(raw),
                    'valid_png': True,
                    'sha256': hashlib.sha256(raw).hexdigest()[:16],
                }
        return val
    if isinstance(val, (int, float, bool)):
        return val
    if isinstance(val, bytes):
        return {
            'type': 'binary',
            'bytes': len(val),
            'valid_png': is_valid_png_bytes(val),
            'sha256': hashlib.sha256(val).hexdigest()[:16],
        }
    if isinstance(val, list):
        return [_extract_item_deliverable(x) for x in val]
    if isinstance(val, dict):
        # Check PNG inline payload
        b64 = val.get('content_base64') or val.get('__file_base64')
        fname = str(val.get('filename') or val.get('name') or '')
        if isinstance(b64, str):
            try:
                raw = base64.b64decode(b64)
            except Exception:
                raw = b''
            if is_valid_png_bytes(raw) or fname.lower().endswith('.png'):
                return {
                    'type': 'image_png',
                    'filename': fname or 'image.png',
                    'bytes': len(raw),
                    'valid_png': is_valid_png_bytes(raw),
                    'sha256': hashlib.sha256(raw).hexdigest()[:16],
                }
            decoded = decode_inline_text_file(val)
            if decoded is not None:
                return {'filename': fname, 'text': decoded}
        out: dict[str, Any] = {}
        for k, v in val.items():
            if k in ('content_base64', '__file_base64'):
                continue
            out[k] = _extract_item_deliverable(v)
        return out
    return str(val)


def extract_deliverables_bundle(
    *,
    final_artifacts: dict[str, Any],
    workspace_extra_texts: dict[str, str],
    task: RealTaskSpec,
    system_id: str,
    model: str,
    seed: int,
) -> dict[str, Any]:
    """Build a self-contained, human/judge-readable JSON deliverable bundle (no raw base64 PNG bloat)."""
    sc = task.scoring
    extracted: dict[str, Any] = {}
    for k in sorted(final_artifacts.keys()):
        extracted[k] = _extract_item_deliverable(final_artifacts[k])
    primary_slots = list(sc.content_check_slots) if sc.content_check_slots else list(sc.final_required_slots)
    return {
        'task_id': task.task_id,
        'workflow_id': task.workflow_id,
        'title': task.title,
        'system_id': system_id,
        'model': model,
        'seed': seed,
        'user_request': task.user_request,
        'perturbations': [
            {
                'perturbation_id': p.perturbation_id,
                'kind': p.kind,
                'trigger_after_step': p.trigger_after_step,
                'user_message': p.user_message,
            }
            for p in task.perturbations
        ],
        'required_final_slots': list(sc.final_required_slots),
        'primary_deliverable_slots': primary_slots,
        'artifacts': extracted,
        'workspace_extra_texts': {k: v for k, v in sorted((workspace_extra_texts or {}).items())},
    }


def _to_text(val: Any) -> str:
    if val is None:
        return ''
    if isinstance(val, str):
        return val
    if isinstance(val, (int, float, bool)):
        return str(val)
    if isinstance(val, list):
        return '\n'.join(_to_text(x) for x in val)
    if isinstance(val, dict):
        if val.get('type') == 'image_png':
            return ''
        if 'text' in val and isinstance(val['text'], str):
            return val['text']
        decoded = decode_inline_text_file(val)
        if decoded:
            return decoded
        return '\n'.join(
            _to_text(v) for k, v in val.items() if k not in ('content_base64', '__file_base64', 'sha256')
        )
    return str(val)


def _effective_word_units(text: str) -> int:
    """Count English words + CJK characters as comparable length units."""
    cjk = len(re.findall(r'[\u4e00-\u9fff]', text))
    latin = len(re.findall(r'[A-Za-z0-9][A-Za-z0-9._/%-]*', text))
    return cjk + latin


def _extract_headings(text: str) -> list[str]:
    hs = re.findall(r'(?m)^\s{0,3}#{1,4}\s+(.+?)\s*$', text)
    if not hs:
        hs = re.findall(r'<h[1-3][^>]*>(.*?)</h[1-3]>', text, flags=re.IGNORECASE | re.DOTALL)
    return [re.sub(r'<[^>]+>', '', h).strip() for h in hs if h.strip()]


def _extract_anchor_terms(text: str) -> set[str]:
    """Extract distinctive technical identifiers, numbers+units, citation keys, and clause IDs."""
    anchors: set[str] = set()
    # Numbers with units / percentages / decimals / versions
    for m in re.findall(
        r'(?:\$\d+(?:\.\d+)?(?:/\w+)?|\b\d+(?:,\d{3})*(?:\.\d+)?\s*(?:%|ms|min|s|qps|req/s|tps|gb|mb)\b)',
        text,
        flags=re.IGNORECASE,
    ):
        anchors.add(re.sub(r'\s+', '', m.lower()).replace(',', ''))
    # Clause IDs / citations / standards
    for m in re.findall(
        r'(?:\[[A-Za-z]+\d{4}\]|\b(?:D-\d{3}|PERF-\d{3}|FUNC-\d{3}|SEC-\d{3}|ISO-\d+|TLS\s*1\.\d|'
        r'AES-\d+-GCM|SM4|DICOM|mTLS|Raft)\b)',
        text,
        flags=re.IGNORECASE,
    ):
        anchors.add(re.sub(r'\s+', '', m.lower()))
    return anchors


def _token_keywords(s: str) -> set[str]:
    words = re.findall(r'[A-Za-z]{3,}|[\u4e00-\u9fff]{2,}', s.lower())
    stop = {'the', 'and', 'for', 'with', 'from', 'that', 'this', 'into', 'using', 'slide', 'section', 'chapter'}
    return {w for w in words if w not in stop}


def compute_dqs(
    *,
    final_artifacts: dict[str, Any],
    workspace_extra_texts: dict[str, str],
    task: RealTaskSpec,
    content_coverage: float,
    stale_hits: list[str],
    missing_slots: list[str],
    list_shortfalls: dict[str, Any],
    png_shortfalls: dict[str, Any],
) -> dict[str, Any]:
    """Compute deterministic Document Quality Score (0-100) across 5 orthogonal 20-point dimensions."""
    sc = task.scoring
    primary_slots = list(sc.content_check_slots) if sc.content_check_slots else list(sc.final_required_slots)

    primary_texts: list[str] = []
    for sid in primary_slots:
        if sid in final_artifacts:
            t = _to_text(final_artifacts[sid])
            if t.strip():
                primary_texts.append(t)
    if not primary_texts and workspace_extra_texts:
        primary_texts = [v for v in workspace_extra_texts.values() if v.strip()]
    primary_doc = '\n\n'.join(primary_texts)
    word_units = _effective_word_units(primary_doc)

    # ------------------------------------------------------------------
    # 1. COMPLETENESS (0-20): Required slots, list cardinalities, valid PNGs
    # ------------------------------------------------------------------
    total_checks = max(1, len(sc.final_required_slots) + len(sc.min_list_items) + len(sc.require_valid_png_slots))
    failed_checks = len(missing_slots) + len(list_shortfalls) + len(png_shortfalls)
    completeness = 20.0 * max(0.0, (total_checks - failed_checks) / total_checks)

    # ------------------------------------------------------------------
    # 2. FACTUAL FIDELITY & CLEANLINESS (0-20): Required post-update facts - stale - placeholders
    # ------------------------------------------------------------------
    placeholder_hits = sum(len(pat.findall(primary_doc)) for pat in _PLACEHOLDER_PATTERNS)
    fidelity = 20.0 * float(content_coverage)
    fidelity -= 10.0 * len(stale_hits)
    fidelity -= 4.0 * min(3, placeholder_hits)
    fidelity = max(0.0, min(20.0, fidelity))

    # ------------------------------------------------------------------
    # 3. STRUCTURAL RIGOR (0-20): Workflow-specific format, headings, tables, depth
    # ------------------------------------------------------------------
    wf_id = task.workflow_id
    struct_score = 0.0
    if primary_doc.strip():
        if wf_id == 'ppt-workflow':
            html_items = final_artifacts.get('preview_html')
            html_list = html_items if isinstance(html_items, list) else ([html_items] if html_items else [])
            html_texts = [_to_text(x) for x in html_list]
            valid_html_n = sum(
                1 for h in html_texts if re.search(r'<(html|section|div|article|h1|h2|h3)\b', h, re.I)
            )
            non_dup_n = len({re.sub(r'\s+', ' ', h.strip())[:160] for h in html_texts if h.strip()})
            notes_items = final_artifacts.get('preview_notes')
            notes_list = notes_items if isinstance(notes_items, list) else ([notes_items] if notes_items else [])
            notes_ok_n = sum(1 for n in notes_list if _effective_word_units(_to_text(n)) >= 15)
            # 4 sub-components x 5 pts
            struct_score += 5.0 * min(1.0, valid_html_n / 4.0)
            struct_score += 5.0 * min(1.0, non_dup_n / 4.0)
            struct_score += 5.0 * (
                min(1.0, notes_ok_n / 4.0)
                if 'preview_notes' in sc.final_required_slots
                else (1.0 if notes_ok_n >= 2 or len(html_texts) >= 4 else 0.5)
            )
            struct_score += 5.0 * min(1.0, word_units / 350.0)

        elif wf_id == 'writer-workflow':
            headings = _extract_headings(primary_doc)
            is_compact = task.task_id in {'W2', 'W4'}
            target_h = 2 if task.task_id == 'W2' else (3 if task.task_id == 'W4' else 4)
            target_w = 180 if task.task_id == 'W2' else (160 if task.task_id == 'W4' else 450)
            has_lists_or_tbl = bool(re.search(r'(?m)^\s*([-*+]|\d+\.|\|)\s+', primary_doc))
            paras = [
                p
                for p in re.split(r'\n\s*\n', primary_doc.strip())
                if len(p.strip()) >= (25 if task.task_id == 'W4' else 40)
            ]
            struct_score += 6.0 * min(1.0, len(headings) / target_h)
            struct_score += 7.0 * min(1.0, word_units / target_w)
            struct_score += 4.0 * min(1.0, len(paras) / (3.0 if is_compact else 6.0))
            struct_score += 3.0 if has_lists_or_tbl else 0.0
        elif wf_id == 'paper-writing':
            headings = _extract_headings(primary_doc)
            has_table_or_stats = bool(
                re.search(r'(\|.+\||\bp\s*[<=]\s*0\.\d+|CI|mean|std|\[\w+\d{4}\])', primary_doc, re.I)
            )
            paras = [p for p in re.split(r'\n\s*\n', primary_doc.strip()) if len(p.strip()) >= 50]
            struct_score += 6.0 * min(1.0, len(headings) / 4.0)
            struct_score += 7.0 * min(1.0, word_units / 500.0)
            struct_score += 4.0 * min(1.0, len(paras) / 6.0)
            struct_score += 3.0 if has_table_or_stats else 0.0

        elif wf_id == 'bid_tech_proposal_writer':
            headings = _extract_headings(primary_doc)
            has_table = bool(re.search(r'(?m)^\|.+\|\s*$\n^\|[-:\s|]+\|\s*$', primary_doc))
            has_img_ref = bool(re.search(r'(!\[|\.png|架构图|效果图|architecture|diagram)', primary_doc, re.I))
            # word_target is 1500
            struct_score += 5.0 * min(1.0, len(headings) / 5.0)
            struct_score += 8.0 * min(1.0, word_units / 1200.0)
            struct_score += 4.0 if has_table else 0.0
            struct_score += 3.0 if has_img_ref else 0.0

    # ------------------------------------------------------------------
    # 4. CROSS-ARTIFACT COHERENCE (0-20): Upstream plans/analysis agree with final deliverable
    # ------------------------------------------------------------------
    coherence = 0.0
    if primary_doc.strip():
        if wf_id == 'ppt-workflow':
            outline_txt = (
                _to_text(final_artifacts.get('deck_outline'))
                + '\n'
                + _to_text(final_artifacts.get('slide_outline'))
            )
            html_txt = _to_text(final_artifacts.get('preview_html'))
            notes_txt = _to_text(final_artifacts.get('preview_notes'))
            o_kw = _token_keywords(outline_txt)
            h_kw = _token_keywords(html_txt)
            overlap_oh = (len(o_kw & h_kw) / max(1, min(len(o_kw), 25))) if o_kw else 0.0
            n_kw = _token_keywords(notes_txt)
            overlap_hn = (
                (len(h_kw & n_kw) / max(1, min(len(n_kw), 20)))
                if n_kw
                else (0.8 if 'preview_notes' not in sc.final_required_slots else 0.0)
            )
            # Check slide counts match between slide_outline and preview_html
            so_n = (
                len(final_artifacts.get('slide_outline') or [])
                if isinstance(final_artifacts.get('slide_outline'), list)
                else 0
            )
            ph_n = (
                len(final_artifacts.get('preview_html') or [])
                if isinstance(final_artifacts.get('preview_html'), list)
                else 0
            )
            count_match = 1.0 if (so_n >= 4 and so_n == ph_n) else 0.0
            coherence = 8.0 * min(1.0, overlap_oh) + 6.0 * min(1.0, overlap_hn) + 6.0 * count_match

        elif wf_id == 'writer-workflow':
            if 'outline_document' in final_artifacts and 'draft_document' in final_artifacts:
                out_h = _extract_headings(_to_text(final_artifacts.get('outline_document')))
                draft_txt = _to_text(final_artifacts.get('draft_document')).lower()
                if out_h:
                    matched_h = 0
                    for h in out_h:
                        kws = _token_keywords(h)
                        if kws and sum(1 for k in kws if k in draft_txt) >= max(1, len(kws) // 2):
                            matched_h += 1
                    coherence = 20.0 * (matched_h / len(out_h))
                else:
                    coherence = 10.0
            else:
                # Direct rewrite (W1) or flat article (W2): compare against fixture anchors
                src_anchors = _extract_anchor_terms('\n'.join(task.fixture_files.values()))
                # Exclude deliberately superseded stale tokens
                stale_set = {re.sub(r'\s+', '', s.lower()).replace(',', '') for s in sc.forbidden_stale_tokens}
                valid_anchors = {
                    a for a in src_anchors if a not in stale_set and not any(st in a for st in stale_set if st)
                }
                doc_anchors = _extract_anchor_terms(primary_doc)
                if valid_anchors:
                    coherence = 20.0 * min(
                        1.0, len(valid_anchors & doc_anchors) / max(1, min(len(valid_anchors), 6))
                    )
                else:
                    coherence = 16.0 if word_units >= 150 else 8.0

        elif wf_id == 'paper-writing':
            upstream_key = 'data_analysis_document'
            for cand in (
                'data_analysis_document',
                'refine_topic_document',
                'literature_review_document',
                'research_topic_document',
            ):
                if final_artifacts.get(cand):
                    upstream_key = cand
                    break
            manuscript_key = 'write_document_document'
            for cand in ('revise_document_document', 'reading_reflection_document', 'write_document_document'):
                if final_artifacts.get(cand):
                    manuscript_key = cand
                    break
            up_txt = _to_text(final_artifacts.get(upstream_key))
            ms_txt = _to_text(final_artifacts.get(manuscript_key))
            fin_txt = _to_text(final_artifacts.get('finish_document'))
            up_a = _extract_anchor_terms(up_txt)
            ms_a = _extract_anchor_terms(ms_txt)
            fin_a = _extract_anchor_terms(fin_txt)
            overlap_um = (len(up_a & ms_a) / max(1, min(len(up_a), 6))) if up_a else (0.5 if ms_txt else 0.0)
            overlap_mf = (
                (len(ms_a & fin_a) / max(1, min(len(ms_a), 5))) if (ms_a and fin_a) else (0.5 if fin_txt else 0.0)
            )
            coherence = 12.0 * min(1.0, overlap_um) + 8.0 * min(1.0, overlap_mf)

        elif wf_id == 'bid_tech_proposal_writer':
            prop_txt = _to_text(final_artifacts.get('final_proposal_markdown'))
            out_txt = _to_text(final_artifacts.get('chapter_outline'))
            disq_txt = _to_text(final_artifacts.get('disqualification_items'))
            val_txt = (
                _to_text(final_artifacts.get('validation_summary'))
                + '\n'
                + _to_text(final_artifacts.get('validation_report'))
            )
            # Clause IDs in disqualification / bid doc / required post-update tokens covered in final proposal
            clauses = set(
                re.findall(
                    r'\bD-\d{3}\b',
                    disq_txt
                    + '\n'
                    + '\n'.join(task.fixture_files.values())
                    + '\n'
                    + ' '.join(sc.required_tokens_after_update),
                )
            )
            prop_clauses = set(re.findall(r'\bD-\d{3}\b', prop_txt))
            clause_rec = (len(clauses & prop_clauses) / len(clauses)) if clauses else 1.0
            # Outline heading coverage in final proposal
            out_h = _extract_headings(out_txt)
            if out_h:
                h_hits = sum(
                    1
                    for h in out_h
                    if (kws := _token_keywords(h))
                    and sum(1 for k in kws if k in prop_txt.lower()) >= max(1, len(kws) // 2)
                )
                h_rec = h_hits / len(out_h)
            else:
                h_rec = 0.7 if len(_extract_headings(prop_txt)) >= 4 else 0.3
            val_ok = 1.0 if re.search(r'(pass|通过|合规|valid|100%)', val_txt, re.I) else 0.0
            coherence = 8.0 * clause_rec + 8.0 * min(1.0, h_rec) + 4.0 * val_ok

    # ------------------------------------------------------------------
    # 5. SPECIFICITY & NON-REPETITION (0-20): Grounded evidence density + line uniqueness
    # ------------------------------------------------------------------
    specificity = 0.0
    if primary_doc.strip():
        lines = [ln.strip() for ln in primary_doc.splitlines() if len(ln.strip()) >= 12]
        uniq_ratio = (len(set(lines)) / len(lines)) if lines else 0.0
        doc_anchors = _extract_anchor_terms(primary_doc)
        # Expected anchor richness: at least 6 distinct metrics/IDs/standards in substantive deliverable
        anchor_richness = min(1.0, len(doc_anchors) / 6.0)
        # Penalize excessively terse deliverables (<120 units)
        depth_factor = min(1.0, word_units / 250.0)
        specificity = 8.0 * anchor_richness + 6.0 * uniq_ratio + 6.0 * depth_factor

    total_dqs = round(completeness + fidelity + struct_score + coherence + specificity, 2)
    return {
        'dqs_total': total_dqs,
        'dqs_completeness': round(completeness, 2),
        'dqs_factual_fidelity': round(fidelity, 2),
        'dqs_structural_rigor': round(struct_score, 2),
        'dqs_coherence': round(coherence, 2),
        'dqs_specificity': round(specificity, 2),
        'deliverable_word_units': int(word_units),
        'placeholder_hits': int(placeholder_hits),
    }
