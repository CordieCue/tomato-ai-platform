"""Circuit state and latency shared by every gateway replica through Redis.

closed --(FAILURES within WINDOW)--> open --(cooldown)--> half_open --one probe--> closed or open.
Scripts are atomic, so exactly one caller wins the half-open probe. A failed probe doubles the
cooldown up to a cap. If Redis is unavailable we admit traffic: the breaker protects latency,
and losing it must not cause the outage it exists to prevent.

Two refinements. A provider that sends Retry-After is paused for that long without counting as
broken. When every other provider has failed, one caller at a time may probe an open circuit early.
"""
import os

from redis.exceptions import RedisError

FAILURES = int(os.getenv("TOMATO_BREAKER_FAILURES", "5"))
WINDOW = int(os.getenv("TOMATO_BREAKER_WINDOW_S", "30"))
COOLDOWN = float(os.getenv("TOMATO_BREAKER_COOLDOWN_S", "15"))
MAX_COOLDOWN = float(os.getenv("TOMATO_BREAKER_MAX_COOLDOWN_S", "120"))
PROBE_LEASE = 95
MAX_PAUSE = 60

CLOCK = "local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000); "
ALLOW = CLOCK + """
if redis.call('EXISTS',KEYS[1]..':pause') == 1 then return 'rate_limited' end
local v = redis.call('HMGET',KEYS[1],'open_until','probe_until')
if not v[1] then return 'closed' end
if now < tonumber(v[1]) then return 'open' end
if v[2] and now < tonumber(v[2]) then return 'open' end
redis.call('HSET',KEYS[1],'probe_until',now+tonumber(ARGV[1])*1000)
return 'half_open'
"""
# Claims the probe of an open circuit before its cooldown ends. Still one caller at a time.
CLAIM = CLOCK + """
local lease = redis.call('HGET',KEYS[1],'probe_until')
if lease and now < tonumber(lease) then return 0 end
redis.call('HSET',KEYS[1],'probe_until',now+tonumber(ARGV[1])*1000)
return 1
"""
WAIT = CLOCK + """
local pause = redis.call('PTTL',KEYS[1]..':pause')
local open_until = tonumber(redis.call('HGET',KEYS[1],'open_until') or 0)
return math.max(pause, open_until - now, 0)
"""
FAIL = CLOCK + """
local open_until = redis.call('HGET',KEYS[1],'open_until')
if ARGV[1] == 'half_open' then
  local wait = math.min((tonumber(redis.call('HGET',KEYS[1],'cooldown')) or tonumber(ARGV[4]))*2, tonumber(ARGV[5]))
  redis.call('HSET',KEYS[1],'open_until',now+wait*1000,'cooldown',wait)
  redis.call('HDEL',KEYS[1],'probe_until')
  return 'open'
end
if open_until then return 'open' end
for i = 1, tonumber(ARGV[7]) do redis.call('ZADD',KEYS[2],now,ARGV[6]..':'..i) end
redis.call('ZREMRANGEBYSCORE',KEYS[2],'-inf',now-tonumber(ARGV[3])*1000)
redis.call('EXPIRE',KEYS[2],ARGV[3])
if redis.call('ZCARD',KEYS[2]) >= tonumber(ARGV[2]) then
  redis.call('HSET',KEYS[1],'open_until',now+tonumber(ARGV[4])*1000,'cooldown',ARGV[4])
  redis.call('DEL',KEYS[2])
  return 'open'
end
return 'closed'
"""


class Breaker:
    def __init__(self, redis):
        self.redis = redis

    async def _run(self, default, coroutine):
        try:
            result = await coroutine
            return result.decode() if isinstance(result, bytes) else result
        except (RedisError, OSError, TimeoutError):
            return default

    async def allow(self, name):
        return await self._run("closed", self.redis.eval(ALLOW, 1, "cb:" + name, PROBE_LEASE))

    async def claim(self, name):
        return bool(await self._run(0, self.redis.eval(CLAIM, 1, "cb:" + name, PROBE_LEASE)))

    async def pause(self, name, seconds):
        """Honour Retry-After across every worker, up to a minute."""
        await self._run(None, self.redis.set(f"cb:{name}:pause", 1, px=int(min(seconds, MAX_PAUSE) * 1000) or 1))

    async def wait(self, name):
        """Seconds until this provider will be tried again."""
        return float(await self._run(0, self.redis.eval(WAIT, 1, "cb:" + name))) / 1000

    async def failure(self, name, gate, request_id, weight=1):
        """A timeout weighs 2: it costs callers far more than an error, and arrives too slowly to reach the limit."""
        if gate == "last_resort":  # An early probe must not lengthen the cooldown it skipped.
            await self.abandon(name, gate)
            return "open"
        return await self._run("closed", self.redis.eval(
            FAIL, 2, "cb:" + name, "cb:fails:" + name, gate, FAILURES, WINDOW, COOLDOWN, MAX_COOLDOWN, request_id, weight))

    async def success(self, name, gate, first_token_ms):
        # A late success from before the circuit opened must not close it. Only the probe can.
        if gate in ("half_open", "last_resort"):
            await self._run(None, self.redis.delete("cb:" + name, "cb:fails:" + name))
        previous = await self.latency(name)
        value = first_token_ms if previous is None else 0.7 * previous + 0.3 * first_token_ms
        # Expiry lets a provider that was slow once be measured again.
        await self._run(None, self.redis.set("lat:" + name, value, ex=600))

    async def abandon(self, name, gate):
        """The caller left before the probe finished, so free the probe slot."""
        if gate in ("half_open", "last_resort"):
            await self._run(None, self.redis.hdel("cb:" + name, "probe_until"))

    async def latency(self, name):
        value = await self._run(None, self.redis.get("lat:" + name))
        return float(value) if value else None

    async def state(self, name):
        """Read-only view for dashboards. Never consumes the probe."""
        now_and_until = await self._run(None, self.redis.eval(
            CLOCK + "local u=redis.call('HGET',KEYS[1],'open_until'); if not u then return 'closed' end;"
            "if now < tonumber(u) then return 'open' end; return 'half_open'", 1, "cb:" + name))
        return now_and_until or "unknown"
