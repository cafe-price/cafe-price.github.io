"""Recovery state-machine tests; all API responses are local fakes."""
import json
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import test_refresh as fixtures
import recovery_policy as policy

core = fixtures.core
refresh = fixtures.refresh
metrics = fixtures.metrics


class RecoveryPolicyTests(unittest.TestCase):
    def test_status_and_body_authorization_errors_require_manual_fix(self):
        samples = [
            {'httpStatus': 401}, {'httpStatus': 403},
            {'apiCode': '401'}, {'message': 'Invalid signature.'},
            {'message': 'Request is not authorized.'},
            {'message': 'HMAC format is invalid.'},
            {'message': 'Specified signature is expired.'},
            {'message': 'Unknown error occurred, please contact api-gateway channel for the details.'},
        ]
        for detail in samples:
            with self.subTest(detail=detail):
                self.assertEqual(policy.classify_error(detail), 'authorization')
                self.assertTrue(policy.requires_manual(detail))
        self.assertTrue(policy.requires_manual({}, 'HTTP 403'))
        self.assertTrue(policy.requires_manual({}, 'HTTP 401'))

    def test_temporary_and_processing_errors_are_distinguished(self):
        samples = [
            ({'httpStatus': 429}, 'rate_limit'),
            ({'apiCode': '429'}, 'rate_limit'),
            ({'httpStatus': 503}, 'transient'),
            ({'httpStatus': 504, 'apiCode': '429'}, 'rate_limit'),
            ({'httpStatus': 503, 'message': 'Access denied'}, 'authorization'),
            ({'exceptionType': 'TimeoutError', 'phase': 'request'}, 'transient'),
            ({'phase': 'price_processing', 'exceptionType': 'ValueError'}, 'processing'),
            ({'httpStatus': 400}, 'client_error'),
            ({'httpStatus': 404}, 'client_error'),
            ({'phase': 'response_validation', 'exceptionType': 'ApiResponseError'}, 'unknown'),
        ]
        for detail, expected in samples:
            with self.subTest(detail=detail):
                self.assertEqual(policy.classify_error(detail), expected)
        self.assertFalse(policy.requires_manual({'httpStatus': 429}))
        self.assertFalse(policy.requires_manual({'httpStatus': 503}))

    def test_backoff_increases_and_rounds_up_instead_of_shortening_wait(self):
        now = datetime(2026, 11, 30, 6, 12, 59, 900000, tzinfo=timezone.utc)
        for count, hours in [(1, 24), (2, 48), (3, 96), (4, 168), (9, 168)]:
            with self.subTest(count=count):
                deadline = policy.cooldown_deadline(now, count)
                floor = now + timedelta(hours=hours, minutes=1)
                self.assertGreaterEqual(deadline, floor)
                self.assertLess(deadline, floor + timedelta(minutes=1))
                self.assertEqual((deadline.second, deadline.microsecond), (0, 0))
                self.assertEqual(deadline.utcoffset(), timedelta(0))

    def test_server_retry_after_overrides_seven_day_cap(self):
        now = datetime(2026, 11, 30, 6, 12, 59, tzinfo=timezone.utc)
        future = now + timedelta(days=20)
        for header in [str(20 * 86400), format_datetime(future, usegmt=True)]:
            with self.subTest(header=header):
                self.assertGreaterEqual(policy.cooldown_deadline(now, 9, header), future)

    def test_transient_backoff_and_server_deadline(self):
        now = datetime(2026, 12, 2, 11, 35, tzinfo=timezone.utc)
        for count, minutes in enumerate([15, 30, 60, 120, 240, 360, 360], start=1):
            with self.subTest(count=count):
                self.assertEqual(policy.cooldown_deadline(now, count, kind='transient'),
                                 now + timedelta(minutes=minutes))
        self.assertEqual(policy.cooldown_deadline(now, 1, '86400', kind='transient'),
                         now + timedelta(days=1))

    def test_bad_or_expired_retry_after_never_removes_minimum_cooldown(self):
        now = datetime(2026, 11, 30, 6, 12, 59, tzinfo=timezone.utc)
        for header in [None, '', '-10', 'NaN', 'Infinity', '1e9999', 'nonsense',
                       format_datetime(now - timedelta(days=1), usegmt=True)]:
            with self.subTest(header=header):
                self.assertGreaterEqual(policy.cooldown_deadline(now, 1, header),
                                        now + timedelta(hours=24, minutes=1))


