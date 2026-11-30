"""Shared deterministic offline tool sandbox identical across all 7 evaluated systems."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import re
import statistics
import struct
import zlib
from pathlib import Path
from typing import Any


def make_deterministic_png(
    title: str = 'visual',
    width: int = 1920,
    height: int = 1080,
) -> bytes:
    """Create a valid, deterministic RGB PNG image (default 1920x1080) seeded by title hash (zero external APIs)."""
    digest = hashlib.sha256(title.encode('utf-8')).digest()
    r0, g0, b0 = 24 + (digest[0] % 120), 40 + (digest[1] % 140), 70 + (digest[2] % 150)
    r1, g1, b1 = 180 + (digest[3] % 60), 190 + (digest[4] % 55), 200 + (digest[5] % 50)
    c0, c1 = bytes((r0, g0, b0)), bytes((r1, g1, b1))
    margin = min(40, width // 8, height // 8)
    tile = max(8, min(80, width // 16))
    inner = max(0, width - 2 * margin)
    pairs = inner // (2 * tile)
    rem = max(0, width - margin - pairs * 2 * tile)
    border = b'\x00' + c0 * width
    band_a = b'\x00' + c0 * margin + (c1 * tile + c0 * tile) * pairs + c0 * rem
    band_b = b'\x00' + c0 * margin + (c0 * tile + c1 * tile) * pairs + c0 * rem
    rows: list[bytes] = [border] * margin
    for y in range(margin, max(margin, height - margin)):
        rows.append(band_a if ((y // tile) % 2 == 0) else band_b)
    rows.extend([border] * max(0, height - len(rows)))
    raw = b''.join(rows[:height])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return (
        b'\x89PNG\r\n\x1a\n'
        + chunk(b'IHDR', ihdr)
        + chunk(b'IDAT', zlib.compress(raw, level=6))
        + chunk(b'IEND', b'')
    )


def encode_inline_file(filename: str, data: bytes | str | dict[str, Any] | list[Any]) -> dict[str, Any]:
    """Build Go Core's `inline_base64` payload for `file` or `image` slots."""
    if isinstance(data, (dict, list)):
        raw = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    elif isinstance(data, str):
        raw = data.encode('utf-8')
    else:
        raw = bytes(data)
    return {
        'storage': 'inline_base64',
        'name': filename,
        'filename': filename,
        'size': len(raw),
        'sha256': 'sha256:' + hashlib.sha256(raw).hexdigest(),
        'content_base64': base64.b64encode(raw).decode('ascii'),
    }


def is_valid_png_bytes(data: bytes) -> bool:
    return len(data) >= 32 and data[:8] == b'\x89PNG\r\n\x1a\n'


_BINARY_EXTS = (
    '.png',
    '.jpg',
    '.jpeg',
    '.gif',
    '.webp',
    '.bmp',
    '.ico',
    '.pdf',
    '.docx',
    '.pptx',
    '.xlsx',
    '.zip',
    '.gz',
    '.bin',
)


def decode_inline_text_file(val: Any) -> str | None:
    """Decode an inline_base64 / __file_base64 text file dict to UTF-8 text (returns None for images/binaries)."""
    if not isinstance(val, dict):
        return None
    if val.get('valid_png') is True:
        return None
    b64 = val.get('content_base64') or val.get('__file_base64')
    if not isinstance(b64, str) or not b64:
        return None
    fname = str(val.get('name') or val.get('filename') or '').lower()
    if fname.endswith(_BINARY_EXTS):
        return None
    try:
        raw = base64.b64decode(b64)
        if is_valid_png_bytes(raw):
            return None
        return raw.decode('utf-8', errors='ignore')
    except Exception:
        return None


