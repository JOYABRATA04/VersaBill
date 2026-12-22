import csv
from functools import lru_cache, wraps
from time import monotonic
from uuid import uuid4
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponseBadRequest, JsonResponse, StreamingHttpResponse
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

MAX_EXPORT_ROWS = 50_000


class AsyncStreamingMiddleware:
    """Prevent Django from materialising sync exports and files under ASGI."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if hasattr(request, "scope") and response.streaming and not response.is_async:
            response.streaming_content = self.chunks(response.streaming_content)
        return response

    @staticmethod
    async def chunks(content):
        # Keep ORM iteration, compression and lease renewal on the request thread.
        iterator = iter(content)

        @sync_to_async
        def read_batch():
            batch = bytearray()
            for chunk in iterator:
                batch.extend(chunk)
                if len(batch) >= 65536:
                    break
            return bytes(batch)

        while data := await read_batch():
            yield data


class CSVBuffer:
    def write(self, row):
        return row


def stream_csv(filename, header, rows):
    writer = csv.writer(CSVBuffer())

    def output():
        yield "\ufeff"
        yield writer.writerow(header)
        for row in rows:
            yield writer.writerow(row)

    response = StreamingHttpResponse(output(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def export_window(first, last, today):
    if not first and not last:
        last = today
    if not first:
        first = last - timedelta(days=30)
    if not last:
        last = min(today, first + timedelta(days=30))
    if first > last or (last - first).days >= 366:
        raise ValueError
    return first, last


def export_limit_response():
    return HttpResponseBadRequest("This export exceeds 50,000 rows. Narrow the filters and try again.")


# Keep both keys in one Redis Cluster slot. The native Redis clock is common to all replicas.
EXPORT_CLAIM = """
local clock = redis.call('TIME')
local now = tonumber(clock[1])
for i = 1, 2 do redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now) end
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) or redis.call('ZCARD', KEYS[2]) > 0 then
    return 0
end
for i = 1, 2 do
    redis.call('ZADD', KEYS[i], now + 120, ARGV[1])
    redis.call('EXPIRE', KEYS[i], 120)
end
return 1
"""


EXPORT_RENEW = """
local now = tonumber(redis.call('TIME')[1])
for i = 1, 2 do
    local expiry = redis.call('ZSCORE', KEYS[i], ARGV[1])
    if not expiry or tonumber(expiry) <= now then return 0 end
end
for i = 1, 2 do
    redis.call('ZADD', KEYS[i], now + 120, ARGV[1])
    redis.call('EXPIRE', KEYS[i], 120)
end
return 1
"""


class ExportStream:
    """Close the lease even when the response is discarded before iteration starts."""

    def __init__(self, original, redis, keys, token, release):
        self.original = original
        self.redis = redis
        self.keys = keys
        self.token = token
        self.release = release
        self.closed = False

    def __iter__(self):
        last_refresh = monotonic()
        try:
            for chunk in self.original:
                if monotonic() - last_refresh >= 30:
                    if not self.redis.eval(EXPORT_RENEW, 2, *self.keys, self.token):
                        raise RuntimeError("Export capacity lease expired.")
                    last_refresh = monotonic()
                yield chunk
        finally:
            self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.release()


@lru_cache(maxsize=2)
def export_redis(url):
    return Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1,
                          retry=Retry(NoBackoff(), 0))


def bounded_csv_export(view):
    """Reserve cross-replica export capacity before computing or streaming rows."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        options = settings.CACHES["default"]
        if (
            request.GET.get("export") != "1"
            or request.workspace_membership.role.code not in ("owner", "admin")
            or options["BACKEND"] != "django.core.cache.backends.redis.RedisCache"
        ):
            return view(request, *args, **kwargs)

        organisation_id = request.workspace_organisation.pk
        root = cache.make_key("{minty-csv}:")
        keys = (root + "all", root + f"org:{organisation_id}")
        token = uuid4().hex
        redis = export_redis(options["LOCATION"])
        try:
            acquired = redis.eval(EXPORT_CLAIM, 2, *keys, token, settings.MINTY_EXPORT_SLOTS)
        except RedisError:
            acquired = False
        if not acquired:
            reply = JsonResponse({"error": "Export capacity is busy. Please retry shortly."}, status=503)
            reply["Retry-After"] = "10"
            return reply

        def release():
            try:
                with redis.pipeline(transaction=False) as batch:
                    for key in keys:
                        batch.zrem(key, token)
                    batch.execute()
            except RedisError:
                # A bounded Redis expiry also covers worker termination.
                pass

        try:
            result = view(request, *args, **kwargs)
        except BaseException:
            release()
            raise
        if not result.streaming:
            release()
            return result

        result.streaming_content = ExportStream(result.streaming_content, redis, keys, token, release)
        return result

    return wrapped
