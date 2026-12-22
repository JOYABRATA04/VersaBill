"""ASGI entry point. Long-lived change streams never occupy Django worker threads."""
import asyncio
import os
import time

from django.conf import settings
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "VirsaBill.settings")
# Each ASGI request gets its own thread-sensitive context.
os.environ["DJANGO_DB_CONN_MAX_AGE"] = "0"
django_application = get_asgi_application()
http_slots = asyncio.Semaphore(settings.MINTY_WEB_THREADS)

from main import live


async def application(scope, receive, send):
    live.bus.loop = asyncio.get_running_loop()
    if scope["type"] == "lifespan":
        while True:
            event = await receive()
            if event["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif event["type"] == "lifespan.shutdown":
                if live.bus.flush:
                    await live.bus.flush
                if live.bus.reader:
                    live.bus.reader.cancel()
                    await asyncio.gather(live.bus.reader, return_exceptions=True)
                    await live.bus.client.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] == "http" and scope["path"] == live.PATH:
        return await live.events(scope, receive, send)
    if scope["type"] != "http":
        return await django_application(scope, receive, send)
    # Bound short-lived Django threads/DB connections separately from streams.
    # Time out only admission, never cancel an admitted checkout.
    try:
        async with asyncio.timeout(2):
            await http_slots.acquire()
    except TimeoutError:
        await send({"type": "http.response.start", "status": 503, "headers": [
            (b"retry-after", b"2"), (b"cache-control", b"no-store"),
        ]})
        await send({"type": "http.response.body", "body": b""})
        return
    try:
        scope["minty_start"] = time.time_ns() // 1000
        await django_application(scope, receive, send)
    finally:
        http_slots.release()
