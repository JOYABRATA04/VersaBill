from functools import lru_cache
from time import time

from django.conf import settings
from django.core.cache import cache
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from main.request_limits import client_ip, hash_key, rate_limit


# Keep the original quotas and key format so a deployment preserves active buckets.
CONTACT_LIMITS = """
local function over_limit(key, limit, ttl)
    local count = redis.call('INCR', key)
    if count == 1 then
        redis.call('EXPIRE', key, ttl)
    end
    return count > limit
end
if over_limit(KEYS[1], tonumber(ARGV[1]), tonumber(ARGV[2])) then
    return 1
end
if over_limit(KEYS[2], tonumber(ARGV[3]), tonumber(ARGV[4])) then
    return 1
end
return 0
"""


@lru_cache(maxsize=4)
def contact_redis(url):
    return Redis.from_url(
        url, socket_connect_timeout=1, socket_timeout=1,
        retry=Retry(NoBackoff(), 0),
    )


def contact_rate_limited(request, email):
    ip_key = f"minty:contact:ip:{hash_key(client_ip(request))}"
    email_key = f"minty:contact:email:{hash_key(email.casefold())}"
    ip_period, email_period = 15 * 60, 60 * 60
    backend = settings.CACHES["default"]
    if backend["BACKEND"] != "django.core.cache.backends.redis.RedisCache":
        return rate_limit(ip_key, 12, ip_period) or rate_limit(email_key, 3, email_period)

    # The default Minty production cache uses one Redis URL. Use the same
    # namespace as Django, with both limit checks in one Redis round trip.
    now = int(time())
    return bool(contact_redis(backend["LOCATION"]).eval(
        CONTACT_LIMITS, 2,
        cache.make_key(f"{ip_key}:{now // ip_period}"),
        cache.make_key(f"{email_key}:{now // email_period}"),
        12, 2 * ip_period, 3, 2 * email_period,
    ))
