"""Loopback staging ingress with bounded, priority-aware admission."""
import asyncio
import json
import os
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time_ns
from uuid import uuid4

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, TCPConnector, web

ID = re.compile(r'[a-f0-9]{32}')
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade', 'proxy-connection'}
UNTRUSTED_REQUEST = {'x-request-id', 'x-versabill-ingress-ns', 'x-forwarded-proto',
                     'x-forwarded-for', 'x-forwarded-host', 'forwarded', 'x-versabill-admission'}
PRIORITY = ('checkout', 'pos', 'web', 'export')
ACTIVE_LIMITS = {'checkout': 24, 'pos': 21, 'web': 12, 'export': 2}
WAIT_LIMITS = {'checkout': 48, 'pos': 80, 'web': 32, 'export': 4}
WAIT_SECONDS = {'checkout': .8, 'pos': .65, 'web': .55, 'export': .25}
LONG_WAIT_LIMITS = {'checkout': 96, 'pos': 320, 'web': 96, 'export': 4}
LONG_WAIT_SECONDS = {'checkout': 2.5, 'pos': 5.0, 'web': 5.0, 'export': .25}
EXPORT_PATHS = {'/main/reports/', '/main/invoices/', '/main/payments/'}


@dataclass
class Node:
    url: str
    slots: int
    ready: bool = False
    active: int = 0
    missed_probes: int = 0


def work_class(request, isolate_exports):
    if request.path in {'/main/pos/checkout/', '/main/pos/checkout/status/'}:
        return 'checkout'
    if request.path.startswith('/main/pos/'):
        return 'pos'
    if isolate_exports and request.path in EXPORT_PATHS and request.query.get('export') == '1':
        return 'export'
    return 'web'


