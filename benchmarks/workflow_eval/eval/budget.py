"""Persist a run's usage and outstanding request estimates."""

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


class BudgetExceededError(RuntimeError):
    """The next estimated request would exceed the configured USD budget."""


@dataclass(frozen=True)
class TokenRates:
    input_per_million: float
    output_per_million: float

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_per_million + output_tokens * self.output_per_million) / 1_000_000


def write_json(path: Path, payload: object) -> None:
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
        newline='\n',
    )
    temporary.replace(path)


class BudgetLedger:
    def __init__(self, path: Path, limit: float, rates: TokenRates):
        self.path = path
        self.limit = limit
        self.rates = rates
        self._lock = threading.Lock()
        saved = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        self.spent_usd = saved.get('spent_usd', 0.0)
        self.reservations: dict[str, float] = saved.get('unreconciled_usd', {})

    def _write(self) -> None:
        write_json(
            self.path,
            {
                'spent_usd': self.spent_usd,
                'unreconciled_usd': self.reservations,
            },
        )

    def reserve(self, estimated_input: int, max_output: int) -> str:
        estimate = self.rates.cost(estimated_input, max_output)
        with self._lock:
            committed = self.spent_usd + sum(self.reservations.values())
            if committed > self.limit or committed + estimate > self.limit:
                raise BudgetExceededError(
                    f'${committed:.4f} spent or reserved + ${estimate:.4f} estimated '
                    f'would exceed ${self.limit:.4f}'
                )
            request_id = uuid4().hex
            self.reservations[request_id] = estimate
            self._write()
            return request_id

    def settle(self, request_id: str, input_tokens: int, output_tokens: int) -> float:
        cost = self.rates.cost(input_tokens, output_tokens)
        with self._lock:
            del self.reservations[request_id]
            self.spent_usd += cost
            self._write()
        return cost