class AutomaticRecoveryTests(unittest.TestCase):
    def setUp(self):
        # Own only the fixture instance; do not subclass/import its TestCase,
        # which would cause unittest discovery to execute its suite twice.
        self.fixture = fixtures.RefreshTests()
        self.addCleanup(self.fixture.doCleanups)

    def paused_state(self, hours_until=-1, count=1):
        now = datetime.now(timezone.utc)
        state = {
            'products': {}, 'apiPaused': True, 'pauseReason': 'HTTP 429',
            'blockedUntil': core.kst_str(now + timedelta(hours=hours_until)),
            'lastError': {'phase': 'request', 'httpStatus': 429, 'exceptionType': 'HTTPError'},
            'recovery': {'failureCount': count, 'pending': True,
                         'manualRequired': False, 'kind': 'rate_limit', 'probeReserved': False},
        }
        metrics.record_request(state, now - timedelta(days=2), 'failed exact query',
                               'individual', '1', 'api_error', set(), set())
        return state

    def report(self):
        return json.loads((core.ROOT / 'data/latest_refresh_run.json').read_text(encoding='utf-8'))

    def test_scheduled_cooldown_makes_no_request(self):
        _, _, state, api = self.fixture.run_collector(
            initial_state=self.paused_state(hours_until=1), event_name='schedule', limit=600)
        api.assert_not_called()
        self.assertTrue(state['apiPaused'])
        self.assertEqual(state['recovery']['failureCount'], 1)
        self.assertEqual(self.report()['requests'], 0)

    def test_legacy_http403_is_not_automatically_retried(self):
        state = {'products': {}, 'apiPaused': True, 'pauseReason': 'HTTP 403',
                 'blockedUntil': core.kst_str(datetime.now(timezone.utc) - timedelta(days=2))}
        _, _, saved, api = self.fixture.run_collector(
            initial_state=state, event_name='schedule', limit=600)
        api.assert_not_called()
        self.assertTrue(saved['apiPaused'])
        self.assertEqual(self.report()['requests'], 0)

    def test_successful_automatic_probe_continues_full_sweep_in_same_run(self):
        now = core.kst_str(datetime.now(timezone.utc))
        deals = [dict(fixtures.offer(), lastCheckedAt=now),
                 dict(fixtures.offer('2', '22'), lastCheckedAt=now)]
        replies = iter([[fixtures.offer(price=9000)], [fixtures.offer('2', '22', price=9400)]])
        code, data, state, api = self.fixture.run_collector(
            response=lambda *args: {'rCode': '0', 'data': {'productData': next(replies)}},
            deals=deals, initial_state=self.paused_state(), event_name='schedule', limit=600)
        self.assertEqual((code, api.call_count), (0, 2))
        self.assertEqual(api.call_args_list[0].args[1]['keyword'], 'failed exact query')
        self.assertEqual({d['productPrice'] for d in data['deals']}, {9000, 9400})
        self.assertFalse(state.get('apiPaused'))
        self.assertFalse(state.get('recovery', {}).get('pending'))
        self.assertEqual(state.get('recovery', {}).get('failureCount', 0), 0)
        self.assertEqual(len(core.load_usage()), 2)
        report = self.report()
        self.assertEqual((report['confirmed'], report['notAttempted'], report['stopReason']),
                         (2, 0, 'queue_complete'))

    def test_failed_auto_probe_is_one_call_and_backoff_increments_once(self):
        started = datetime.now(timezone.utc)
        code, _, state, api = self.fixture.run_collector(
            response={'rCode': '429', 'rMessage': 'Too many requests'},
            initial_state=self.paused_state(count=1), event_name='schedule', limit=600)
        self.assertEqual((code, api.call_count), (1, 1))
        self.assertTrue(state['apiPaused'])
        self.assertEqual(state['recovery']['failureCount'], 2)
        self.assertGreaterEqual(refresh.parse_at(state['blockedUntil']), started + timedelta(hours=48))
        self.assertLess(refresh.parse_at(state['blockedUntil']), started + timedelta(hours=49))
        self.assertEqual(len(core.load_usage()), 1)

    def test_gateway_timeout_persists_short_wait_and_counts_request(self):
        started = datetime.now(timezone.utc)
        error = urllib.error.HTTPError('https://example.invalid', 504, 'Gateway timeout', {}, None)
        code, _, state, api = self.fixture.run_collector(error=error, event_name='schedule', limit=600)
        self.assertEqual((code, api.call_count, len(core.load_usage())), (1, 1, 1))
        self.assertEqual(state['recovery']['kind'], 'transient')
        deadline = refresh.parse_at(state['blockedUntil'])
        self.assertGreaterEqual(deadline, started + timedelta(minutes=15))
        self.assertLess(deadline, datetime.now(timezone.utc) + timedelta(minutes=16))

    def test_manual_full_sweep_probes_only_after_deadline_then_continues(self):
        offers = [fixtures.offer(), fixtures.offer('2', '22')]
        for hours_until, expected_calls in [(1, 0), (-1, 2)]:
            with self.subTest(hours_until=hours_until):
                replies = iter(offers)
                _, _, _, api = self.fixture.run_collector(
                    response=lambda *args: {'rCode': '0', 'data': {'productData': [next(replies)]}},
                    deals=offers, initial_state=self.paused_state(hours_until=hours_until), limit=600,
                    extra_args=['--full-sweep'], event_name='workflow_dispatch')
                self.assertEqual(api.call_count, expected_calls)
                if expected_calls:
                    self.assertEqual(api.call_args_list[0].args[1]['keyword'], 'failed exact query')
                    self.assertEqual(self.report()['stopReason'], 'queue_complete')

    def test_http_retry_after_is_persisted_and_honored_by_collector(self):
        started = datetime.now(timezone.utc)
        header = str(20 * 86400)
        error = urllib.error.HTTPError('https://example.invalid', 429, 'limited',
                                       {'Retry-After': header}, None)
        code, _, state, api = self.fixture.run_collector(error=error, event_name='schedule', limit=600)
        self.assertEqual((code, api.call_count), (1, 1))
        self.assertEqual(state['lastError']['retryAfter'], header)
        self.assertGreaterEqual(refresh.parse_at(state['blockedUntil']), started + timedelta(days=20))
        with patch.object(core, 'api_get') as next_api:
            refresh.main(['--max-requests', '600'])
            next_api.assert_not_called()

    def test_interrupted_probe_reserves_future_deadline_before_network(self):
        started = datetime.now(timezone.utc)
        with self.assertRaises(KeyboardInterrupt):
            self.fixture.run_collector(error=KeyboardInterrupt(), initial_state=self.paused_state(),
                                       event_name='schedule', limit=600)
        state = refresh.load_state()
        self.assertEqual(len(core.load_usage()), 1)
        self.assertTrue(state['recovery']['probeReserved'])
        self.assertEqual(state['recovery']['failureCount'], 2)
        self.assertGreaterEqual(refresh.parse_at(state['blockedUntil']), started + timedelta(hours=48))
        with patch.object(core, 'api_get') as api:
            refresh.main(['--max-requests', '600'])
            api.assert_not_called()

    def test_exhausted_budget_does_not_probe_or_unlock_recovery(self):
        usage = [datetime.now(timezone.utc) - timedelta(hours=1)] * refresh.DAY_CAP
        _, _, state, api = self.fixture.run_collector(
            usage=usage, initial_state=self.paused_state(), event_name='schedule', limit=600)
        api.assert_not_called()
        self.assertTrue(state['apiPaused'])
        self.assertEqual(state['recovery']['failureCount'], 1)
        self.assertEqual(self.report()['stopReason'], 'safe_budget')

    def test_successful_probe_then_collection_error_does_not_reset_backoff(self):
        replies = iter([
            {'rCode': '0', 'data': {'productData': [fixtures.offer(price=9000)]}},
            {'rCode': '429', 'rMessage': 'Too many requests'},
        ])
        code, _, state, api = self.fixture.run_collector(
            response=lambda *args: next(replies), deals=[fixtures.offer(), fixtures.offer('2', '22')],
            initial_state=self.paused_state(count=1), event_name='schedule', limit=600)
        self.assertEqual((code, api.call_count), (1, 2))
        self.assertTrue(state['apiPaused'])
        self.assertGreaterEqual(state['recovery']['failureCount'], 2)
        self.assertGreaterEqual(refresh.parse_at(state['blockedUntil']),
                                datetime.now(timezone.utc) + timedelta(hours=48))

    def test_processing_failure_during_probe_does_not_unlock_or_start_sweep(self):
        with patch.object(refresh, 'apply_result', side_effect=ValueError('bad unit conversion')):
            code, _, state, api = self.fixture.run_collector(
                response={'rCode': '0', 'data': {'productData': [fixtures.offer()]}},
                deals=[fixtures.offer(), fixtures.offer('2', '22')],
                initial_state=self.paused_state(), event_name='schedule', limit=600)
        self.assertEqual((code, api.call_count), (1, 1))
        self.assertTrue(state['apiPaused'])
        self.assertTrue(state['recovery']['pending'])
        self.assertEqual(state['recovery']['failureCount'], 2)
        self.assertEqual(state['lastError']['phase'], 'price_processing')
        self.assertEqual(state['metrics']['requests'][-1]['apiStatus'], 'ok')
        self.assertFalse(self.report().get('recoverySucceeded'))
        self.assertNotIn('recoveryHistory', state)

    def test_manual_probe_remains_one_call(self):
        _, _, _, api = self.fixture.run_collector(
            response={'rCode': '0', 'data': {'productData': [fixtures.offer()]}},
            deals=[fixtures.offer(), fixtures.offer('2', '22')], initial_state=self.paused_state(),
            extra_args=['--probe-paused'], event_name='workflow_dispatch', limit=600)
        self.assertEqual(api.call_count, 1)


if __name__ == '__main__':
    unittest.main()
