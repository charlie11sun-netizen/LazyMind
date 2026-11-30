from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import Any

from .config import EVALCORE_BIN


class CoreRPCError(RuntimeError):
    def __init__(self, message: str, error_code: str = '', result: Any = None):
        super().__init__(f'[{error_code}] {message}' if error_code else message)
        self.error_code = error_code
        self.result = result


class CoreClient:
    """Zero-port, ephemeral SQLite JSON-RPC client driving real LazyMind Go Core."""

    def __init__(
        self, db_path: str | Path = ':memory:', binary: Path = EVALCORE_BIN, upload_root: str | Path | None = None
    ):
        self.db_path = str(db_path)
        self.binary = Path(binary)
        self.upload_root = str(upload_root) if upload_root else ''
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0
        self._lock = threading.Lock()
        self.rpc_latencies_us: list[dict[str, Any]] = []
        self.stderr_lines: list[str] = []

    def start(self) -> 'CoreClient':
        if not self.binary.exists():
            raise FileNotFoundError(
                f'evalcore binary not found at {self.binary}. Build it with: '
                f'cd {self.binary.parent} && go build -o {self.binary.name} .'
            )
        cmd = [str(self.binary), '--db', self.db_path]
        if self.upload_root:
            cmd.extend(['--upload-root', self.upload_root])
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            bufsize=1,
        )
        t = threading.Thread(target=self._drain_stderr, daemon=True)
        t.start()
        try:
            self.call('ping', {})
        except Exception:
            self.close()
            raise
        return self

    def _drain_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for line in self._proc.stderr:
            self.stderr_lines.append(line.rstrip('\n'))

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
            self._proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self._proc.kill()
            self._proc.wait()
        finally:
            self._proc = None

    def __enter__(self) -> 'CoreClient':
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise RuntimeError('CoreClient is not started')
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            payload = {'id': req_id, 'method': method, 'params': params or {}}
            self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + '\n')
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
            if not line:
                err_tail = '\n'.join(self.stderr_lines[-20:])
                raise CoreRPCError(f'evalcore exited unexpectedly. stderr:\n{err_tail}', 'EOF')
            resp = json.loads(line)
            self.rpc_latencies_us.append({'method': method, 'latency_us': resp.get('latency_us', 0)})
            if not resp.get('ok'):
                raise CoreRPCError(
                    resp.get('error', 'unknown rpc error'),
                    resp.get('error_code', ''),
                    resp.get('result'),
                )
            return resp.get('result') or {}

    # Convenience typed wrappers
    def publish_workflow(self, workflow_dir: str | Path, owner_user_id: str = 'eval-user') -> dict[str, Any]:
        return self.call(
            'publish_workflow',
            {'workflow_dir': str(Path(workflow_dir).resolve()), 'owner_user_id': owner_user_id},
        )

    def start_session(
        self,
        *,
        workflow_id: str,
        workflow_revision_id: str,
        target_step_id: str,
        user_input: str,
        conversation_id: str = '',
        user_id: str = 'eval-user',
        workflow_mode: str = 'auto',
        external_materials: dict[str, Any] | None = None,
        clarification_values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            'workflow_id': workflow_id,
            'workflow_revision_id': workflow_revision_id,
            'target_step_id': target_step_id,
            'user_input': user_input,
            'user_id': user_id,
            'workflow_mode': workflow_mode,
        }
        if conversation_id:
            req['conversation_id'] = conversation_id
        if external_materials:
            req['external_materials'] = external_materials
        if clarification_values:
            req['clarification_values'] = clarification_values
        return self.call('start_session', req)

    def get_projection(self, session_id: str, user_id: str = 'eval-user') -> dict[str, Any]:
        return self.call('get_projection', {'session_id': session_id, 'user_id': user_id})

    def transition(
        self,
        session_id: str,
        *,
        operation: str,
        targets: list[dict[str, Any]],
        expected_state_version: int,
        graph_hash: str,
        user_id: str = 'eval-user',
        command_id: str = '',
        retry_origin: str = '',
    ) -> dict[str, Any]:
        req: dict[str, Any] = {
            'operation': operation,
            'targets': targets,
            'expected_state_version': expected_state_version,
            'graph_hash': graph_hash,
            'user_id': user_id,
            'workflow_mode': 'auto',
        }
        if command_id:
            req['command_id'] = command_id
        if retry_origin:
            req['retry_origin'] = retry_origin
        return self.call('transition', {'session_id': session_id, 'user_id': user_id, 'request': req})

    def claim_attempt(
        self,
        *,
        session_id: str = '',
        task_id: str = '',
        attempt_id: str = '',
        executor_id: str = 'eval-subagent-worker',
    ) -> dict[str, Any]:
        return self.call(
            'claim_attempt',
            {
                'session_id': session_id,
                'task_id': task_id,
                'attempt_id': attempt_id,
                'executor_id': executor_id,
            },
        )

    def read_attempt_inputs(self, attempt_id: str) -> dict[str, Any]:
        return self.call('read_attempt_inputs', {'attempt_id': attempt_id})

    def save_artifact(
        self,
        *,
        attempt_id: str,
        lease_token: str,
        slot: str,
        content_type: str,
        value: Any,
        seq: int = 1,
        list_index: int | None = None,
    ) -> dict[str, Any]:
        if content_type == 'text' and isinstance(value, str):
            payload_value: Any = {'text': value}
            if list_index is not None:
                payload_value['list_index'] = int(list_index)
        elif isinstance(value, dict) and list_index is not None:
            payload_value = dict(value)
            payload_value['list_index'] = int(list_index)
        else:
            payload_value = value
        return self.call(
            'save_artifact',
            {
                'attempt_id': attempt_id,
                'lease_token': lease_token,
                'slot': slot,
                'seq': seq,
                'content_type': content_type,
                'value': payload_value,
            },
        )

    def complete_attempt(
        self,
        *,
        attempt_id: str,
        lease_token: str,
        summary: str = '',
    ) -> dict[str, Any]:
        return self.call(
            'complete_attempt',
            {
                'attempt_id': attempt_id,
                'lease_token': lease_token,
                'result': {'summary': summary},
            },
        )

    def fail_attempt(
        self,
        *,
        attempt_id: str,
        lease_token: str,
        error_code: str = 'SUBAGENT_FAILED',
        error: str = '',
    ) -> dict[str, Any]:
        return self.call(
            'fail_attempt',
            {
                'attempt_id': attempt_id,
                'lease_token': lease_token,
                'error_code': error_code,
                'result': {'error': error, 'summary': error},
            },
        )

    def patch_artifact(
        self,
        *,
        artifact_id: str,
        base_revision: int,
        value: Any,
        content_type: str = 'text',
        owner: str = 'eval-user',
        skip_invalidation: bool = False,
    ) -> dict[str, Any]:
        if content_type == 'text' and isinstance(value, str):
            payload_value: Any = {'text': value}
        else:
            payload_value = value
        return self.call(
            'patch_artifact',
            {
                'owner': owner,
                'artifact_id': artifact_id,
                'base_revision': base_revision,
                'content_type': content_type,
                'value': payload_value,
                'skip_invalidation': skip_invalidation,
            },
        )

    def delete_artifact(
        self,
        *,
        artifact_id: str,
        base_revision: int,
        owner: str = 'eval-user',
        skip_invalidation: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            'delete_artifact',
            {
                'owner': owner,
                'artifact_id': artifact_id,
                'base_revision': base_revision,
                'skip_invalidation': skip_invalidation,
            },
        )

    def rollback_slot(
        self,
        *,
        session_id: str,
        slot_id: str,
        target_revision: int,
        list_index: int | None = None,
        user_id: str = 'eval-user',
    ) -> dict[str, Any]:
        return self.call(
            'rollback_slot',
            {
                'session_id': session_id,
                'slot_id': slot_id,
                'list_index': list_index,
                'target_revision': target_revision,
                'user_id': user_id,
            },
        )

    def confirm_review(
        self,
        *,
        session_id: str,
        step_id: str,
        expected_state_version: int = 0,
        owner: str = 'eval-user',
        conversation_id: str = '',
    ) -> dict[str, Any]:
        return self.call(
            'confirm_review',
            {
                'session_id': session_id,
                'step_id': step_id,
                'expected_state_version': expected_state_version,
                'owner': owner,
                'conversation_id': conversation_id,
            },
        )

    def continue_workflow(
        self,
        *,
        session_id: str,
        expected_state_version: int = 0,
        owner: str = 'eval-user',
        conversation_id: str = '',
    ) -> dict[str, Any]:
        return self.call(
            'continue_workflow',
            {
                'session_id': session_id,
                'expected_state_version': expected_state_version,
                'owner': owner,
                'conversation_id': conversation_id,
            },
        )

    def list_artifacts(self, session_id: str, include_all: bool = False) -> list[dict[str, Any]]:
        res = self.call('list_artifacts', {'session_id': session_id, 'include_all': include_all})
        return res.get('artifacts') or []

    def dump_audit(self, session_id: str) -> dict[str, Any]:
        return self.call('dump_audit', {'session_id': session_id})
