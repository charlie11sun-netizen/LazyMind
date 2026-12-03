"""Configuration shared by the LazyMind benchmark tools."""

import os
from dataclasses import dataclass, field
from pathlib import Path

SUITE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SUITE_ROOT.parents[1]
EVALCORE_BIN = SUITE_ROOT / 'evalcore' / ('evalcore.exe' if os.name == 'nt' else 'evalcore')
RUNS_DIR = SUITE_ROOT / 'runs'


@dataclass(frozen=True)
class EvalConfig:
    model: str
    api_key: str = field(repr=False)
    base_url: str | None = field(repr=False)
    seed: int = 42
    temperature: float | None = None
    max_tokens: int = 8192
    token_limit_field: str = 'max_completion_tokens'
    timeout_s: float = 180.0
    max_run_wall_s: float = 3600.0
    max_chat_turns: int = 40
    max_subagent_turns: int = 16
