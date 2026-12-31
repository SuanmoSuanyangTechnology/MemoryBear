"""跟踪专用的跨进程统计。只在已有异步上报线程访问 Redis，不参与任务判定。"""

from __future__ import annotations

from hashlib import sha256

from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

_WEEK = 7 * 86400
_RESULT_TTL = 30 * 86400

# 模型用量帧与最终响应可能引用同一次计量事件，只累加一次。
_USAGE = """
if redis.call('HSETNX', KEYS[1], ARGV[1], 1) == 0 then return 0 end
for i = 3, #ARGV, 2 do
    redis.call('HINCRBY', KEYS[1], ARGV[i], ARGV[i+1])
end
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""

# 同一轮的重复回执不新建节点。后续确有状态变化时，仅追加子节点。
_CLAIM = """
if redis.call('HSETNX', KEYS[1], ARGV[1], 1) == 0 then return 0 end
local first = redis.call('HSETNX', KEYS[1], 'root', ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return first + 1
"""


class TraceMetrics:
    def __init__(self, settings):
        # 不与业务池争用连接，跟踪故障时快速降级。单个上报线程只需一条连接。
        self.client = Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=1,
            socket_connect_timeout=0.25,
            socket_timeout=0.25,
            retry=Retry(NoBackoff(), 0),
        )
        namespace = f"{settings.langfuse_host}:{settings.kb_langfuse_environment}"
        self.prefix = "kb:lf:v1:" + sha256(namespace.encode()).hexdigest()[:12] + ":"

    def record(self, trace_id: str, kind: str, values: dict) -> int | None:
        key = self.prefix + trace_id
        if kind == "usage":
            counters = {"calls": 1}
            for field in ("input", "output"):
                value = values["usage"].get(field)
                if type(value) is int and 0 <= value < 2**53:
                    counters[field] = value
            if len(counters) == 1:
                counters["unmetered"] = 1
            if values["indexing"]:
                counters.update({"index_" + k: v for k, v in list(counters.items())})
            event = sha256(values["event"].encode()).hexdigest()[:24]
            args = [item for pair in counters.items() for item in pair]
            self.client.eval(_USAGE, 1, key, "event:" + event, _WEEK, *args)
        elif kind == "batch":
            with self.client.pipeline() as pipe:
                pipe.hincrby(key, "batches")
                pipe.hincrby(key, "items", values["count"])
                pipe.expire(key, _WEEK)
                return pipe.execute()[0]
        elif kind == "register":
            fields = {k: v for k, v in values.items() if v}
            if fields:
                with self.client.pipeline() as pipe:
                    pipe.hset(key, mapping=fields)
                    pipe.expire(key, _WEEK)
                    pipe.execute()
        return None

    def read(self, trace_id: str) -> dict:
        names = [
            "operation",
            "file_type",
            "batches",
            "items",
            "calls",
            "input",
            "output",
            "unmetered",
            "index_calls",
            "index_input",
            "index_output",
            "index_unmetered",
        ]
        values = self.client.hmget(self.prefix + trace_id, names)
        return {
            k: v if k in ("operation", "file_type") else int(v)
            for k, v in zip(names, values, strict=True)
            if v is not None
        }

    def claim(self, run_id, signature: str) -> int:
        """返回 0 表示已报过，1 表示后续结论，2 表示首条结论。"""
        return self.client.eval(
            _CLAIM, 1, self.prefix + "result:" + str(run_id), signature, _RESULT_TTL
        )

    def release(self, run_id, signature: str, first: bool) -> None:
        fields = [signature, "root"] if first else [signature]
        self.client.hdel(self.prefix + "result:" + str(run_id), *fields)

    def close(self):
        self.client.close()
