"""Workspace change hints. Only the normal authorised HTTP views return data."""
import asyncio
import logging
import os
import time
from collections import OrderedDict, defaultdict
from functools import lru_cache

from django.conf import settings
from django.core import signing
from django.core.exceptions import DisallowedHost
from django.core.handlers.asgi import ASGIRequest
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone

from .models import (
    EmailDelivery, HotLeadMaster, KitchenTicketMaster, MemberWelcomeEmail, NotificationMaster,
    OrganisationMaster, PlatformSettingMaster, SubscriptionMaster,
)

log = logging.getLogger(__name__)
CHANNEL = f"{settings.CACHE_NAMESPACE}:minty:live:1"
URL = os.environ.get("MINTY_LIVE_REDIS_URL") or (
    settings.CACHES["default"]["LOCATION"] if not settings.DEBUG else None
)
MAIL_WAKE = f"{settings.CACHE_NAMESPACE}:minty:mail:wake"
LIFETIME = 12 * 3600
PATH = "/main/live/"


def ticket(request, member, outlet, kitchen, inventory, subscription):
    """Bind the allowed topics to this session, never to client-selected IDs."""
    if not getattr(request, "scope", {}).get("minty_start") or not request.session.session_key:
        return ""
    org = member.organisation_id
    topics = {f"notice:{org}:all": "n", f"notice:{org}:{member.user_id}": "n", f"read:{member.pk}": "r"}
    if member.role.code in ("owner", "admin"):
        topics[f"plan:{org}"] = "n"
    if outlet and kitchen:
        topics[f"kot:{org}:{outlet.pk}"] = "k"
        if request.path_info == "/main/kitchen/":
            topics[f"stage:{org}:{outlet.pk}"] = "q"
    if outlet and inventory:
        topics[f"stock:{org}:{outlet.pk}"] = "n"
    expires = min(int(time.time()) + LIFETIME, int(subscription.ends_at.timestamp()),
                  int(request.session.get_expiry_date().timestamp()))
    return signing.dumps([topics, expires], salt="minty.live." + request.session.session_key)


def publish(topic, using=None):
    # A rolled-back sale must never chime. No network calls under row locks.
    transaction.on_commit(lambda: bus.publish(topic), using=using, robust=True)


@receiver(post_save, sender=OrganisationMaster)
@receiver(post_save, sender=HotLeadMaster)
@receiver(post_save, sender=MemberWelcomeEmail)
@receiver(post_save, sender=PlatformSettingMaster)
@receiver(post_save, sender=EmailDelivery)
def wake_mail(sender, instance, using, created, **kwargs):
    # The contact INSERT may use a SQL expression for its switch. The worker
    # always rechecks the committed row and current platform settings.
    if not URL or kwargs.get("raw"):
        return
    if sender is OrganisationMaster and not instance.__dict__.get("pending_welcome_email"):
        return
    if sender is HotLeadMaster and not created:
        return
    if sender is EmailDelivery and (instance.kind != "plan_activation" or instance.state != "pending"):
        return
    publish(MAIL_WAKE, using)


@receiver(post_save, sender=KitchenTicketMaster)
@receiver(post_delete, sender=KitchenTicketMaster)
def kitchen_change(sender, instance, using, **kwargs):
    if kwargs.get("raw"):
        return
    order = instance.order
    # Only arrivals and departures from New affect the bell.
    kind = "kot" if instance.status in ("new", "preparing") else "stage"
    publish(f"{kind}:{order.organisation_id}:{order.outlet_id}", using)


def notice_topic(row):
    return f"notice:{row.organisation_id}:{row.recipient_id or 'all'}"


@receiver(pre_save, sender=NotificationMaster)
def previous_recipient(sender, instance, using, **kwargs):
    if instance.pk and not kwargs.get("raw"):
        old = sender.objects.using(using).only("organisation_id", "recipient_id").filter(pk=instance.pk).first()
        instance._old_topic = notice_topic(old) if old else None


@receiver(post_save, sender=NotificationMaster)
@receiver(post_delete, sender=NotificationMaster)
def notice_change(sender, instance, using, **kwargs):
    if not kwargs.get("raw"):
        old = instance.__dict__.pop("_old_topic", None)
        if old and old != notice_topic(instance):
            publish(old, using)
        publish(notice_topic(instance), using)


@receiver(post_save, sender=SubscriptionMaster)
def plan_change(sender, instance, using, **kwargs):
    if not kwargs.get("raw") and instance.starts_at <= timezone.now():
        publish(f"plan:{instance.organisation_id}", using)


@lru_cache(maxsize=1)
def publisher():
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
    return Redis.from_url(URL, socket_connect_timeout=.5, socket_timeout=.5, retry=Retry(NoBackoff(), 0))


def send_changes(topics):
    stamp = time.time_ns() // 1000
    with publisher().pipeline(transaction=False) as pipe:
        for topic in topics:
            if topic == MAIL_WAKE:
                # One coalesced, expiring hint. Never put addresses or jobs in Redis.
                pipe.lpush(MAIL_WAKE, "1")
                pipe.ltrim(MAIL_WAKE, 0, 0)
                pipe.expire(MAIL_WAKE, 300)
                continue
            pipe.set(f"{CHANNEL}:{topic}", stamp, ex=LIFETIME)
            pipe.publish(CHANNEL, f"{stamp} {topic}")
        pipe.execute()


