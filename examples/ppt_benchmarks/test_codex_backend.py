from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
import unittest
from unittest.mock import Mock, patch

from examples.ppt_benchmarks.codex_backend import BridgePool, CodexBridge


class CodexBackendTest(unittest.TestCase):
    def test_tool_arguments_and_context_usage_are_translated(self):
        model = 'gpt-6.2-sol'
        request = {
            'model': model,
            'messages': [{'role': 'user', 'content': 'record the title'}],
            'tools': [{'type': 'function', 'function': {'name': 'record_title', 'description': 'Save a title',
                'parameters': {'type': 'object', 'properties': {'title': {'type': 'string'}}}}}],
        }
        thread = {'model': model, 'modelProvider': 'openai', 'thread': {'id': 'thread'}}
        tool = {'method': 'item/tool/call', 'id': 7, 'params': {'threadId': 'thread',
                'tool': 'ppt_record_title', 'arguments': {'title': 'Alphabet'}}}
        usage = {'method': 'thread/tokenUsage/updated', 'params': {'threadId': 'thread', 'tokenUsage': {
            'total': {'inputTokens': 90, 'outputTokens': 20, 'totalTokens': 110},
            'last': {'inputTokens': 46, 'outputTokens': 5, 'totalTokens': 51},
        }}}
        done = {'method': 'turn/completed', 'params': {'threadId': 'thread',
                'turn': {'id': 'turn', 'status': 'completed'}}}
        with TemporaryDirectory() as folder:
            bridge = CodexBridge(model, Path(folder))
            with patch.object(bridge, '_request', side_effect=[thread, {'turn': {'id': 'turn'}}]) as rpc, \
                 patch.object(bridge, '_receive', side_effect=[tool, usage, done]), \
                 patch.object(bridge, '_send') as send:
                result = bridge.complete(request)
            self.assertEqual(rpc.call_args_list[0].args[1]['dynamicTools'][0]['name'], 'ppt_record_title')
            self.assertTrue(send.call_args.args[0]['result']['success'])
        choice = result['choices'][0]
        self.assertEqual(choice['finish_reason'], 'tool_calls')
        fn = choice['message']['tool_calls'][0]['function']
        self.assertEqual(fn['name'], 'record_title')
        self.assertEqual(json.loads(fn['arguments']), {'title': 'Alphabet'})
        self.assertEqual(result['usage']['total_tokens'], 51)

    def test_bridge_pool_limits_requests_to_two(self):
        simultaneous = Event()
        release = Event()
        lock = Lock()
        active = peak = 0

        def complete(body):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    simultaneous.set()
            try:
                self.assertTrue(release.wait(5))
                return body
            finally:
                with lock:
                    active -= 1

        pool = BridgePool([Mock(complete=complete), Mock(complete=complete)])
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = [executor.submit(pool.complete, value) for value in range(3)]
            try:
                self.assertTrue(simultaneous.wait(5))
            finally:
                release.set()
            self.assertEqual([result.result() for result in results], [0, 1, 2])
        self.assertEqual(peak, 2)

    def test_bridge_slot_is_returned_after_failure(self):
        worker = Mock()
        worker.complete.side_effect = [RuntimeError('first call failed'), 'next call']
        pool = BridgePool([worker])
        with self.assertRaisesRegex(RuntimeError, 'first call failed'):
            pool.complete({})
        self.assertIs(pool.available.get_nowait(), worker)

    def test_unsupported_model_fails_before_starting_a_turn(self):
        bridge = CodexBridge('gpt-6.2-sol', Path('.'))
        with self.assertRaisesRegex(ValueError, 'selected model'):
            bridge.complete({'model': 'different-model', 'messages': []})


if __name__ == '__main__':
    unittest.main()
