"""隔离运行真实登记入口、Sidecar 进程、派单与只读回执。仅替换宿主 agentapi。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from synapse import adapters, agy_sidecar, bus, cli, config, protocol, receipt
from tests.test_r15_wrong_session_wait import (
    _IsolatedDesktopHost, _McpStdioClient, _append_agy_user, _append_agy_reply, _append_codex_reply,
)

_FAKE = r"""
import json, sys
from pathlib import Path
home = Path.home()
action = sys.argv[1]
sid = (home / 'target').read_text()
mode = (home / 'mode').read_text()
if mode in ('all', 'child'):
    sid = sys.argv[2] if action == 'get-conversation-metadata' else sys.argv[3]
    with (home / 'observed').open('a') as f:
        f.write(action + ' ' + sid + '\n')
log = home / '.gemini/antigravity/brain' / sid / '.system_generated/logs/transcript_full.jsonl'
def append(text):
    rows = log.read_text().splitlines()
    row = dict(step_index=json.loads(rows[-1])['step_index']+1, type='USER_INPUT',
               source='USER_EXPLICIT', status='DONE', content='<USER_REQUEST>\n'+text+'\n</USER_REQUEST>')
    if mode == 'system':
        row.update(type='SYSTEM_MESSAGE', source='SYSTEM')
    with log.open('a') as f:
        f.write(json.dumps(row)+'\n')
if action == 'get-conversation-metadata':
    assert sys.argv[2:] == [sid]
    if mode == 'concurrent':
        append('different request')
    reply = {'conversationMetadata': {'metadata': {'rootConversationId': sid, 'createdAt': 1}}}
    if mode == 'child':
        reply['conversationMetadata']['metadata']['parentConversationId'] = 'parent'
else:
    assert action == 'send-message' and sys.argv[2:4] == ['--as-user', sid] and len(sys.argv)==5
    with (home / 'count').open('a') as f:
        f.write('1\n')
    if mode != 'late':
        append(sys.argv[-1])
    if mode == 'drop':
        sys.exit(1)
    reply = {'sendMessage': {}}
