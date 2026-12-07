"""Redis 通用原语：WATCH 事务骨架、ZSET 延迟队列、带令牌的租约锁。

以前这些能力都埋在 redis_client 的任务重试与 worker 租约里：
- 退避重试自己拼 ZSET + WATCH 事务，只服务于 trip:retry 一个键；
- 租约自己拼 SET NX EX / WATCH 比较令牌，只服务于任务锁。

抽出来之后，延迟队列与分布式锁是可以被任何业务复用的原语，
业务语义（任务状态是否允许重试、队列容量、消息投递）留在调用方的
decide 回调里，原语只负责"到期扫描 + 原子领取 + 令牌校验"。

刻意不提供 Pub/Sub 与缓存统一：前者当前没有消费者，后者三套缓存
（plan_cache=SQLite、shared_cache=Redis+L1、road_route=进程 LRU）语义不同，
强行统一只会把各自的失效边界搅在一起。
"""

from __future__ import annotations

import time
from typing import Any, Callable, Iterable, Optional, Sequence

from redis.exceptions import WatchError

# watch_tx 的"未提交"返回值：decide 主动放弃（unwatch），或冲突重试用尽。
ABORTED = object()

# decide(pipe) -> (apply, result) | None
#   apply(pipe)：在 MULTI 之后排队执行的命令序列（只写，不读）
#   result：提交成功后原样返回给调用方
Decide = Callable[[Any], Optional[tuple[Callable[[Any], None], Any]]]


def watch_tx(client, keys: Sequence[str], decide: Decide, *, attempts: int = 8) -> Any:
    """WATCH 事务骨架：先读后写，中间不被人插队。

    decide 在只读阶段判断并返回要执行的写命令；返回 None 表示放弃本次事务。
    冲突（WatchError）自动重试 attempts 次；放弃或重试耗尽返回 ABORTED。
    """
    for _ in range(attempts):
        with client.pipeline() as pipe:
            try:
                pipe.watch(*keys)
                decided = decide(pipe)
                if decided is None:
                    pipe.unwatch()
                    return ABORTED
                apply, result = decided
                pipe.multi()
                apply(pipe)
                pipe.execute()
                return result
            except WatchError:
                continue
    return ABORTED


class DelayQueue:
    """ZSET 延迟队列：score=到期时间戳，member 由调用方决定（通常是 JSON）。"""

    def __init__(self, client, key: str):
        self.client = client
        self.key = key

    def size(self) -> int:
        return int(self.client.zcard(self.key))

    def schedule(
        self,
        member: str,
        due_at: float,
        *,
        replace: Any = None,
        guard: Optional[Callable[[Any], bool]] = None,
        extra_watch: Iterable[str] = (),
        apply: Optional[Callable[[Any], None]] = None,
        attempts: int = 1,
    ) -> bool:
        """写入一条延迟记录；replace 指定的旧成员在同一事务里被替换掉。

        replace 可以是成员字符串，也可以是 pipe -> Optional[str]：后者用于
        "旧成员要现读现删"的场景（同一成员重复入队时只保留最新一条）。
        guard(pipe) 在 WATCH 阶段做只读校验（如"任务必须仍在运行"），
        apply(pipe) 用于把队列写入和业务字段写入放进同一个事务。
        """
        def decide(pipe):
            if guard is not None and not guard(pipe):
                return None
            previous = replace(pipe) if callable(replace) else replace

            def write(p):
                if previous:
                    p.zrem(self.key, previous)
                p.zadd(self.key, {member: due_at})
                if apply is not None:
                    apply(p)

            return write, True

        return watch_tx(self.client, (self.key, *extra_watch), decide, attempts=attempts) is not ABORTED

    def remove(self, member: str) -> bool:
        return bool(self.client.zrem(self.key, member))

    def claim_due(
        self,
        *,
        now: Optional[float] = None,
        decide: Optional[Callable[[Any, str], Optional[tuple[Callable[[Any], None], Any]]]] = None,
        extra_watch: Any = (),
        attempts: int = 1,
    ) -> list[Any]:
        """原子领取所有到期成员，返回每次成功提交的 result。

        decide(pipe, member) 在 WATCH 阶段复核"是否仍到期"并决定动作：
        - 返回 (apply, result)：提交 apply，result 收集进返回值；
        - 返回 None：放弃这一条（unwatch，下一轮再来）。
        extra_watch 可以是键序列，也可以是 member -> 键序列（按成员决定要守哪些键）。
        不传 decide 时默认"到期即移除"，result 为 member 本身。
        """
        now = time.time() if now is None else now
        members = self.client.zrangebyscore(self.key, 0, now)
        claimed: list[Any] = []
        for member in members:
            watched = extra_watch(member) if callable(extra_watch) else extra_watch

            def plan(pipe, member=member):
                score = pipe.zscore(self.key, member)
                if score is None or score > now:
                    return None
                if decide is None:
                    return (lambda p: p.zrem(self.key, member)), member
                return decide(pipe, member)

            result = watch_tx(self.client, (self.key, *watched), plan, attempts=attempts)
            if result is not ABORTED:
                claimed.append(result)
        return claimed


class RedisLock:
    """带令牌的租约锁：SET NX EX 抢锁，续期/释放都必须令牌匹配。"""

    def __init__(self, client, key: str, *, ttl: int = 45):
        self.client = client
        self.key = key
        self.ttl = ttl

    def acquire(self, token: str, *, ttl: Optional[int] = None) -> bool:
        return bool(self.client.set(self.key, token, nx=True, ex=ttl or self.ttl))

    def owns(self, token: str) -> bool:
        return self.client.get(self.key) == token

    def extend(
        self,
        token: str,
        *,
        ttl: Optional[int] = None,
        extra_watch: Iterable[str] = (),
        apply: Optional[Callable[[Any], None]] = None,
    ) -> bool:
        """令牌匹配才续期；apply(pipe) 把心跳带来的业务写入并入同一事务。"""
        def decide(pipe):
            if pipe.get(self.key) != token:
                return None

            def write(p):
                p.expire(self.key, ttl or self.ttl)
                if apply is not None:
                    apply(p)

            return write, True

        return watch_tx(self.client, (self.key, *extra_watch), decide, attempts=1) is not ABORTED

    def release(self, token: str) -> bool:
        """令牌匹配才删除；锁已被别人抢走时返回 False，不误删。"""
        def decide(pipe):
            if pipe.get(self.key) != token:
                return None
            return (lambda p: p.delete(self.key)), True

        return watch_tx(self.client, (self.key,), decide, attempts=1) is not ABORTED