class Admission:
    def __init__(self, nodes, drain_file, queue_profile):
        self.nodes = nodes
        self.drain_file = drain_file
        if queue_profile == 'balanced':
            self.wait_limits, self.wait_seconds = LONG_WAIT_LIMITS, LONG_WAIT_SECONDS
        else:
            self.wait_limits, self.wait_seconds = WAIT_LIMITS, WAIT_SECONDS
        self.slots = sum(node.slots for node in nodes)
        self.active = dict.fromkeys(PRIORITY, 0)
        self.queues = {name: deque() for name in PRIORITY}
        self.next_node = 0

    @property
    def draining(self):
        return self.drain_file is not None and self.drain_file.exists()

    def _choose(self, category):
        active = sum(self.active.values())
        if active >= self.slots or self.active[category] >= ACTIVE_LIMITS[category]:
            return None
        # Keep eight slots available for checkout/status across the app pool.
        if category != 'checkout' and active - self.active['checkout'] >= max(1, self.slots - 8):
            return None
        for offset in range(len(self.nodes)):
            index = (self.next_node + offset) % len(self.nodes)
            node = self.nodes[index]
            reserve = min(4, node.slots // 4) if category != 'checkout' else 0
            if node.ready and node.active < node.slots - reserve:
                self.next_node = (index + 1) % len(self.nodes)
                node.active += 1
                self.active[category] += 1
                return node
        return None

    def dispatch(self):
        if self.draining or not any(node.ready for node in self.nodes):
            reason = 'draining' if self.draining else 'unready'
            for queue in self.queues.values():
                while queue:
                    queue.popleft().set_result(reason)
            return
        for category in PRIORITY:
            queue = self.queues[category]
            while queue:
                node = self._choose(category)
                if node is None:
                    break
                queue.popleft().set_result(node)

    async def acquire(self, category):
        if self.draining:
            return 'draining'
        if not any(node.ready for node in self.nodes):
            return 'unready'
        self.dispatch()
        node = self._choose(category)
        if node:
            return node
        queue = self.queues[category]
        if len(queue) >= self.wait_limits[category]:
            return 'queue_full'
        ticket = asyncio.get_running_loop().create_future()
        queue.append(ticket)
        try:
            return await asyncio.wait_for(asyncio.shield(ticket), self.wait_seconds[category])
        except TimeoutError:
            if ticket.done():
                return ticket.result()
            queue.remove(ticket)
            return 'queue_timeout'
        except asyncio.CancelledError:
            if not ticket.done():
                queue.remove(ticket)
            elif isinstance(ticket.result(), Node):
                self.release(category, ticket.result())
            raise

    def release(self, category, node):
        node.active -= 1
        self.active[category] -= 1
        self.dispatch()


def strip_headers(headers, additional=()):
    connection_names = {part.strip().lower() for value in headers.getall('Connection', ())
                        for part in value.split(',')}
    blocked = HOP | connection_names | set(additional)
    return [(name, value) for name, value in headers.items() if name.lower() not in blocked]


def busy(request_id, reason):
    return web.json_response(
        {'ok': False, 'error': 'Service is busy. Retry the same request shortly.', 'admission': reason},
        status=503,
        headers={'Retry-After': '1', 'X-Request-ID': request_id,
                 'X-VersaBill-Admission': reason, 'Cache-Control': 'no-store'},
    )


def make_app(nodes, drain_file=None, isolate_exports=False, queue_profile='short'):
    admission = Admission(nodes, drain_file, queue_profile)

    async def health(request):
        if request.path == '/healthz/':
            return web.json_response({'ok': True}, headers={'Cache-Control': 'no-store'})
        draining = admission.draining
        ok = not draining and any(node.ready for node in nodes)
        return web.json_response(
            {'ok': ok, 'draining': draining, 'active': sum(admission.active.values())},
            status=200 if ok else 503, headers={'Cache-Control': 'no-store'},
        )

    async def monitor(session):
        async def ping(node):
            # Keep at most one readiness probe active per node.
            try:
                async with session.get(node.url + '/readyz/', allow_redirects=False,
                                       timeout=ClientTimeout(total=.65)) as response:
                    await response.read()
                    healthy = response.status == 200
            except (ClientError, TimeoutError):
                healthy = False
            node.missed_probes = 0 if healthy else node.missed_probes + 1
            if healthy or node.missed_probes >= 2:
                node.ready = healthy
        while True:
            await asyncio.gather(*(ping(node) for node in nodes))
            admission.dispatch()
            await asyncio.sleep(.5)

    async def proxy(request):
        started_ns, started = time_ns(), monotonic()
        incoming = request.headers.get('X-Request-ID', '')
        request_id = incoming if ID.fullmatch(incoming) else uuid4().hex
        category = work_class(request, isolate_exports)
        node = await admission.acquire(category)
        waited = round((monotonic() - started) * 1000, 1)
        queued = sum(len(queue) for queue in admission.queues.values())
        active = sum(admission.active.values())
        state = node if isinstance(node, str) else 'admitted'
        status = 503
        downstream = None
        try:
            if isinstance(node, str):
                return busy(request_id, node)
            headers = strip_headers(request.headers, UNTRUSTED_REQUEST)
            headers.extend([('X-Request-ID', request_id), ('X-VersaBill-Ingress-Ns', str(started_ns))])
            # Events after upload or forwarding can leave a write outcome uncertain.
            # The ingress never repeats an upstream write.
            async with asyncio.timeout(2):
                body = await request.read() if request.can_read_body else None
            async with request.app['upstream'].request(
                request.method, node.url + request.rel_url.raw_path_qs,
                headers=headers, data=body, allow_redirects=False,
            ) as response:
                status = response.status
                forwarded = strip_headers(response.headers, {'x-request-id','x-versabill-admission'})
                forwarded.append(('X-Request-ID', request_id))
                downstream = web.StreamResponse(status=status, headers=forwarded)
                disconnected = False
                try:
                    await downstream.prepare(request)
                except ConnectionError:
                    disconnected = True
                async for chunk in response.content.iter_chunked(65536):
                    if not disconnected:
                        try:
                            await downstream.write(chunk)
                        except ConnectionError:
                            disconnected = True
                if not disconnected:
                    await downstream.write_eof()
                return downstream
        except web.HTTPException as error:
            status = error.status
            error.headers['X-Request-ID'] = request_id
            raise
        except (ClientError, TimeoutError, OSError):
            if downstream is not None and downstream.prepared:
                state = 'interrupted'
                downstream.force_close()
                if request.transport:
                    request.transport.close()
                return downstream
            status = 504
            state = 'upstream_uncertain'
            return web.json_response(
                {'ok': False, 'error': 'Response unavailable. Check the original request before retrying.'},
                status=status, headers={'X-Request-ID': request_id, 'Cache-Control': 'no-store'})
        finally:
            if isinstance(node, Node):
                admission.release(category, node)
            print(json.dumps({'id': request_id, 'class': category, 'state': state,
                              'status': status, 'wait_ms': waited,
                              'elapsed_ms': round((monotonic() - started) * 1000, 1),
                              'active': active, 'queued': queued,
                              'upstream': node.url if isinstance(node, Node) else None}), flush=True)

    async def upstream(app):
        async with ClientSession(auto_decompress=False, cookie_jar=DummyCookieJar(),
            connector=TCPConnector(limit=sum(node.slots for node in nodes) + len(nodes)),
            timeout=ClientTimeout(total=28, sock_connect=1.0)) as session:
            app['upstream'] = session
            monitor_task = asyncio.create_task(monitor(session))
            try:
                yield
            finally:
                monitor_task.cancel()
                await asyncio.gather(monitor_task, return_exceptions=True)

    app = web.Application(client_max_size=8*1024*1024, handler_args={'auto_decompress': False})
    app.cleanup_ctx.append(upstream)
    app.router.add_get('/healthz/', health)
    app.router.add_get('/readyz/', health)
    app.router.add_route('*','/{path:.*}',proxy)
    return app


if __name__ == '__main__':
    # Deliberately loopback-only. Put existing staging TLS/auth boundary before it.
    upstreams = os.environ.get('VB_UPSTREAMS','http://127.0.0.1:18782=30')
    nodes = []
    for entry in upstreams.split(','):
        url, slots = entry.rsplit('=', 1)
        if not re.fullmatch(r'http://127\.0\.0\.1:[1-9][0-9]{0,4}', url) or int(slots) < 1:
            raise ValueError('Use loopback HTTP origins and positive slot budgets.')
        nodes.append(Node(url, int(slots)))
    drain = os.environ.get('VB_DRAIN_FILE')
    profile = os.environ.get('VB_QUEUE_PROFILE', 'short')
    if profile not in {'short', 'balanced'}:
        raise ValueError('VB_QUEUE_PROFILE must be short or balanced.')
    app = make_app(nodes, Path(drain) if drain else None, os.environ.get('VB_ISOLATE_EXPORTS') == '1', profile)
    web.run_app(app, host='127.0.0.1', port=18783, backlog=1024, shutdown_timeout=30, access_log=None, print=None)
