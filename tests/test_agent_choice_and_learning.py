"""Tests for explicit agent/model selection, Gemini runner, honest failures, watch fallback, and learning loop."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'runtime/storage'))
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'widget'))

import agent_plan
import ask_tier
import backend
import emergency as E
import tiers_config
import watch


class FakePopen:
    def __init__(self, stdout, returncode=0):
        self._stdout = stdout
        self.returncode = returncode
        self.pid = 99999

    def communicate(self, timeout=None):
        return self._stdout, ''

    def wait(self, timeout=None):
        return self.returncode


class AgentChoiceAndLearningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tiers_config_accepts_antigravity_gemini_and_model(self):
        cfg = tiers_config.update(self.home, dict(
            agent_app='antigravity',
            emergency_runner='gemini',
            emergency_model='gemini-2.5-pro',
        ))
        self.assertEqual(cfg['agent_app'], 'antigravity')
        self.assertEqual(cfg['emergency_runner'], 'gemini')
        self.assertEqual(cfg['emergency_model'], 'gemini-2.5-pro')
        with self.assertRaises(tiers_config.ConfigError):
            tiers_config.update(self.home, dict(emergency_runner='unknown'))
        with self.assertRaises(tiers_config.ConfigError):
            tiers_config.update(self.home, dict(emergency_model='bad\nmodel'))

    def test_runners_respects_explicit_runner_and_antigravity_maps_to_gemini(self):
        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(parents=True)
        gem = bin_dir / 'gemini'
        gem.write_text('#!/bin/sh\n')
        gem.chmod(0o755)
        (self.home / '.gemini').mkdir(parents=True)
        (self.home / '.gemini/oauth_creds.json').write_text('{"access_token": "ok"}')
        with mock.patch.object(E, 'claude_binary', return_value=None), \
             mock.patch.object(E, 'codex_binary', return_value=None), \
             mock.patch.object(E, 'gemini_binary', return_value=gem):
            self.assertEqual(E.runners(self.home, 'antigravity', env={}), ['gemini'])
            self.assertEqual(E.runners(self.home, None, env={}, runner_pref='gemini'), ['gemini'])

    def test_run_gemini_parses_json_success_and_failure(self):
        bin_dir = self.home / '.local/bin'
        bin_dir.mkdir(parents=True)
        gem = bin_dir / 'gemini'
        gem.write_text('#!/bin/sh\n')
        gem.chmod(0o755)
        folder = self.home / 'run1'
        folder.mkdir()
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured['cmd'] = cmd
            return FakePopen(json.dumps({'session_id': 'sid-1', 'response': '处理完成'}), returncode=0)

        with mock.patch.object(E, 'gemini_binary', return_value=gem):
            res = E.run_gemini(self.home, folder, '测试提示', {}, 30, popen=fake_popen, model='gemini-2.5-pro')
        self.assertEqual(res['status'], 'done')
        self.assertEqual(res['session'], 'sid-1')
        self.assertIn('-m', captured['cmd'])
        self.assertIn('gemini-2.5-pro', captured['cmd'])

        def fake_fail(cmd, **kwargs):
            return FakePopen(json.dumps({'error': {'message': 'model_not_found'}}), returncode=1)

        with mock.patch.object(E, 'gemini_binary', return_value=gem):
            res2 = E.run_gemini(self.home, folder, '测试提示', {}, 30, popen=fake_fail, model='bad-model')
        self.assertEqual(res2['status'], 'failed')
        self.assertIn('model_not_found', res2['reply'])

    def test_watch_status_falls_back_to_dev_memory_latest(self):
        dm_dir = self.home / '.local/state/dev-memory'
        dm_dir.mkdir(parents=True)
        now = time.time()
        (dm_dir / 'latest.json').write_text(json.dumps({
            'at': now - 10,
            'sample': {
                'at': now - 10,
                'pressure': 2,
                'memory_bytes': 48 * 1024 ** 3,
                'swap_used_bytes': 12 * 1024 ** 3,
                'compressed_bytes': 10 * 1024 ** 3,
                'wired_bytes': 6 * 1024 ** 3,
            },
            'top_memory': [{'pid': 1, 'name': 'language_server', 'mem': '4096M', 'policy': '保留'}],
        }))
        st = watch.status(self.home, now=now)
        self.assertEqual(st['source'], 'dev-memory')
        self.assertEqual(st['pressure'], '警告')
        self.assertAlmostEqual(st['swap_gib'], 12.0, places=1)
        self.assertTrue(any('language_server' in line for line in st['who']))

    def test_friendly_simctl_error_and_repeated_failure_learning(self):
        msg = ask_tier._friendly_error('simulator-delete', RuntimeError('An error was encountered processing the command (domain=NSCocoaErrorDomain, code=4)'))
        self.assertIn('CoreSimulator', msg)
        item = {'kind': 'simulator-delete', 'title': 'iPhone 17'}
        ask_tier._note_failure(self.home, 'simulator-delete:ABC', item, msg)
        ask_tier._note_failure(self.home, 'simulator-delete:ABC', item, msg)
        adaptations = agent_plan.suggest_adaptations(self.home)
        self.assertTrue(any(a['id'] == 'adapt:failed-items' for a in adaptations))

    def test_proposal_decide_and_ignored_adaptation(self):
        for i in range(3):
            agent_plan.remember(self.home, 'decision', 'installer-delete', decision='ignored',
                                note='忽略安装包 {}'.format(i))
        adaptations = agent_plan.suggest_adaptations(self.home)
        self.assertTrue(any(a['id'] == 'adapt:quiet:installer-delete' for a in adaptations))

        # Open proposal older than 7 days must remain visible in open_proposals and decidable
        old_at = time.time() - 15 * 86400
        pfile = self.home / '.local/state/dev-resource-guard/proposals.json'
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_text(json.dumps({'items': [{
            'id': 'p123', 'at': old_at, 'title': '旧方案仍可见', 'plan': '测试', 'why': '依据',
            'status': 'open', 'rule_change': {'rule': 'installer-delete', 'action': 'quiet'},
        }]}))
        self.assertEqual(len(E.open_proposals(self.home)), 1)
        res = E.decide_proposal(self.home, 'p123', accept=True)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(agent_plan.load(self.home)['rules']['installer-delete']['action'], 'quiet')
        self.assertEqual(len(E.open_proposals(self.home)), 0)

    def test_handoff_asks_user_to_choose_when_multiple_apps_installed(self):
        adapter = backend.Adapter(self.home)
        fake_apps = [('antigravity', '/Applications/Antigravity.app'), ('claude', '/Applications/Claude.app')]
        with mock.patch.object(backend, 'installed_agent_apps', return_value=fake_apps):
            reply = adapter.run('plan-handoff')
        self.assertEqual(reply['status'], 'choose')
        self.assertEqual([r['id'] for r in reply['rows']], ['antigravity', 'claude'])


if __name__ == '__main__':
    unittest.main()
