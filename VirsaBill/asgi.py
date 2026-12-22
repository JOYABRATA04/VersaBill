"""ASGI entry point. Long-lived change streams never occupy Django worker threads."""
import asyncio
import os
import time

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "VirsaBill.settings")
django_application = get_asgi_application()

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
    scope["minty_start"] = time.time_ns() // 1000
    await django_application(scope, receive, send)
