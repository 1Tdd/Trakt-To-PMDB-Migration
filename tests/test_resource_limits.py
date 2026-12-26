import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
os.environ['domain'] = 'https://migration.test'
from fastapi.testclient import TestClient
import resource_limits
from resource_limits import RequestLimits, RateBudget, capacity_for, container_memory, visitor_key, MIB
import start
import webserver

def limited(app, **options):
    return RequestLimits(app, admit=lambda scope: scope['owner'], **options)

def upload(headers=(), owner='someone'):
    return {'type': 'http', 'method': 'POST', 'path': '/migrate', 'headers': list(headers), 'owner': owner}

class ResourceLimitTests(unittest.TestCase):
    def test_capacity_scales_with_memory_and_has_upper_bounds(self):
        self.assertEqual(capacity_for(512 * MIB), (64 * MIB, 8))
        self.assertEqual(capacity_for(1024 * MIB), (128 * MIB, 16))
        self.assertEqual(capacity_for(16384 * MIB), (256 * MIB, 32))

    def test_memory_pressure_rejects_declared_and_chunked_requests_before_parsing(self):
        async def run(headers, body):
            called, output = [], []
            async def app(scope, receive, send):
                called.append(True)
            async def receive():
                return {'type': 'http.request', 'body': body}
            async def send(message):
                output.append(message)
            middleware = limited(app)
            with patch('resource_limits.container_memory', return_value=(512 * MIB, 448 * MIB)):
                await middleware(upload(headers), receive, send)
            self.assertEqual(output[0]['status'], 503)
            self.assertFalse(called)
            self.assertEqual(middleware.reserved, 0)
            self.assertEqual(middleware.uploading, set())
        asyncio.run(run([(b'content-length', b'1')], b'x'))
        asyncio.run(run([], b'x'))

    def test_concurrent_uploads_share_memory_reservations(self):
        async def run():
            entered, release = asyncio.Event(), asyncio.Event()
            async def app(scope, receive, send):
                entered.set()
                await release.wait()
            async def receive():
                return {'type': 'http.request', 'body': b'x'}
            messages = []
            async def send(message):
                messages.append(message)
            middleware = limited(app)
            size = [(b'content-length', str(25*MIB).encode())]
            with patch('resource_limits.container_memory', return_value=(512*MIB, 64*MIB)):
                first = asyncio.create_task(middleware(upload(size, 'first'), receive, send))
                await entered.wait()
                await middleware(upload(size, 'second'), receive, send)
                self.assertEqual(messages[0]['status'], 503)
                release.set()
                await first
            self.assertEqual(middleware.reserved, 0)
        asyncio.run(run())

    def test_rate_budget_recovers_after_window(self):
        now = [100]
        budget = RateBudget(limit=2, clock=lambda: now[0])
        self.assertTrue(budget.allow())
        self.assertTrue(budget.allow())
        self.assertFalse(budget.allow())
        now[0] += 60
        self.assertTrue(budget.allow())

    def test_chunked_and_declared_oversize_bodies_do_not_reach_app(self):
        async def run(headers, bodies):
            called, output = [], []
            async def app(scope, receive, send):
                called.append(True)
            async def receive():
                return bodies.pop(0)
            async def send(message):
                output.append(message)
            middleware = limited(app, max_bytes=4)
            await middleware(upload(headers), receive, send)
            self.assertFalse(called)
            self.assertEqual(output[0]['status'], 413)
            self.assertEqual(middleware.uploading, set())
        asyncio.run(run([(b'content-length', b'5')], []))
        asyncio.run(run([], [{'type': 'http.request', 'body': b'123', 'more_body': True},
                            {'type': 'http.request', 'body': b'45'}]))

    def test_valid_body_replays_and_budget_releases_on_app_error(self):
        async def run():
            async def app(scope, receive, send):
                self.assertEqual((await receive())['body'], b'1234')
                raise RuntimeError('fixture')
            async def receive():
                return {'type': 'http.request', 'body': b'1234'}
            middleware = limited(app, max_bytes=4)
            with self.assertRaises(RuntimeError):
                await middleware(upload(), receive, None)
            self.assertEqual(middleware.uploading, set())
        asyncio.run(run())

    def test_simultaneous_uploads_are_bounded(self):
        async def run():
            entered, release = asyncio.Event(), asyncio.Event()
            async def app(scope, receive, send):
                entered.set()
                await release.wait()
            async def receive():
                return {'type': 'http.request', 'body': b''}
            messages = []
            async def send(message):
                messages.append(message)
            middleware = limited(app, max_requests=1)
            first = asyncio.create_task(middleware(upload(owner='first'), receive, send))
            await entered.wait()
            await middleware(upload(owner='second'), receive, send)
            self.assertEqual(messages[0]['status'], 503)
            release.set()
            await first
            self.assertEqual(middleware.uploading, set())
        asyncio.run(run())

    def test_one_account_cannot_take_every_upload_slot(self):
        async def run():
            entered, release, messages = asyncio.Event(), asyncio.Event(), []
            async def app(scope, receive, send):
                if scope['owner'] == 'first':
                    entered.set()
                    await release.wait()
                else:
                    messages.append('second account admitted')
            async def receive():
                return {'type': 'http.request', 'body': b''}
            async def send(message):
                messages.append(message)
            middleware = limited(app)
            first = asyncio.create_task(middleware(upload(owner='first'), receive, send))
            await entered.wait()
            await middleware(upload(owner='first'), receive, send)
            self.assertEqual(messages[0]['status'], 503)
            await middleware(upload(owner='second'), receive, send)
            self.assertEqual(messages[-1], 'second account admitted')
            release.set()
            await first
        asyncio.run(run())

    def test_upload_without_a_session_is_refused_unread(self):
        async def run():
            app, receive, sent = Mock(), Mock(), []
            async def send(message):
                sent.append(message)
            await limited(app)(upload(owner=None), receive, send)
            self.assertEqual(sent[0]['status'], 401)
            app.assert_not_called()
            receive.assert_not_called()
        asyncio.run(run())

    def test_stalled_upload_gives_its_slot_back(self):
        async def run():
            sent = []
            async def receive():
                await asyncio.sleep(60)
            async def send(message):
                sent.append(message)
            middleware = limited(Mock())
            with patch.object(resource_limits, 'UPLOAD_IDLE_SECONDS', 0.01):
                await middleware(upload(), receive, send)
            self.assertEqual(sent[0]['status'], 408)
            self.assertEqual(middleware.uploading, set())
        asyncio.run(run())

    def test_cached_files_do_not_count_as_used_memory(self):
        layouts = {'v2': ('memory.max', 'memory.current', 'memory.stat', 'inactive_file'),
                   'v1': ('memory/memory.limit_in_bytes', 'memory/memory.usage_in_bytes', 'memory/memory.stat', 'total_inactive_file')}
        for name, (limit, used, stat, field) in layouts.items():
            with self.subTest(cgroup=name), tempfile.TemporaryDirectory() as folder:
                Path(folder, limit).parent.mkdir(exist_ok=True)
                Path(folder, limit).write_text(f'{512 * MIB}\n')
                Path(folder, used).write_text(f'{450 * MIB}\n')
                self.assertEqual(container_memory(folder), (512 * MIB, 450 * MIB))
                Path(folder, stat).write_text(f'anon 5\n{field} {300 * MIB}\nactive_file 7\n')
                self.assertEqual(container_memory(folder), (512 * MIB, 150 * MIB))