print(json.dumps({'response':reply}))
"""


class HostedDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.host = h = _IsolatedDesktopHost(Path(tmp.name))
        self.target = 'agy:' + h.agy_target
        self.caller = 'codex:' + h.codex_caller
        env = mock.patch.dict(os.environ, h.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.initial = h.read_state()
        self.config = h.home / '.gemini/config/config.json'
        self.mode = h.home / 'mode'
        self.mode.write_text('ok')
        (h.home / 'target').write_text(h.agy_target)
        fake = h.home / 'agentapi'
        fake.write_text('#!' + sys.executable + '\n' + _FAKE)
        fake.chmod(0o700)

    def management(self, *args):
        return cli.main(['config', 'agy-sidecar', *args])

    def register(self):
        state = self.management('register', '--session', self.host.agy_target, '--as-user')
        self.assertEqual(state['reason'], 'host_disabled', state)
        self.name = state['sidecarId']

    def start(self):
        self.register()
        self.config.write_text(json.dumps({'sidecars': {self.name: {'enabled': True}}}))
        self.launch_host()

    def launch_host(self):
        spec = json.loads((self.config.parent / 'sidecars' / self.name / 'sidecar.json').read_text())
        env = dict(spec['env'], HOME=str(self.host.home), PATH=str(self.host.home),
                   ANTIGRAVITY_EXECUTABLE_DATA_DIR=str(self.host.home))
        self.proc = subprocess.Popen([spec['command'], *spec['args']], env=env, cwd=self.host.home,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.stop)
        until = time.monotonic() + 6
        while self.proc.poll() is None and time.monotonic() < until:
            if self.management('status')['ready']:
                return
            time.sleep(0.03)
        self.fail('registered Sidecar did not start')

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        out, err = self.proc.communicate(timeout=5)
        self.assertEqual((out, err), (b'', b''))

    def send(self, text='test body', **options):
        return bus.send_message(self.target, text, caller_spec=self.caller, mode='app', no_flash=True,
                                strict_atomic=True, **options)

    def assert_writes(self, expected):
        count = self.host.home / 'count'
        self.assertEqual(len(count.read_text().splitlines()) if count.exists() else 0, expected)
        self.assertEqual(self.host.read_state(), self.initial)
        self.assertFalse(self.host.events_file.exists())

    def test_registration_requires_explicit_consent_and_is_independent_of_mcp(self):
        self.assertFalse(self.management('status')['selected'])
        with self.assertRaisesRegex(ValueError, 'consent'):
            self.management('register', '--session', self.host.agy_target)
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.management('register', '--session', 'bad', '--as-user')
        self.assertFalse(self.config.exists())
        self.register()
        self.assertFalse(self.config.exists())
        self.assertEqual(self.send()['receiptDetail'], 'sidecar_host_disabled')
        self.config.write_text(json.dumps({'sidecars': {self.name: {'enabled': True}}}))
        self.assertEqual(self.send()['receiptDetail'], 'sidecar_unavailable')
        self.assertFalse(self.management('unregister')['selected'])
        self.assert_writes(0)

    def test_all_sessions_requires_explicit_scope_and_route_and_never_upgrades_legacy(self):
        enable = ('enable', '--all-sessions', '--as-user')
        for args in [('enable',), ('enable', '--all-sessions'), ('enable', '--as-user'),
                     (*enable, '--session', self.host.agy_target), ('status', '--all-sessions'),
                     ('register', '--session', self.host.agy_target, '--as-user', '--all-sessions')]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.management(*args)
        config.set_agent_disabled('agy', True)
        with self.assertRaisesRegex(ValueError, 'sidecar_app_route_required'):
            self.management(*enable)
        self.assertFalse(self.management('status')['selected'])
        config.set_agent_disabled('agy', False)
        self.register()
        self.assertFalse(self.management(*enable)['ok'])
        state = self.management('status')
        self.assertEqual(state['sessionId'], self.host.agy_target)
        self.assertFalse(state['enabled'])
        self.assertFalse(self.config.exists())
        self.assert_writes(0)

    def test_all_sessions_one_enable_routes_each_mcp_task_to_one_verified_root(self):
        h = self.host
        self.mode.write_text('all')
        observed = h.home / 'observed'
        enable = ('enable', '--all-sessions', '--as-user')
        # 启用时宿主尚未加载。稍后启动的是真实清单里的生产入口。
        saved = self.management(*enable)
        self.assertTrue(saved['enabled'] and saved['asUser'] and saved['scope'] == 'all', saved)
        self.assertFalse(saved['ready'] or saved['targetVerified'])
        self.name = saved['sidecarId']
        self.assertTrue(json.loads(self.config.read_text())['sidecars'][self.name]['enabled'])
        self.assertEqual(self.send()['receiptDetail'], 'sidecar_unavailable')
        self.assert_writes(0)
        self.launch_host()
        self.assertTrue(self.management(*enable, '--if-id', self.name)['ready'])
        self.assertFalse(self.management('status')['targetVerified'])
        self.assertFalse(self.management('status', '--session', '*')['ready'])
        self.assertFalse(observed.exists())
        self.assertTrue(self.management('status', '--session', h.agy_target)['targetVerified'])
        client = _McpStdioClient(h.env)
        self.addCleanup(client.close)

        def call(name, **kwargs):
            r = client.call_tool('synapse_' + name, {'from': self.caller, **kwargs})
            self.assertFalse(r['isError'], r)
            return r['data']

        for index, (sid, path, other) in enumerate([
            (h.agy_target, h.agy_transcript, h.agy_other_transcript),
            (h.agy_other, h.agy_other_transcript, h.agy_transcript),
        ]):
            target = 'agy:' + sid
            old = other.read_bytes()
            prompt = 'same body'
            prep = call('prepare', to=target, prompt=prompt, returnVia='inline', noFlash=True)
            tid = prep['task']
            sent = call('send', to=target, text=prep['marker'] + prompt, task=tid, mode='app',
                        noFlash=True, strictAtomic=True, launchIfClosed=False, waitTimeoutSeconds=0)
            self.assertTrue(sent['receiptVerified'], sent)
            self.assertEqual(sent['wakeChannel'], adapters.AGY_SIDECAR)
            self.assertEqual(sent['deliveryState'], 'delivered_verified')
            call('confirm', task=tid, noLaunch=True)
            answer = 'ack-' + str(index)
            _append_agy_reply(path, sent['receiptAnchor'] + 1, answer)
            self.assertEqual(call('result', task=tid, waitSeconds=4)['text'], answer)
            self.assertEqual(other.read_bytes(), old)
        self.mode.write_text('child')
        self.assertFalse(self.management('status', '--session', h.agy_target)['targetVerified'])
        self.assertFalse(self.send('must not write')['receiptVerified'])
        self.assertEqual([r for r in observed.read_text().splitlines() if r.startswith('send-message ')],
                         ['send-message ' + h.agy_target, 'send-message ' + h.agy_other])
        self.assert_writes(2)
        self.assertFalse(self.management('unregister', '--if-id', self.name)['selected'])
        self.assertEqual(self.proc.wait(timeout=4), 0)

    def test_stale_gui_revoke_does_not_remove_new_registration(self):
        self.register()
        old = self.name
        self.assertFalse(self.management('unregister', '--if-id', old)['selected'])
        self.register()
        self.assertNotEqual(self.name, old)
        stale = self.management('unregister', '--if-id', old)
        self.assertFalse(stale['ok'])
        self.assertEqual(stale['reason'], 'registration_changed')
        self.assertEqual(self.management('status')['sidecarId'], self.name)
        self.assertFalse(self.config.exists())
        self.assert_writes(0)

    def test_ipc_without_bus_attempt_never_dispatches(self):
        self.start()
        response = agy_sidecar.send(self.host.agy_target, 'test', request_id='message:send-0123456789ab',
                                    before_send=lambda: None, deadline=time.monotonic() + 3)
        self.assertFalse(response['ok'])
        self.assert_writes(0)

    def test_manifest_mcp_long_dispatch_reply_and_revocation(self):
        self.start()
        client = _McpStdioClient(self.host.env)
        self.addCleanup(client.close)

        def call(name, **kwargs):
            r = client.call_tool('synapse_' + name, {'from': self.caller, **kwargs})
            self.assertFalse(r['isError'], r)
            return r['data']

        prompt = ('\n\n1. 测试\n   - 片段 😺 α' * 64).strip()
        prep = call('prepare', to=self.target, prompt=prompt, returnVia='inline', noFlash=True)
        task = prep['task']
        sent = call('send', to=self.target, text=prep['marker'] + prompt, task=task, mode='app', noFlash=True)
        self.assertEqual(sent['wakeChannel'], adapters.AGY_SIDECAR)
        self.assertIs(sent['receiptVerified'], True, sent)
        self.assertEqual(sent['receiptAnchor'], 11)
        self.assertTrue(call('send', to=self.target, text=prep['marker'] + prompt, task=task)['deduplicated'])
        call('confirm', task=task, noLaunch=True)
        _append_agy_reply(self.host.agy_transcript, 12, 'original reply')
        _append_agy_user(self.host.agy_transcript, 13, 'unrelated prompt')
        _append_agy_reply(self.host.agy_transcript, 14, 'unrelated reply')
        for _ in range(2):
            answer = call('result', task=task, waitSeconds=4)
            self.assertEqual(answer.get('text'), 'original reply', answer)
        self.assertFalse(self.management('unregister')['selected'])
        self.assertEqual(self.proc.wait(timeout=4), 0)
        self.assert_writes(1)

    def test_wrong_recipient_window_policy_and_competing_changes_no_input(self):
        self.start()
        other = bus.send_message('agy:' + self.host.agy_other, 'elsewhere', mode='app')
        self.assertEqual(other['receiptDetail'], 'sidecar_session_mismatch')
        self.assertEqual(self.send(window_title='other')['receiptDetail'], 'sidecar_target_constraint')
        self.mode.write_text('concurrent')
        self.assertEqual(self.send()['receiptDetail'], 'sidecar_conversation_changed')
        config.set_agent_disabled('agy', True)
        self.assertEqual(self.send()['status'], 'route_blocked')
        self.assertFalse(self.management('status')['ready'])
        self.assert_writes(0)

    def test_dropped_response_cannot_sign_same_body_or_replay(self):
        self.start()
        self.mode.write_text('drop')
        r = self.send()
        self.assertEqual(r['deliveryState'], 'submitted_unconfirmed', r)
        self.assertIs(r['submitObserved'], False)
        self.assertFalse(r['autoResendAllowed'])
        for _ in range(2):
            self.assertFalse(bus.wake_retry(r['receiptId'], caller_spec=self.caller)['receiptVerified'])
        self.assert_writes(1)

    def test_unreadable_or_ambiguous_route_never_uses_app_default(self):
        self.start()
        path = self.host.syn_home / 'config.json'
        saved = path.read_bytes()
        path.unlink()
        for value in (None, '{"disabledAgents":["agy"', '{"disabledAgents":"agy"}',
                      '{"disabledAgents":["agy"],"disabledAgents":[]}', '{"agentApps":{"agy":0}}',
                      '{"agentWakeModes":{"agy":"unexpected"}}'):
            with self.subTest(config=value):
                if value is not None:
                    path.write_text(value)
                self.assertFalse(self.management('status')['ready'])
                result = self.send()
                self.assertFalse(result['receiptVerified'])
                self.assertEqual(result['receiptDetail'], 'sidecar_route_unconfirmed')
                self.assert_writes(0)
        path.write_bytes(saved)
        self.assertTrue(self.management('status')['ready'])
        self.assert_writes(0)

    def test_old_desktop_wait_does_not_inherit_registration(self):
        # 通过实际会话标题解析得到等待任务，登记后只推进一次原轮询。
        with sqlite3.connect(self.host.agy_brain.parent / 'conversation_summaries.db') as db:
            db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT)')
            db.execute('INSERT INTO conversation_summaries VALUES (?, ?)', (self.host.agy_target, 'AgentSynapse'))
        with mock.patch.object(bus, '_launch_deliver_wait', return_value='in_process_only'):
            result = bus.send_message(self.target, 'before registration', caller_spec=self.caller,
                                      mode='app', no_flash=True, wait_timeout=10)
        self.assertEqual(result['deliveryState'], 'waiting_target')
        self.start()
        bus.poll_delivery_wait_once(result['task'])
        record = json.loads((self.host.syn_home / 'dispatches' / result['task'] / 'task.json').read_text())
        self.assertEqual(record['receiptDetail'], 'sidecar_new_request_required')
        self.assertFalse(record.get('receiptVerified'))
        self.assertFalse((self.host.home / 'count').exists())
        self.assertEqual(self.host.read_state()['b_writes']['Antigravity'], 0)

    def _check_return(self, *, drop_ack):
        self.start()
        h = self.host
        h.update_state(active_session_by_app={'ChatGPT': 'CodexTargetB'})
        self.mode.write_text('drop' if drop_ack else 'ok')
        target = 'codex:' + h.codex_target
        prep = bus.prepare(self.target, target, 'offline test', return_via='wake', wake_mode='app',
                           no_flash=True, stall_timeout=3.0)
        tid = prep['task']
        sent = bus.send_message(target, prep['marker'] + 'offline test', caller_spec=self.target, mode='app',
                                window_title='CodexTargetB', no_flash=True, task_id=tid)
        self.assertTrue(sent.get('receiptVerified'), sent.get('receiptDetail'))
        bus.confirm(tid, caller_spec=self.target, no_launch=True)
        _append_codex_reply(h.codex_target_rollout, 'original result')
        bus.watch(tid)
        task = bus.load_task(tid)
        self.assertEqual(task['wakeChannel'], adapters.AGY_SIDECAR)
        self.assertIs(task['receiptVerified'], not drop_ack)
        self.assertIs(task['submitObserved'], not drop_ack)
        if drop_ack:
            self.assertEqual(task['deliveryState'], 'submitted_unconfirmed')
        else:
            self.assertEqual(task['status'], 'woken')
            self.assertEqual(task['receiptAnchor'], 11)
        for _ in range(2):
            self.assertIs(bus.wake_retry(tid, caller_spec=self.target)['receiptVerified'], not drop_ack)
            self.assertEqual(bus.result_of(tid, caller_spec=self.target)['text'], 'original result')
        self.assertEqual((h.home / 'count').read_text(), '1\n')
        self.assertEqual(h.read_state()['b_writes']['Antigravity'], 0)

    def test_app_result_reaches_original_caller_once(self):
        self._check_return(drop_ack=False)

    def test_lost_return_ack_preserves_result_with_no_replay(self):
        self._check_return(drop_ack=True)

    def test_ack_needs_unique_explicit_input_late_recheck_is_read_only(self):
        self.start()
        self.mode.write_text('system')
        system = self.send('system event')
        self.assertIs(system['submitObserved'], True)
        self.assertFalse(system['receiptVerified'])
        self.mode.write_text('late')
        late = self.send('delayed')
        self.assertFalse(late['receiptVerified'])
        _append_agy_user(self.host.agy_transcript, 12, 'delayed')
        self.assertTrue(bus.wake_retry(late['receiptId'], caller_spec=self.caller)['receiptVerified'])
        _append_agy_user(self.host.agy_transcript, 13, 'delayed')
        self.assertFalse(bus.wake_retry(late['receiptId'], caller_spec=self.caller)['receiptVerified'])
        self.assert_writes(2)

    def test_restart_before_ack_cannot_claim_external_copy(self):
        self.start()
        baseline = receipt.capture_session_baseline('agy', self.host.agy_target, adapters)
        self.mode.write_text('late')
        key = self.send('restart')['receiptId']
        folder = self.host.syn_home / 'dispatches' / key
        rec = json.loads((folder / 'task.json').read_text())
        rec.update(status='sending', inFlightAttempt=dict(
            stage='write_in_flight', targetAgent='agy', targetSession=self.host.agy_target,
            wakeChannel=adapters.AGY_SIDECAR, expectedSha256=protocol.digest('restart'),
            receiptBaseline=baseline, claimId=key, isPreparedTask=False))
        _append_agy_user(self.host.agy_transcript, 11, 'restart')
        with bus.locked(folder):
            bus._converge_crashed_inflight_locked(folder, rec, source='test')
        disk = json.loads((folder / 'task.json').read_text())
        self.assertFalse(disk['receiptVerified'])
        self.assertFalse(disk['submitObserved'])
        self.assertFalse(disk['autoResendAllowed'])
        self.assert_writes(1)
