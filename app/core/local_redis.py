"""
GTMR Email Service - Local In-Memory Redis Fallback
Used ONLY when REDIS_URL starts with 'memory://' (local SQLite/dev mode without Redis).
Production 'redis://' URLs use redis.asyncio.from_url directly.
"""
import fnmatch
import time
from typing import Any, Dict, List, Optional, Tuple

import redis.asyncio as aioredis


class LocalMemoryRedis:
    """Minimal async Redis-compatible in-memory store for local dev/testing."""

    def __init__(self):
        self._kv: Dict[str, Tuple[str, Optional[float]]] = {}
        self._hashes: Dict[str, Dict[str, str]] = {}
        self._sets: Dict[str, set] = {}
        self._lists: Dict[str, List[str]] = {}
        self._zsets: Dict[str, Dict[str, float]] = {}

    def _evict_if_expired(self, key: str):
        item = self._kv.get(key)
        if item is not None:
            _, exp = item
            if exp is not None and time.monotonic() >= exp:
                self._kv.pop(key, None)

    async def ping(self) -> bool:
        return True

    async def close(self):
        return None

    async def get(self, key: str) -> Optional[str]:
        self._evict_if_expired(key)
        item = self._kv.get(key)
        return item[0] if item is not None else None

    async def set(self, key: str, value: Any, nx: bool = False, ex: Optional[int] = None) -> bool:
        self._evict_if_expired(key)
        if nx and key in self._kv:
            return False
        exp = (time.monotonic() + ex) if ex else None
        self._kv[key] = (str(value), exp)
        return True

    async def setex(self, key: str, seconds: int, value: Any) -> bool:
        return await self.set(key, value, ex=seconds)

    async def exists(self, *keys: str) -> int:
        count = 0
        for k in keys:
            self._evict_if_expired(k)
            if k in self._kv or k in self._hashes or k in self._sets or k in self._lists or k in self._zsets:
                count += 1
        return count

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            for store in (self._kv, self._hashes, self._sets, self._lists, self._zsets):
                if k in store:
                    store.pop(k, None)
                    deleted += 1
        return deleted

    async def expire(self, key: str, seconds: int) -> bool:
        self._evict_if_expired(key)
        if key in self._kv:
            val, _ = self._kv[key]
            self._kv[key] = (val, time.monotonic() + seconds)
            return True
        return False

    async def incr(self, key: str, amount: int = 1) -> int:
        self._evict_if_expired(key)
        cur = int(self._kv[key][0]) if key in self._kv else 0
        exp = self._kv[key][1] if key in self._kv else None
        nxt = cur + amount
        self._kv[key] = (str(nxt), exp)
        return nxt

    async def keys(self, pattern: str = "*") -> List[str]:
        all_keys = set(self._kv.keys()) | set(self._hashes.keys()) | set(self._sets.keys()) | set(self._lists.keys()) | set(self._zsets.keys())
        return [k for k in all_keys if fnmatch.fnmatch(k, pattern)]

    # Hash operations
    async def hget(self, name: str, key: str) -> Optional[str]:
        return self._hashes.get(name, {}).get(key)

    async def hset(self, name: str, key: str, value: Any) -> int:
        bucket = self._hashes.setdefault(name, {})
        is_new = key not in bucket
        bucket[key] = str(value)
        return 1 if is_new else 0

    async def hdel(self, name: str, *keys: str) -> int:
        bucket = self._hashes.get(name, {})
        removed = 0
        for k in keys:
            if k in bucket:
                del bucket[k]
                removed += 1
        return removed

    async def hgetall(self, name: str) -> Dict[str, str]:
        return dict(self._hashes.get(name, {}))

    async def hincrby(self, name: str, key: str, amount: int = 1) -> int:
        bucket = self._hashes.setdefault(name, {})
        cur = int(bucket.get(key, 0))
        nxt = cur + amount
        bucket[key] = str(nxt)
        return nxt

    # Set operations
    async def sadd(self, name: str, *values: str) -> int:
        s = self._sets.setdefault(name, set())
        before = len(s)
        s.update(str(v) for v in values)
        return len(s) - before

    async def srem(self, name: str, *values: str) -> int:
        s = self._sets.get(name, set())
        removed = 0
        for v in values:
            sv = str(v)
            if sv in s:
                s.remove(sv)
                removed += 1
        return removed

    async def scard(self, name: str) -> int:
        return len(self._sets.get(name, set()))

    async def sismember(self, name: str, value: str) -> bool:
        return str(value) in self._sets.get(name, set())

    # List operations
    async def lpush(self, name: str, *values: str) -> int:
        lst = self._lists.setdefault(name, [])
        for v in values:
            lst.insert(0, str(v))
        return len(lst)

    async def ltrim(self, name: str, start: int, end: int) -> bool:
        lst = self._lists.get(name, [])
        if end < 0:
            end = len(lst) + end
        self._lists[name] = lst[start : end + 1]
        return True

    async def lrange(self, name: str, start: int, end: int) -> List[str]:
        lst = self._lists.get(name, [])
        if end < 0:
            end = len(lst) + end
        return lst[start : end + 1]

    # Sorted set operations
    async def zadd(self, name: str, mapping: Dict[str, float]) -> int:
        z = self._zsets.setdefault(name, {})
        added = 0
        for k, score in mapping.items():
            if k not in z:
                added += 1
            z[k] = float(score)
        return added

    async def zpopmin(self, name: str, count: int = 1) -> List[Tuple[str, float]]:
        z = self._zsets.get(name, {})
        items = sorted(z.items(), key=lambda kv: kv[1])[:count]
        for k, _ in items:
            z.pop(k, None)
        return items

    async def zcard(self, name: str) -> int:
        return len(self._zsets.get(name, {}))

    async def zrange(self, name: str, start: int, end: int) -> List[str]:
        z = self._zsets.get(name, {})
        ordered = [k for k, _ in sorted(z.items(), key=lambda kv: kv[1])]
        if end < 0:
            end = len(ordered) + end
        return ordered[start : end + 1]


_MEM_SINGLETON = LocalMemoryRedis()


def create_redis_client(url: str):
    if (url or "").startswith("memory://"):
        return _MEM_SINGLETON
    return aioredis.from_url(url, decode_responses=True)