class VisitorLimitTests(unittest.TestCase):
    HEADERS = {'Origin': 'https://migration.test', 'X-Requested-With': 'TraktMigration', 'Authorization': 'Bearer test-only-key'}

    def setUp(self):
        webserver.auth_budget = RateBudget()
        self.addCleanup(webserver.sessions.clear)

    def sign_in(self, address, valid=True):
        client = TestClient(webserver.app, base_url='https://migration.test', client=(address, 1))
        with patch.object(webserver, 'check_pmdb_token', return_value=valid):
            return client.post('/pmdb/auth', headers=self.HEADERS), client

    def test_failed_attempts_of_one_visitor_do_not_block_others(self):
        codes = [self.sign_in('203.0.113.1', valid=False)[0].status_code for _ in range(25)]
        self.assertEqual(codes, [401] * 20 + [429] * 5)
        self.assertEqual(self.sign_in('203.0.113.2')[0].status_code, 200)

    def test_ceiling_and_period_apply_to_everyone(self):
        now = [0]
        budget = RateBudget(limit=2, ceiling=3, clock=lambda: now[0])
        self.assertEqual([budget.allow(visitor) for visitor in 'aabbc'], [True, True, True, False, False])
        now[0] = 60
        self.assertTrue(budget.allow('c'))
        self.assertEqual(budget.used, {'c': 1})

    def test_ipv6_visitors_are_counted_by_network(self):
        self.assertEqual(visitor_key('2001:db8:1:2::1'), visitor_key('2001:db8:1:2:ffff::9'))
        self.assertNotEqual(visitor_key('2001:db8:1:2::1'), visitor_key('2001:db8:1:3::1'))
        self.assertEqual(visitor_key('::ffff:203.0.113.1'), visitor_key('203.0.113.1'))
        self.assertEqual(visitor_key('testclient'), 'testclient')

    def test_busy_or_full_server_still_allows_sign_in_and_stop(self):
        uploads = next(layer for layer in webserver.app.user_middleware if layer.cls is RequestLimits)
        self.assertIs(uploads.kwargs['admit'], webserver.admit_upload)
        with patch.object(resource_limits, 'container_memory', return_value=(512 * MIB, 511 * MIB)):
            response, client = self.sign_in('203.0.113.1')
            self.assertEqual(response.status_code, 200)
            headers = {name: value for name, value in self.HEADERS.items() if name != 'Authorization'}
            self.assertEqual(client.post('/migrate', headers=headers, json={'trakt_data': {}}).status_code, 503)
            self.assertEqual(client.post('/pmdb/stop-and-disconnect', headers=headers).status_code, 200)
            self.assertEqual(client.post('/migrate', headers=headers, json={'trakt_data': {}}).status_code, 401)

    def test_every_route_that_reads_a_body_is_limited(self):
        reading = {route.path for route in webserver.app.routes if getattr(route, 'body_field', None)}
        self.assertEqual(reading, {'/migrate'})

    def test_only_private_proxies_may_name_the_visitor(self):
        def run(environment):
            with patch.dict(os.environ, {'domain': 'https://migration.test', **environment}), patch.object(start.uvicorn, 'run') as serve:
                start.main()
            return serve.call_args.kwargs['forwarded_allow_ips']
        self.assertEqual(run({'FORWARDED_ALLOW_IPS': '198.51.100.7'}), '198.51.100.7')
        trusted = run({'FORWARDED_ALLOW_IPS': ''})
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
        async def visitor(peer):
            async def app(scope, receive, send):
                self.seen = scope['client'][0]
            headers = [(b'x-forwarded-for', b'192.0.2.66, 203.0.113.9')]  # The first address is a visitor's own claim.
            await ProxyHeadersMiddleware(app, trusted)({'type': 'http', 'scheme': 'http', 'client': (peer, 1), 'headers': headers}, None, None)
            return self.seen
        for proxy in ('127.0.0.1', '172.18.0.1', '10.0.0.5', '192.168.1.2', '::1'):
            self.assertEqual(asyncio.run(visitor(proxy)), '203.0.113.9')
        self.assertEqual(asyncio.run(visitor('198.51.100.7')), '198.51.100.7')


if __name__ == '__main__':
    unittest.main()
