"""Optional Redis-backed state shared by web-manager replicas."""
from __future__ import annotations

import os
import threading
import time
import json

try:
    import redis
except ImportError:  # pragma: no cover - optional dependency for single-node installs
    redis = None

_client = None
_lock = threading.Lock()
_memory: dict[str, tuple[str, float | None]] = {}


def _redis():
    global _client
    url = os.getenv("DIMENSIGON_REDIS_URL") or os.getenv("REDIS_URL")
    if not url or redis is None:
        return None
    with _lock:
        if _client is None:
            candidate = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1)
            try:
                candidate.ping()
            except redis.RedisError:
                return None
            _client = candidate
    return _client


def set_value(key: str, value: str, ttl: int | None = None) -> None:
    client = _redis()
    if client:
        if ttl:
            client.setex(key, ttl, value)
        else:
            client.set(key, value)
        return
    _memory[key] = (value, time.time() + ttl if ttl else None)


def get_value(key: str) -> str | None:
    client = _redis()
    if client:
        return client.get(key)
    value = _memory.get(key)
    if not value:
        return None
    if value[1] and value[1] <= time.time():
        _memory.pop(key, None)
        return None
    return value[0]


def delete(key: str) -> None:
    client = _redis()
    if client:
        client.delete(key)
    _memory.pop(key, None)


def increment(key: str, ttl: int) -> int:
    client = _redis()
    if client:
        value = client.incr(key)
        if value == 1:
            client.expire(key, ttl)
        return int(value)
    current = int(get_value(key) or 0) + 1
    set_value(key, str(current), ttl)
    return current


def publish(channel: str, payload: dict) -> bool:
    client = _redis()
    if not client:
        return False
    client.publish(channel, json.dumps(payload))
    return True


def subscribe(channel: str, callback) -> threading.Thread | None:
    url = os.getenv("DIMENSIGON_REDIS_URL") or os.getenv("REDIS_URL")
    if not url or redis is None:
        return None

    def run() -> None:
        try:
            client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=1)
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(channel)
            for message in pubsub.listen():
                if message and message.get("type") == "message":
                    try:
                        callback(json.loads(message["data"]))
                    except (TypeError, ValueError):
                        continue
        except Exception:
            return

    thread = threading.Thread(target=run, name="dimensigon-redis-events", daemon=True)
    thread.start()
    return thread
