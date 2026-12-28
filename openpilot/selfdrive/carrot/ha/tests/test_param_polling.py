import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / 'param_sync.py'
spec = importlib.util.spec_from_file_location('ha_param_sync', path)
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


class PollingTests(unittest.TestCase):
    def test_idle_active_and_expiry(self):
        clock = sync.PollSchedule()
        self.assertEqual(clock.delay({'ok': True, 'pending': []}, 0), 15)
        self.assertEqual(clock.delay({'ok': True, 'pending': [], 'poll_after_s': 3}, 10), 3)
        self.assertEqual(clock.delay({'ok': True, 'pending': []}, 50), 3)
        self.assertEqual(clock.delay({'ok': True, 'pending': []}, 71), 15)
        self.assertEqual(clock.delay({'ok': True, 'pending': [{'id': 1}]}, 80), 3)

    def test_failures_back_off_and_success_resets(self):
        clock = sync.PollSchedule()
        self.assertEqual([clock.delay(None, i) for i in range(5)], [15, 30, 60, 120, 120])
        self.assertEqual(clock.delay({'ok': True, 'pending': [], 'poll_after_s': -1}, 200), 15)
        self.assertEqual(clock.delay(None, 201), 15)

    def test_runtime_migration_preserves_ack_idempotency_outside_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)/'git'
            state = Path(tmp)/'persistent'
            store = sync.ProcessedQueueStore(base/'state'/'param_sync.sqlite3')
            store.record(123, 'car', 'Test', 3, 3, 'applied')
            with patch.object(sync,'BASE',base), patch.object(sync,'STATE',state):
                migrated = sync.persistent_queue_store()
                self.assertEqual(migrated.get(123)['status'],'applied')
                migrated.mark_acked([123])
                again = sync.persistent_queue_store()
                self.assertTrue(again.get(123)['acked'])
                self.assertFalse(store.get(123)['acked'])

    def test_replayed_command_only_resends_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = sync.ProcessedQueueStore(Path(tmp)/'params.sqlite3')
            store.record(123, 'car', 'Test', 3, 3, 'applied')
            calls=[]
            def http(url, **kwargs):
                calls.append(url)
                if '/pending?' in url:
                    return {'ok':True,'pending':[{'id':123,'param_name':'Test','param_value':'3'}]}
                return {'ok':True}
            with patch.object(sync,'_http_request',side_effect=http), patch.object(sync,'fetch_local_settings_snapshot',return_value=None), patch.object(sync,'apply_local_param') as apply, patch.object(sync.time,'sleep',side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    sync.run_param_sync({'url':'https://example.test','device':'car','token':'test'},store)
                apply.assert_not_called()
            self.assertTrue(store.get(123)['acked'])
            self.assertTrue(any('/api/params/ack' in url for url in calls))


class ModernCarrotWebParamTests(unittest.TestCase):
    def _sample_v1_snapshot(self):
        return {
            'categories': [{
                'id': 'DRIVING',
                'labels': {'ko': '주행 제어', 'en': 'Driving', 'zh': '驾驶'},
                'groups': [{
                    'id': 'CRUISE',
                    'labels': {'ko': '크루즈', 'en': 'Cruise', 'zh': '巡航'},
                    'count': 1,
                    'sections': [{
                        'id': 'main',
                        'labels': {'ko': '기본', 'en': 'Main', 'zh': '基本'},
                        'items': ['AutoTurnControl'],
                    }],
                }],
            }],
            'items': {
                'AutoTurnControl': {
                    'title': {'ko': '자동 회전', 'en': 'Auto Turn', 'zh': '自动转向'},
                    'description': {'ko': '설명', 'en': 'Desc', 'zh': '说明'},
                    'default': 0,
                    'min': 0,
                    'max': 3,
                    'unit': 1,
                }
            },
            'values': {'AutoTurnControl': 1},
            'versions': {'AutoTurnControl': 'v-abc123'},
        }

    def test_fetch_normalizes_modern_v1_snapshot(self):
        sample = self._sample_v1_snapshot()
        with patch.object(sync, '_detect_modern_web_base', return_value='http://192.168.1.50:7000'), \
             patch.object(sync, '_http_request', return_value=sample) as req:
            snap = sync.fetch_local_settings_snapshot()
        self.assertTrue(snap['ok'])
        self.assertEqual(snap['values']['AutoTurnControl'], 1)
        self.assertIn('CRUISE', snap['settings']['items_by_group'])
        self.assertEqual(snap['settings']['items_by_group']['CRUISE'][0]['name'], 'AutoTurnControl')
        req.assert_called_once()
        self.assertEqual(req.call_args.args[0], 'http://192.168.1.50:7000/api/v1/settings/snapshot')
        self.assertEqual(req.call_args.kwargs['headers'], {'Host': '192.168.1.50:7000'})

    def test_apply_uses_modern_v1_patch_with_origin_and_version(self):
        sample = self._sample_v1_snapshot()
        calls = []

        def fake_http(url, **kwargs):
            calls.append((url, kwargs))
            if url.endswith('/api/v1/settings/snapshot'):
                return sample
            if url.endswith('/api/v1/settings/value'):
                return {'name': 'AutoTurnControl', 'value': 2, 'version': 'v-def456', 'history_failed': False}
            return None

        with patch.object(sync, '_detect_modern_web_base', return_value='http://192.168.1.50:7000'), \
             patch.object(sync, '_http_request', side_effect=fake_http):
            res = sync.apply_local_param('AutoTurnControl', 2)

        self.assertEqual(res, {'value': 2})
        self.assertEqual(len(calls), 2)
        patch_url, patch_kw = calls[1]
        self.assertEqual(patch_url, 'http://192.168.1.50:7000/api/v1/settings/value')
        self.assertEqual(patch_kw['method'], 'PATCH')
        self.assertEqual(patch_kw['data'], {
            'name': 'AutoTurnControl',
            'expected_version': 'v-abc123',
            'value': 2,
        })
        self.assertEqual(patch_kw['headers'], {
            'Host': '192.168.1.50:7000',
            'Origin': 'http://192.168.1.50:7000',
        })

    def test_apply_rejects_out_of_range_before_patch(self):
        sample = self._sample_v1_snapshot()
        with patch.object(sync, '_detect_modern_web_base', return_value='http://192.168.1.50:7000'), \
             patch.object(sync, '_http_request', return_value=sample) as req:
            res = sync.apply_local_param('AutoTurnControl', 99)
        self.assertIsNone(res)
        self.assertEqual(req.call_count, 1)

    def test_detect_modern_web_base_prefers_wlan0(self):
        sample_ip_out = (
            "2: eth0    inet 10.0.0.5/24 brd 10.0.0.255 scope global eth0\n"
            "3: wlan0   inet 192.168.0.42/24 brd 192.168.0.255 scope global wlan0\n"
        )
        with patch.object(sync.subprocess, 'check_output', return_value=sample_ip_out):
            self.assertEqual(sync._detect_modern_web_base(), 'http://192.168.0.42:7000')