class Bus:
    """One Redis subscriber per ASGI worker, including for multiple organisations."""
    def __init__(self):
        self.listeners = defaultdict(set)
        self.recent = OrderedDict()
        self.loop = self.reader = self.client = self.flush = None
        self.pending = set()
        self.sessions = defaultdict(int)

    def publish(self, topic):
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.enqueue, topic)
        elif URL:
            # Management commands and WSGI writers have no ASGI event loop.
            send_changes([topic])

    def enqueue(self, topic):
        if not URL:
            stamp = time.time_ns() // 1000
            self.recent[topic] = stamp
            self.recent.move_to_end(topic)
            if len(self.recent) > 4096:
                self.recent.popitem(last=False)
            self.deliver(topic, stamp)
            return
        self.pending.add(topic)
        if not self.flush or self.flush.done():
            self.flush = asyncio.create_task(self.write())

    async def write(self):
        while self.pending:
            await asyncio.sleep(.025)
            topics, self.pending = self.pending, set()
            try:
                await asyncio.to_thread(send_changes, topics)
            except Exception:
                log.warning("Live update delivery failed", exc_info=True)

    def deliver(self, topic, stamp):
        for queue in self.listeners.get(topic, ()):
            if queue.full():
                # Slow readers reconnect against the latest revisions.
                queue.get_nowait()
                queue.put_nowait(None)
            else:
                queue.put_nowait((topic, stamp))

    async def listen(self, ready):
        try:
            async with self.client.pubsub() as subscription:
                # A stalled Redis handshake must not strand every later reconnect.
                async with asyncio.timeout(4):
                    await subscription.subscribe(CHANNEL)
                    ack = await subscription.get_message(ignore_subscribe_messages=False, timeout=None)
                    if not ack or ack["type"] != "subscribe":
                        raise ConnectionError("Live subscription unavailable")
                    ready.set_result(True)
                async for row in subscription.listen():
                    if row["type"] == "message":
                        stamp, topic = row["data"].split(" ", 1)
                        self.deliver(topic, int(stamp))
        except Exception:
            log.warning("Live update subscription interrupted", exc_info=True)
        finally:
            if not ready.done():
                ready.set_result(False)
            # Reconnect with a version check, without querying workspace tables.
            for queues in self.listeners.values():
                for queue in queues:
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(None)

    async def versions(self, topics):
        if not URL:
            return [self.recent.get(key) for key in topics]
        if self.reader is None or self.reader.done():
            import redis.asyncio as redis
            if not self.client:
                self.client = redis.Redis.from_url(URL, decode_responses=True, socket_connect_timeout=2)
            self.ready = asyncio.get_running_loop().create_future()
            self.reader = asyncio.create_task(self.listen(self.ready))
        if not await asyncio.shield(self.ready):
            raise ConnectionError("Live subscription unavailable")
        return await self.client.mget([f"{CHANNEL}:{key}" for key in topics])


bus = Bus()


async def stream(send, topics, expires):
    queue = asyncio.Queue(maxsize=64)
    for key in topics:
        bus.listeners[key].add(queue)
    try:
        try:
            async with asyncio.timeout(5):
                versions = await bus.versions(topics)
        except Exception:
            await send({"type": "http.response.start", "status": 503, "headers": [(b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": b""})
            return
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/event-stream"), (b"cache-control", b"private, no-store, no-transform"),
            (b"x-accel-buffering", b"no"), (b"x-content-type-options", b"nosniff"),
        ]})
        # Register before reading versions to close the subscribe/snapshot race.
        latest = {}
        changes = list(zip(topics, versions))
        while expires > time.time():
            lines = []
            for key, stamp in changes:
                if stamp and int(stamp) > latest.get(key, 0):
                    latest[key] = int(stamp)
                    lines.append(f"data: {topics[key]} {stamp}\n\n")
            # A transport comment keeps proxies alive. It runs no view or DB query.
            await send({"type": "http.response.body", "body": ("".join(lines) or ": connected\n\n").encode(),
                        "more_body": True})
            try:
                change = await asyncio.wait_for(queue.get(), timeout=min(25, max(0, expires - time.time())))
            except TimeoutError:
                changes = []
                continue
            if change is None:
                break
            changes = [change]
        await send({"type": "http.response.body", "body": b""})
    finally:
        for key in topics:
            bus.listeners[key].discard(queue)
            if not bus.listeners[key]:
                del bus.listeners[key]


async def events(scope, receive, send):
    request = ASGIRequest(scope, None)
    key = request.COOKIES.get(settings.SESSION_COOKIE_NAME)
    try:
        request.get_host()
        if (request.method != "GET" or not key or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                or (settings.SESSION_COOKIE_SECURE and not request.is_secure())):
            raise signing.BadSignature()
        topics, expires = signing.loads(request.headers.get("X-Minty-Live", ""), salt="minty.live." + key, max_age=LIFETIME)
        if expires <= time.time():
            raise signing.BadSignature()
    except (signing.BadSignature, DisallowedHost):
        await send({"type": "http.response.start", "status": 403, "headers": []})
        await send({"type": "http.response.body", "body": b""})
        return

    async def disconnected():
        while (await receive())["type"] != "http.disconnect":
            pass

    # One page needs one stream. Bound per-session resource use on this worker.
    if bus.sessions[key] >= 6:
        await send({"type": "http.response.start", "status": 429, "headers": [
            (b"cache-control", b"no-store"), (b"retry-after", b"10"),
        ]})
        await send({"type": "http.response.body", "body": b""})
        return
    bus.sessions[key] += 1
    tasks = [asyncio.create_task(disconnected()), asyncio.create_task(stream(send, topics, expires))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        bus.sessions[key] -= 1
        if not bus.sessions[key]:
            del bus.sessions[key]
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        if isinstance(results[1], Exception) and not isinstance(results[1], OSError):
            log.warning("Workspace stream interrupted: %s", type(results[1]).__name__)
