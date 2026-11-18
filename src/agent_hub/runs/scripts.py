"""Redis Lua scripts for admission, tenant slots, leases and the delayed queue (LLD 03 section 5)."""

from __future__ import annotations

# KEYS[1]=rate key, KEYS[2]=inflight zset ; ARGV: max_per_min, max_inflight, run_id, now_ms
ADMISSION = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], 120) end
if n > tonumber(ARGV[1]) then return {0, 'rate'} end
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then
  redis.call('DECR', KEYS[1]); return {0, 'depth'}
end
redis.call('ZADD', KEYS[2], ARGV[4], ARGV[3])
return {1, 'ok'}
"""

# KEYS[1]=tenant running zset ; ARGV: now_ms, expiry_ms, max_concurrent, run_id
ACQUIRE_SLOT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
if redis.call('ZSCORE', KEYS[1], ARGV[4]) then
  redis.call('ZADD', KEYS[1], ARGV[2], ARGV[4]); return 1
end
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[3]) then
  redis.call('ZADD', KEYS[1], ARGV[2], ARGV[4]); return 1
end
return 0
"""

# KEYS[1]=lease key ; ARGV: worker_id, ttl_s  (compare-and-expire)
REFRESH_LEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

# KEYS[1]=lease key ; ARGV: worker_id  (compare-and-delete)
RELEASE_LEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

# KEYS[1]=delayed zset, KEYS[2]=runs stream ; ARGV: now_ms, limit, maxlen
MOVE_DUE = """
local due = redis.call('ZRANGEBYSCORE', KEYS[1], 0, ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
for _, member in ipairs(due) do
  local msg = cjson.decode(member)
  local fields = {}
  for k, v in pairs(msg) do
    table.insert(fields, k); table.insert(fields, tostring(v))
  end
  redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[3], '*', unpack(fields))
  redis.call('ZREM', KEYS[1], member)
end
return #due
"""
