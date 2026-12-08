"""Isolated unit tests for universal disk/memory checks, Flutter SDK lockfile protection, and actionable proposals."""
import errno
import json
import os
from pathlib import Path
import subprocess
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
import checkup
import emergency as E
import owners as O
import service
import shared_caches
import spaces
import tasks as T
import tiers_config
from storage import Activity


class UniversalChecksAndLearningTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_flutter_sdk_pubspec_lock_protects_pub_packages_and_unreadable_falls_back(self):
        repo = self.home / 'work/app'
        repo.mkdir(parents=True)
        (repo / '.git').mkdir()
        (repo / '.fvmrc').write_text(json.dumps({'flutter': '3.27.4'}))
        (repo / 'pubspec.lock').write_text(
            'packages:\n'
            '  http:\n'
            '    dependency: "direct main"\n'
            '    source: hosted\n'
            '    version: "1.2.0"\n'
        )
        sdk_lock = self.home / 'fvm/versions/3.27.4/packages/flutter_tools/pubspec.lock'
        sdk_lock.parent.mkdir(parents=True)
        sdk_lock.write_text(
            'packages:\n'
            '  args:\n'
            '    dependency: "direct main"\n'
            '    source: hosted\n'
            '    version: "2.5.0"\n'
        )
        pub_host = self.home / '.pub-cache/hosted/pub.dev'
        used_by_app = pub_host / 'http-1.2.0'
        used_by_sdk = pub_host / 'args-2.5.0'
        unused_pkg = pub_host / 'stale-0.1.0'
        for d in (used_by_app, used_by_sdk, unused_pkg):
            d.mkdir(parents=True)
            (d / 'lib.dart').write_text('// stub')
            os.utime(d, (time.time() - 10 * 86400, time.time() - 10 * 86400))

        cfg = tiers_config.update(self.home, dict(task_roots=[dict(path=str(self.home / 'work'))]))
        result = shared_caches.look(self.home, cfg, now=time.time(), which=lambda _: None)
        self.assertIn('pub', result)
        self.assertEqual(result['pub']['paths'], [str(unused_pkg)])

        # Unreadable flutter_tools/pubspec.lock must skip pub deletion proposals conservatively.
        if os.geteuid() != 0:
            sdk_lock.chmod(0)
            try:
                fallback = shared_caches.look(self.home, cfg, now=time.time(), which=lambda _: None)
            finally:
                sdk_lock.chmod(0o644)
            self.assertNotIn('pub', fallback)

    def test_orbstack_container_xcode_cas_go_build_and_remove_tree_retry(self):
        now = time.time()
        group_orb = self.home / 'Library/Group Containers/HUAQ24HBR6.dev.orbstack'
        group_orb.mkdir(parents=True)
        (group_orb / 'data.raw').write_bytes(b'x' * 4096)
        dot_orb = self.home / '.orbstack'
        dot_orb.mkdir()
        (dot_orb / 'meta.bin').write_bytes(b'y' * 2048)

        containers = spaces.containers(self.home, run=lambda *a, **kw: mock.Mock(returncode=1, stdout=''))
        orb = next((c for c in containers if c['name'] == 'OrbStack'), None)
        self.assertIsNotNone(orb)
        self.assertGreater(orb['bytes'], 0)

        # Xcode CAS partitions: active newest + old (>7d); sole partition must never be flagged.
        builtin = self.home / 'Library/Developer/Xcode/DerivedData/CompilationCache.noindex/builtin'
        active_part = builtin / 'v2.0'
        stale_part = builtin / 'v1.5'
        active_part.mkdir(parents=True)
        stale_part.mkdir(parents=True)
        (active_part / 'db').write_bytes(b'a' * 1024)
        (stale_part / 'db').write_bytes(b'b' * 2048)
        old_ts = now - 10 * 86400
        os.utime(stale_part / 'db', (old_ts, old_ts))
        os.utime(stale_part, (old_ts, old_ts))

        stale = spaces.xcode_cas_stale(self.home, now=now, min_bytes=0)
        self.assertEqual([Path(s['path']).name for s in stale], ['v1.5'])
        self.assertEqual(stale[0]['active'], 'v2.0')

        # Remove active -> only one partition remains -> empty list.
        T.remove_tree(active_part)
        self.assertEqual(spaces.xcode_cas_stale(self.home, now=now, min_bytes=0), [])

        # Checkup adds note on xcode category without double-counting when stale CAS exists.
        active_part.mkdir(parents=True, exist_ok=True)
        (active_part / 'db').write_bytes(b'a' * 1024)
        cfg = tiers_config.update(self.home, dict(task_roots=[]))
        report = checkup.scan(self.home, cfg, simulators_bytes=0, now=now,
                              info=lambda *a, **kw: {}, is_mount=lambda *a, **kw: False)
        xcode_cat = next((c for c in report['categories'] if c['id'] == 'xcode'), None)
        if spaces.xcode_cas_stale(self.home, now=now):
            self.assertIn('旧编译缓存分区', xcode_cat['note'])

        # Go build cache detection & ask_tier candidate + execute.
        go_cache = self.home / 'Library/Caches/go-build'
        go_cache.mkdir(parents=True)
        (go_cache / '00').write_bytes(b'z' * 4096)
        found_go = spaces.go_build_cache(self.home, min_bytes=1)
        self.assertIsNotNone(found_go)
        self.assertEqual(found_go['path'], str(go_cache))

        # External GOCACHE on /Volumes/... must be skipped.
        go_env = self.home / 'Library/Application Support/go/env'
        go_env.parent.mkdir(parents=True)
        go_env.write_text('GOCACHE=/Volumes/External/go-build\n')
        self.assertIsNone(spaces.go_build_cache(self.home, min_bytes=1))
        go_env.unlink()

        with mock.patch.object(spaces, 'GO_BUILD_MIN_BYTES', 1), \
             mock.patch.object(spaces, 'XCODE_CAS_MIN_BYTES', 1):
            idle_act = Activity()
            added = {}
            ask_tier.other_candidates(self.home, idle_act, now,
                                      lambda kind, key, title, bytes_, reason, fp, **ex: added.setdefault(kind + ':' + key, dict(id=kind + ':' + key, kind=kind, title=title, bytes=bytes_, reason=reason, fingerprint=fp, **ex)))
            self.assertIn('xcode-cas-delete:' + str(stale_part), added)
            self.assertIn('go-build-clean:' + str(go_cache), added)

            # Execute go-build-clean recreates empty dir; xcode-cas-delete removes stale partition.
            pending_data = ask_tier.empty_pending()
            for item in added.values():
                pending_data['items'].append(dict(item, loses=ask_tier.LOSES[item['kind']], state='pending', result=None, updated=now))
            ask_tier.save(self.home, ask_tier.PENDING, pending_data)
            settings = service.configure(self.home)
            res = ask_tier.execute(self.home, cfg, settings,
                                   ['go-build-clean:' + str(go_cache), 'xcode-cas-delete:' + str(stale_part)],
                                   lambda args: '[]', activity=idle_act, now=now)
            self.assertEqual([r['outcome'] for r in res], ['已完成', '已完成'])
            self.assertTrue(go_cache.is_dir())
            self.assertFalse((go_cache / '00').exists())
            self.assertFalse(stale_part.exists())

        # remove_tree ENOTEMPTY retry test.
        flaky_dir = self.home / 'flaky'
        flaky_dir.mkdir()
        (flaky_dir / 'file').write_text('hi')
        calls = {'n': 0}
        real_rmtree = T.shutil.rmtree

        def flaky_rmtree(target, *a, **kw):
            calls['n'] += 1
            if calls['n'] < 3:
                raise OSError(errno.ENOTEMPTY, 'Directory not empty')
            return real_rmtree(target, *a, **kw)

        with mock.patch.object(T.shutil, 'rmtree', side_effect=flaky_rmtree), mock.patch.object(T.time, 'sleep'):
            T.remove_tree(flaky_dir)
        self.assertEqual(calls['n'], 3)
        self.assertFalse(flaky_dir.exists())

    def test_trash_tcc_unreadable_keeps_pending_item_with_clear_message(self):
        now = time.time()
        pending = ask_tier.empty_pending()
        pending['items'].append(dict(
            id='trash-empty:' + str(self.home / '.Trash'),
            kind='trash-empty',
            title='废纸篓',
            bytes=8 * 1024 ** 3,
            reason='废纸篓占了 8.0 GB',
            loses=ask_tier.LOSES['trash-empty'],
            fingerprint='bytes:8',
            state='pending',
            result=None,
            updated=now,
        ))
        ask_tier.save(self.home, ask_tier.PENDING, pending)
        cfg = tiers_config.update(self.home, dict(task_roots=[]))
        settings = service.configure(self.home)
        idle_act = Activity()
        with mock.patch.object(spaces, 'trash_size', return_value=None):
            res = ask_tier.execute(self.home, cfg, settings, ['trash-empty:' + str(self.home / '.Trash')],
                                   lambda args: '[]', activity=idle_act, now=now)
        self.assertEqual(res[0]['outcome'], '已跳过')
        self.assertIn('权限', res[0]['reason'])
        still = ask_tier.load(self.home, ask_tier.PENDING, ask_tier.empty_pending())
        self.assertEqual(len(still['items']), 1)

    def test_actionable_closed_loop_proposals_and_cli_parsing(self):
        folder = self.home / 'run1'
        folder.mkdir()
        (folder / E.MATERIAL).write_text(json.dumps(dict(at=time.time(), orphans=[], tasks=[], simulators=[])))

        with self.assertRaises(ValueError):
            E.decide(folder, 'propose', note='坏规则', summary='s', why='w', rule='no-such-rule', rule_action='clean')
        with self.assertRaises(ValueError):
            E.decide(folder, 'propose', note='坏动作', summary='s', why='w', rule='build-slots', rule_action='auto')

        entry = E.decide(folder, 'propose', note='构建槽上限调到 60 GB', summary='空间够用时减少反复重编',
                         why='当前 20 GB 频繁命中上限', rule='build-slots', rule_action='clean', params={'max_gib': 60})
        self.assertEqual(entry['rule_change'], dict(rule='build-slots', action='clean', params={'max_gib': 60}))

        # Also test non-actionable proposal.
        plain = E.decide(folder, 'propose', note='仅记录偏好', summary='把新仓库放到外接盘', why='空间紧张')
        self.assertNotIn('rule_change', plain)

        added = E.add_proposals(self.home, [entry, plain], folder, time.time())
        self.assertEqual(len(added), 2)

        rules_rows = backend.rows_rules(self.home)
        prop_rows = {r['title']: r for r in rules_rows if r['category'] == '策略建议'}
        self.assertEqual(prop_rows['构建槽上限调到 60 GB']['tag'], '改规则')
        self.assertEqual(prop_rows['构建槽上限调到 60 GB']['outcome'], '采纳即生效')
        self.assertIn('采纳后生效', prop_rows['构建槽上限调到 60 GB']['detail'])
        self.assertEqual(prop_rows['仅记录偏好']['outcome'], '仅记偏好')

        props = {p['title']: p for p in E.open_proposals(self.home)}
        res_plain = E.decide_proposal(self.home, props['仅记录偏好']['id'], accept=True)
        self.assertIn('仅记录偏好', res_plain['message'])

        res_rc = E.decide_proposal(self.home, props['构建槽上限调到 60 GB']['id'], accept=True)
        self.assertIn('已更新对应规则', res_rc['message'])
        self.assertEqual(agent_plan.load(self.home)['rules']['build-slots']['params']['max_gib'], 60)

        # CLI wiring via service.emergency_command preserves --rule / --rule-action / --param.
        args = mock.Mock(
            value='propose', more=[], why='w', note='CLI 提案', decision=None,
            summary='改默认规则参数', cause='', need='', when='', then='', replaces='',
            rule='idle-servers', rule_action='auto', param=['quiet_hours=6'],
        )
        with mock.patch.dict(os.environ, {E.DIR_ENV: str(folder)}):
            cli_entry = service.emergency_command(self.home, args)
        self.assertEqual(cli_entry['rule_change'], dict(rule='idle-servers', action='auto', params={'quiet_hours': 6.0}))

    def test_leased_simulators_and_generic_system_daemon_leak_warning(self):
        udid = 'AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE'
        now = time.time()
        dm_dir = self.home / '.local/state/dev-memory'
        dm_dir.mkdir(parents=True)
        (dm_dir / 'latest.json').write_text(json.dumps({
            'at': now - 5,
            'sample': {'at': now - 5, 'pressure': 2},
            'external_resources': [
                {'kind': 'simulator', 'id': 'simulator:' + udid, 'eligible': False, 'reason': 'leased_by_task'},
            ],
            'top_memory': [
                {'pid': 888, 'name': 'audioanalyticsd', 'mem': '18G', 'policy': '保留：系统服务'},
            ],
        }))
        act = Activity(lease_refs=['lease:' + udid.lower()])
        leased = E.leased_simulators(self.home, activity=act, now=now)
        self.assertIn(udid, leased)

        table = {
            1: {'pid': 1, 'ppid': 0, 'uid': 0, 'rss': 1024, 'pcpu': 0.0, 'cpu': 1.0, 'age': 1000, 'lstart': 't0', 'command': '/sbin/launchd'},
            100: {'pid': 100, 'ppid': 1, 'uid': 501, 'rss': 1024 * 1024, 'pcpu': 0.0, 'cpu': 1.0, 'age': 500, 'lstart': 't1',
                  'command': 'launchd_sim /Users/x/Library/Developer/CoreSimulator/Devices/{}/data/var/run/launchd_sim.pid'.format(udid)},
        }
        described = O.describe(table, [100], {}, {}, set(), now, leased=leased)
        self.assertEqual(described[0]['owner']['kind'], 'lease')
        self.assertIn('占用（保留）', described[0]['fact'])

        # backend memory_page: both leased sim and >10 GiB system daemon leak highlight (watch.json mode).
        (self.home / '.fixture-simulators.json').write_text(json.dumps([
            {'id': udid, 'name': 'iPhone 17 Pro', 'pids': [100], 'rss_kib': 500000, 'reason': 'simulator_not_attached', 'attached': []}
        ]))
        watch_dir = self.home / '.local/state/dev-resource-guard'
        watch_dir.mkdir(parents=True, exist_ok=True)
        (watch_dir / 'watch.json').write_text(json.dumps({
            'who': {
                'at': now - 5,
                'groups': [
                    {'tool': 'audioanalyticsd', 'title': 'audioanalyticsd', 'owner': {'kind': 'service', 'name': 'audioanalyticsd'},
                     'projects': [], 'bytes': 34 * 1024 ** 3, 'cores': 0.9, 'busy_since': now - 1800, 'pids': [999], 'fact': '后台服务'},
                    {'tool': 'mds_stores', 'title': 'mds_stores', 'owner': {'kind': 'service', 'name': 'mds_stores'},
                     'projects': [], 'bytes': 1 * 1024 ** 3, 'cores': 0.1, 'busy_since': None, 'pids': [555], 'fact': '后台服务'},
                ],
            },
        }))
        page = backend.Adapter(self.home).memory_page()
        rows = page['rows']
        sim_row = next(r for r in rows if r['id'] == 'sim:' + udid)
        self.assertEqual(sim_row['category'], '正在用')
        self.assertFalse(sim_row['eligible'])
        self.assertIn('设备租约占用', sim_row['reason'])

        leak_notice = next((r for r in rows if r['id'] == 'leak:999'), None)
        self.assertIsNotNone(leak_notice)
        self.assertEqual(leak_notice['category'], '说明')
        self.assertIn('活动监视器', leak_notice['reason'])

        audio_row = next(r for r in rows if r['id'] == 'proc:999')
        self.assertEqual(audio_row['tag'], 'warn')
        mds_row = next(r for r in rows if r['id'] == 'proc:555')
        self.assertEqual(mds_row['tag'], 'use')

        # Also test top_memory fallback when watch.json who is absent.
        (watch_dir / 'watch.json').unlink()
        page_fb = backend.Adapter(self.home).memory_page()
        fb_rows = page_fb['rows']
        self.assertTrue(any(r['id'] == 'leak:888' for r in fb_rows))
        self.assertEqual(next(r for r in fb_rows if r['id'] == 'proc:888')['tag'], 'warn')


if __name__ == '__main__':
    unittest.main()