class DeterministicSandbox:
    """Isolated per-run deterministic tool sandbox shared identically by all 7 systems."""

    def __init__(
        self,
        workspace_dir: Path,
        initial_files: dict[str, str],
        fault_injections: list[dict[str, Any]] | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.tool_call_log: list[dict[str, Any]] = []
        self.generated_images: dict[str, str] = {}  # filename -> sha256
        self._fault_rules = list(fault_injections or [])
        self._fault_counts: dict[str, int] = {}
        self.current_step_context: str = ''
        for rel, content in initial_files.items():
            self.write_fixture(rel, content)

    def write_fixture(self, rel_path: str, content: str | bytes) -> Path:
        safe = self._resolve_safe(rel_path)
        safe.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            safe.write_bytes(content)
        else:
            safe.write_text(content, encoding='utf-8')
        return safe

    def _resolve_safe(self, rel_path: str) -> Path:
        cleaned = str(rel_path).strip().lstrip('/\\')
        candidate = (self.workspace_dir / cleaned).resolve()
        root = self.workspace_dir.resolve()
        if not str(candidate).startswith(str(root)):
            raise ValueError(f'Path escapes sandbox workspace: {rel_path}')
        return candidate

    def apply_corpus_updates(self, updates: dict[str, str]) -> list[str]:
        updated: list[str] = []
        for rel, content in updates.items():
            self.write_fixture(rel, content)
            updated.append(rel)
        return updated

    def check_injected_fault(self, step_id: str, tool_name: str = '') -> str | None:
        """Trigger deterministic transient fault once on configured (step_id, attempt_index)."""
        for idx, rule in enumerate(self._fault_rules):
            if rule.get('step_id') != step_id:
                continue
            target_tool = rule.get('tool_name') or ''
            if target_tool and tool_name and target_tool != tool_name:
                continue
            key = f'{idx}:{step_id}'
            seen = self._fault_counts.get(key, 0) + 1
            self._fault_counts[key] = seen
            if seen == int(rule.get('trigger_on_call', 1)):
                return str(rule.get('error', f'Injected transient failure at {step_id}'))
        return None

    # ---------- OpenAI tool schemas shared identically across systems ----------

    @staticmethod
    def tool_schemas() -> list[dict[str, Any]]:
        return [
            {
                'type': 'function',
                'function': {
                    'name': 'list_local_files',
                    'description': (
                        'List all available corpus, data, and generated files in the local task workspace.'
                    ),
                    'parameters': {'type': 'object', 'properties': {}, 'required': []},
                },
            },
            {
                'type': 'function',
                'function': {
                    'name': 'read_local_file',
                    'description': (
                        'Read the full UTF-8 text content (or image metadata) of a file in the local workspace.'
                    ),
                    'parameters': {
                        'type': 'object',
                        'properties': {
                            'filename': {'type': 'string', 'description': 'Relative file path inside workspace.'}
                        },
                        'required': ['filename'],
                    },
                },
            },
            {
                'type': 'function',
                'function': {
                    'name': 'search_local_corpus',
                    'description': (
                        'Deterministic keyword search across all text/markdown/json/csv files in the local'
                        ' workspace.'
                    ),
                    'parameters': {
                        'type': 'object',
                        'properties': {
                            'query': {'type': 'string', 'description': 'Search query keywords.'},
                            'top_k': {'type': 'integer', 'default': 5},
                        },
                        'required': ['query'],
                    },
                },
            },
            {
                'type': 'function',
                'function': {
                    'name': 'run_python_analysis',
                    'description': (
                        'Execute deterministic Python statistical/data analysis against files in workspace_dir. '
                        'Available globals: math, statistics, json, csv, re, WORKSPACE_DIR, read_text(name). '
                        'Assign final JSON-serializable summary to variable `result` or print to stdout.'
                    ),
                    'parameters': {
                        'type': 'object',
                        'properties': {'code': {'type': 'string', 'description': 'Python snippet to evaluate.'}},
                        'required': ['code'],
                    },
                },
            },
            {
                'type': 'function',
                'function': {
                    'name': 'render_visual_asset',
                    'description': (
                        'Deterministically render a valid PNG visual asset (slide background, architecture'
                        ' diagram, or effect image) in workspace.'
                    ),
                    'parameters': {
                        'type': 'object',
                        'properties': {
                            'filename': {
                                'type': 'string',
                                'description': 'Output PNG filename, e.g. bg_1.png or arch.png',
                            },
                            'title': {'type': 'string', 'description': 'Visual title / prompt summary'},
                            'style_note': {'type': 'string', 'description': 'Visual palette / layout note'},
                            'width': {
                                'type': 'integer',
                                'description': 'Optional PNG width in pixels (default 1920)',
                            },
                            'height': {
                                'type': 'integer',
                                'description': 'Optional PNG height in pixels (default 1080)',
                            },
                        },
                        'required': ['filename', 'title'],
                    },
                },
            },
            {
                'type': 'function',
                'function': {
                    'name': 'write_workspace_file',
                    'description': 'Write a UTF-8 text/markdown/json/html file into the local task workspace.',
                    'parameters': {
                        'type': 'object',
                        'properties': {
                            'filename': {'type': 'string'},
                            'content': {'type': 'string'},
                        },
                        'required': ['filename', 'content'],
                    },
                },
            },
            {
                'type': 'function',
                'function': {
                    'name': 'check_compliance_rules',
                    'description': (
                        'Deterministically check whether target text contains all required clauses/tokens and none'
                        ' of any forbidden stale tokens.'
                    ),
                    'parameters': {
                        'type': 'object',
                        'properties': {
                            'text': {'type': 'string'},
                            'required_items': {'type': 'array', 'items': {'type': 'string'}},
                            'forbidden_items': {'type': 'array', 'items': {'type': 'string'}},
                        },
                        'required': ['text', 'required_items'],
                    },
                },
            },
        ]

    # ---------- Tool implementations ----------

    def execute_tool(self, name: str, args: dict[str, Any], *, step_id: str = '') -> dict[str, Any]:
        ctx_step = step_id or self.current_step_context
        entry: dict[str, Any] = {'tool': name, 'step_id': ctx_step, 'args_keys': sorted(args.keys())}
        try:
            if name == 'list_local_files':
                res = self.list_local_files()
            elif name == 'read_local_file':
                res = self.read_local_file(str(args.get('filename') or ''))
            elif name == 'search_local_corpus':
                res = self.search_local_corpus(str(args.get('query') or ''), int(args.get('top_k') or 5))
            elif name == 'run_python_analysis':
                fault = self.check_injected_fault(ctx_step, 'run_python_analysis')
                if fault:
                    res = {'ok': False, 'error': fault, 'injected_fault': True}
                else:
                    res = self.run_python_analysis(str(args.get('code') or ''))
            elif name == 'render_visual_asset':
                fault = self.check_injected_fault(ctx_step, 'render_visual_asset')
                if fault:
                    res = {'ok': False, 'error': fault, 'injected_fault': True}
                else:
                    res = self.render_visual_asset(
                        str(args.get('filename') or 'asset.png'),
                        str(args.get('title') or 'visual'),
                        str(args.get('style_note') or ''),
                        width=int(args.get('width') or 1920),
                        height=int(args.get('height') or 1080),
                    )
            elif name == 'write_workspace_file':
                res = self.write_workspace_file(str(args.get('filename') or ''), str(args.get('content') or ''))
            elif name == 'check_compliance_rules':
                res = self.check_compliance_rules(
                    str(args.get('text') or ''),
                    list(args.get('required_items') or []),
                    list(args.get('forbidden_items') or []),
                )
            else:
                res = {'ok': False, 'error': f'Unknown sandbox tool: {name}'}
        except Exception as exc:
            res = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
        entry['ok'] = bool(res.get('ok', True))
        self.tool_call_log.append(entry)
        return res

    def list_local_files(self) -> dict[str, Any]:
        files = []
        for p in sorted(self.workspace_dir.rglob('*')):
            if p.is_file():
                rel = p.relative_to(self.workspace_dir).as_posix()
                files.append({'filename': rel, 'size': p.stat().st_size})
        return {'ok': True, 'files': files}

    def read_local_file(self, filename: str) -> dict[str, Any]:
        p = self._resolve_safe(filename)
        if not p.exists() or not p.is_file():
            return {'ok': False, 'error': f'File not found: {filename}'}
        if p.suffix.lower() == '.png':
            raw = p.read_bytes()
            w = struct.unpack('>I', raw[16:20])[0] if len(raw) >= 24 else 0
            h = struct.unpack('>I', raw[20:24])[0] if len(raw) >= 24 else 0
            return {
                'ok': True,
                'filename': filename,
                'type': 'image/png',
                'valid_png': is_valid_png_bytes(raw),
                'width': w,
                'height': h,
                'size': len(raw),
                'sha256': 'sha256:' + hashlib.sha256(raw).hexdigest(),
            }
        text = p.read_text(encoding='utf-8', errors='replace')
        return {'ok': True, 'filename': filename, 'size': len(text), 'content': text[:16000]}

    def search_local_corpus(self, query: str, top_k: int = 5) -> dict[str, Any]:
        tokens = [t.lower() for t in re.findall(r'[\w\u4e00-\u9fff.-]+', query) if len(t) >= 2]
        hits: list[tuple[int, str, str]] = []
        for p in sorted(self.workspace_dir.rglob('*')):
            if not p.is_file() or p.suffix.lower() in ('.png', '.jpg', '.jpeg', '.sqlite', '.db'):
                continue
            text = p.read_text(encoding='utf-8', errors='replace')
            low = text.lower()
            score = sum(low.count(tok) for tok in tokens) if tokens else 1
            if score > 0:
                rel = p.relative_to(self.workspace_dir).as_posix()
                hits.append((score, rel, text[:2000]))
        hits.sort(key=lambda x: (-x[0], x[1]))
        return {
            'ok': True,
            'query': query,
            'hits': [{'filename': rel, 'score': sc, 'snippet': sn} for sc, rel, sn in hits[: max(1, top_k)]],
        }

    def run_python_analysis(self, code: str) -> dict[str, Any]:
        stdout_buf = io.StringIO()

        def _safe_print(*vals: Any, **kw: Any) -> None:
            print(*vals, file=stdout_buf, **kw)

        def _read_text(name: str) -> str:
            return self._resolve_safe(name).read_text(encoding='utf-8', errors='replace')

        def _safe_open(name: str, mode: str = 'r', *a: Any, **kw: Any) -> Any:
            if any(ch in mode for ch in ('w', 'a', 'x', '+')):
                raise PermissionError(
                    'run_python_analysis open() is read-only; use write_workspace_file to write.'
                )
            p = self._resolve_safe(str(name))
            return open(p, mode, *a, **kw)

        allowed_mods = {
            'math': math,
            'statistics': statistics,
            'json': json,
            'csv': csv,
            're': re,
            'io': io,
            'collections': __import__('collections'),
            'itertools': __import__('itertools'),
            'functools': __import__('functools'),
            'decimal': __import__('decimal'),
        }

        def _safe_import(
            name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0
        ) -> Any:
            root = name.split('.')[0]
            if root in allowed_mods:
                return allowed_mods[root]
            raise ImportError(
                f"Module '{name}' is not allowed in offline sandbox (allowed: {sorted(allowed_mods)})"
            )

        safe_builtins = {
            '__import__': _safe_import,
            'open': _safe_open,
            'abs': abs,
            'all': all,
            'any': any,
            'bool': bool,
            'dict': dict,
            'enumerate': enumerate,
            'filter': filter,
            'float': float,
            'int': int,
            'isinstance': isinstance,
            'len': len,
            'list': list,
            'map': map,
            'max': max,
            'min': min,
            'pow': pow,
            'print': _safe_print,
            'range': range,
            'round': round,
            'set': set,
            'sorted': sorted,
            'str': str,
            'sum': sum,
            'tuple': tuple,
            'zip': zip,
            'Exception': Exception,
            'ValueError': ValueError,
            'KeyError': KeyError,
        }
        ns: dict[str, Any] = {
            '__builtins__': safe_builtins,
            'math': math,
            'statistics': statistics,
            'json': json,
            'csv': csv,
            're': re,
            'io': io,
            'WORKSPACE_DIR': str(self.workspace_dir),
            'read_text': _read_text,
            'result': None,
        }
        exec(compile(code, '<sandbox_analysis>', 'exec'), ns, ns)
        raw_res = ns.get('result')
        try:
            safe_res = json.loads(json.dumps(raw_res, ensure_ascii=False, default=str))
        except Exception:
            safe_res = str(raw_res)[:2000]
        return {
            'ok': True,
            'stdout': stdout_buf.getvalue()[:4000],
            'result': safe_res,
        }

    def render_visual_asset(
        self, filename: str, title: str, style_note: str = '', width: int = 1920, height: int = 1080
    ) -> dict[str, Any]:
        if not filename.lower().endswith('.png'):
            filename = filename + '.png'
        w = max(320, min(3840, int(width or 1920)))
        h = max(180, min(2160, int(height or 1080)))
        png_bytes = make_deterministic_png(f'{filename}:{title}:{style_note}', width=w, height=h)
        p = self.write_fixture(filename, png_bytes)
        digest = 'sha256:' + hashlib.sha256(png_bytes).hexdigest()
        rel = p.relative_to(self.workspace_dir).as_posix()
        self.generated_images[rel] = digest
        return {
            'ok': True,
            'filename': rel,
            'title': title,
            'width': w,
            'height': h,
            'size': len(png_bytes),
            'sha256': digest,
            'valid_png': True,
        }

    def write_workspace_file(self, filename: str, content: str) -> dict[str, Any]:
        p = self.write_fixture(filename, content)
        return {
            'ok': True,
            'filename': p.relative_to(self.workspace_dir).as_posix(),
            'size': len(content.encode('utf-8')),
        }

    def check_compliance_rules(
        self,
        text: str,
        required_items: list[str],
        forbidden_items: list[str] | None = None,
    ) -> dict[str, Any]:
        low = text.lower()
        missing = [item for item in required_items if item.lower() not in low]
        stale_found = [item for item in (forbidden_items or []) if item.lower() in low]
        return {
            'ok': True,
            'passed': len(missing) == 0 and len(stale_found) == 0,
            'missing_required': missing,
            'forbidden_found': stale_found,
        }

    def read_binary(self, filename: str) -> bytes:
        return self._resolve_safe(filename).read_bytes()
