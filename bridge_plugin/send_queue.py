from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import heapq
import itertools
import logging
import random
import time
from typing import Any, Awaitable, Callable
import uuid

if __package__:
    from .listener_runtime import ManualSendDeferred
else:
    from listener_runtime import ManualSendDeferred


logger = logging.getLogger(__name__)

PRIORITY_HIGH = 0
PRIORITY_NORMAL = 1
PRIORITY_LOW = 2

_SENTENCE_BOUNDARIES = ("。", "！", "？", "!", "?", ".")
_CLOSING_PUNCT = set("”’」』）】]\"')")


class TokenBucket:
    """Thread/task-safe monotonic token bucket rate limiter."""

    def __init__(
        self,
        rate: float,
        capacity: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if rate <= 0:
            raise ValueError("rate 必须大于 0")
        if capacity <= 0:
            raise ValueError("capacity 必须大于 0")
        self.rate = float(rate)
        self.capacity = float(capacity)
        self.clock = clock
        self.tokens = float(capacity)
        self.last_refill = float(clock())

    def _refill(self) -> float:
        now = float(self.clock())
        elapsed = max(0.0, now - self.last_refill)
        if elapsed > 0.0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
            self.last_refill = now
        return self.tokens

    def wait_time(self, cost: float = 1.0) -> float:
        if cost < 0:
            raise ValueError("cost 不能为负数")
        if cost == 0:
            return 0.0
        if cost > self.capacity:
            raise ValueError("cost 不能大于桶容量")
        tokens = self._refill()
        if tokens >= cost:
            return 0.0
        return (cost - tokens) / self.rate

    def consume(self, cost: float = 1.0) -> bool:
        if cost < 0:
            raise ValueError("cost 不能为负数")
        if cost > self.capacity:
            raise ValueError("cost 不能大于桶容量")
        self._refill()
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False


def _find_split_cut(text: str, start: int, end: int) -> int:
    window = text[start:end]

    def valid(cut: int) -> bool:
        if cut <= start or cut > end:
            return False
        if not text[start:cut].strip():
            return False
        # Avoid creating a trailing whitespace-only chunk when possible.
        if text[cut:] and not text[cut:].strip():
            return False
        return True

    para_idx = window.rfind("\n\n")
    if para_idx >= 0 and valid(start + para_idx + 2):
        return start + para_idx + 2

    line_idx = window.rfind("\n")
    if line_idx >= 0 and valid(start + line_idx + 1):
        return start + line_idx + 1

    best_sentence = -1
    for sep in _SENTENCE_BOUNDARIES:
        idx = window.rfind(sep)
        if idx > best_sentence:
            best_sentence = idx
    if best_sentence >= 0:
        cut = start + best_sentence + 1
        while cut < end and text[cut] in _CLOSING_PUNCT:
            cut += 1
        if valid(cut):
            return cut

    best_ws = max(window.rfind(" "), window.rfind("\t"))
    if best_ws >= 0 and valid(start + best_ws + 1):
        return start + best_ws + 1

    return end


def split_message_chunks(text: str, max_chars: int = 1500) -> list[str]:
    """Split text on natural boundaries without emitting whitespace-only chunks."""
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise ValueError("无效的消息正文")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars 必须是正整数")

    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    start = 0
    total = len(text)
    while start < total:
        if not text[start:].strip():
            break
        if total - start <= max_chars:
            tail = text[start:]
            if tail.strip():
                chunks.append(tail)
            break
        end = start + max_chars
        if not text[start:end].strip():
            while start < total and text[start].isspace():
                start += 1
            continue
        cut = _find_split_cut(text, start, end)
        if cut <= start:
            cut = end
        piece = text[start:cut]
        if piece.strip():
            chunks.append(piece)
        start = cut
    if not chunks:
        raise ValueError("无效的消息正文")
    return chunks


@dataclass
class _QueueItem:
    target: str
    chunks: list[str]
    priority: int
    seq: int
    base_request_id: str
    future: asyncio.Future
    chunk_index: int = 0
    results: list[Any] = field(default_factory=list)


class SendQueue:
    """Rate-limited priority send queue with non-blocking per-session deferral."""

    def __init__(
        self,
        sender: Callable[[str, str, str], Awaitable[Any]] | None = None,
        *,
        desktop_control: Any = None,
        global_rate: float = 0.2,
        global_capacity: float = 5.0,
        session_rate: float = 0.1,
        session_capacity: float = 2.0,
        min_delay: float = 1.2,
        max_delay: float = 3.5,
        max_chunk_chars: int = 1500,
        respect_elapsed_gap: bool = False,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> None:
        if sender is None and desktop_control is not None:
            async def _default_sender(req_id: str, target: str, chunk_text: str) -> Any:
                return await desktop_control.send_text(
                    req_id,
                    target,
                    chunk_text,
                    automatic=True,
                    bypass_legacy_listener_check=True,
                )

            sender = _default_sender
        self.sender = sender
        self.desktop_control = desktop_control
        self.clock = clock
        self.sleeper = sleeper
        self.rng = rng
        if min_delay < 0 or max_delay < min_delay:
            raise ValueError("无效的发送延迟范围")
        if isinstance(max_chunk_chars, bool) or not isinstance(max_chunk_chars, int) or max_chunk_chars < 1:
            raise ValueError("max_chunk_chars 必须是正整数")
        self.min_delay = float(min_delay)
        self.max_delay = float(max_delay)
        self.max_chunk_chars = int(max_chunk_chars)
        self.respect_elapsed_gap = bool(respect_elapsed_gap)
        self._last_send_at: float | None = None

        self.global_bucket = TokenBucket(global_rate, global_capacity, clock=clock)
        self.session_rate = float(session_rate)
        self.session_capacity = float(session_capacity)
        self._session_buckets: dict[str, TokenBucket] = {}

        self._seq = itertools.count()
        self._ready_heap: list[tuple[int, int, _QueueItem]] = []
        self._deferred_heap: list[tuple[float, int, int, _QueueItem]] = []
        self._current_item: _QueueItem | None = None
        self._wakeup: asyncio.Event | None = None
        self._worker: asyncio.Task | None = None
        self._stopped = False

    def _get_session_bucket(self, target: str) -> TokenBucket:
        bucket = self._session_buckets.get(target)
        if bucket is None:
            bucket = TokenBucket(self.session_rate, self.session_capacity, clock=self.clock)
            self._session_buckets[target] = bucket
        return bucket

    def _ensure_wakeup(self) -> asyncio.Event:
        if self._wakeup is None:
            self._wakeup = asyncio.Event()
        return self._wakeup

    def start(self) -> None:
        self._stopped = False
        self._ensure_wakeup()
        if self._worker is None or self._worker.done():
            loop = asyncio.get_running_loop()
            self._worker = loop.create_task(self._worker_loop(), name="wechat-send-queue")

    def enqueue(
        self,
        target: str,
        text: str,
        *,
        priority: int = PRIORITY_NORMAL,
        request_id: str | None = None,
    ) -> asyncio.Future:
        if not isinstance(target, str) or not target.strip() or len(target) > 256:
            raise ValueError("目标不能为空")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError("priority 必须是整数")
        chunks = split_message_chunks(text, max_chars=self.max_chunk_chars)
        base_request_id = (
            str(uuid.UUID(request_id)) if request_id is not None else str(uuid.uuid4())
        )
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        seq = next(self._seq)
        item = _QueueItem(
            target=target.strip(),
            chunks=chunks,
            priority=priority,
            seq=seq,
            base_request_id=base_request_id,
            future=future,
        )
        heapq.heappush(self._ready_heap, (priority, seq, item))
        self.start()
        self._ensure_wakeup().set()
        return future

    def _chunk_request_id(self, item: _QueueItem) -> str:
        if len(item.chunks) == 1:
            return item.base_request_id
        return str(uuid.uuid5(uuid.UUID(item.base_request_id), f"chunk:{item.chunk_index}"))

    def _promote_deferred(self) -> None:
        now = float(self.clock())
        while self._deferred_heap and self._deferred_heap[0][0] <= now:
            _, priority, seq, item = heapq.heappop(self._deferred_heap)
            if not item.future.done():
                heapq.heappush(self._ready_heap, (priority, seq, item))

    async def _sleep_or_wake(self, delay: float) -> None:
        if delay <= 0:
            return
        wakeup = self._ensure_wakeup()
        if wakeup.is_set():
            return
        if self.sleeper is asyncio.sleep:
            sleep_task = asyncio.create_task(self.sleeper(delay))
            wake_task = asyncio.create_task(wakeup.wait())
            done, pending = await asyncio.wait(
                {sleep_task, wake_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            return
        await self.sleeper(delay)

    async def _worker_loop(self) -> None:
        wakeup = self._ensure_wakeup()
        while not self._stopped:
            try:
                wakeup.clear()
                self._promote_deferred()

                if not self._ready_heap:
                    if self._deferred_heap:
                        next_ready = self._deferred_heap[0][0]
                        wait_s = max(0.0, next_ready - float(self.clock()))
                        await self._sleep_or_wake(wait_s)
                        continue
                    if self._stopped:
                        break
                    await wakeup.wait()
                    continue

                _, _, item = heapq.heappop(self._ready_heap)
                if item.future.done():
                    continue
                self._current_item = item

                try:
                    await self._process_item(item)
                except asyncio.CancelledError:
                    if not item.future.done():
                        item.future.cancel()
                    raise
                except Exception as exc:
                    logger.warning("SendQueue 发送失败 (%s): %s", item.target, type(exc).__name__)
                    if not item.future.done():
                        # Keep sender frames without exporting this live worker frame:
                        # traceback consumers may clear suspended frames on Python 3.12.
                        item.future.set_exception(exc.with_traceback(exc.__traceback__.tb_next))
                finally:
                    self._current_item = None
            except asyncio.CancelledError:
                break

    async def _process_item(self, item: _QueueItem) -> None:
        if self.sender is None:
            raise RuntimeError("SendQueue 未配置 sender")

        while item.chunk_index < len(item.chunks):
            if item.future.done() or self._stopped:
                return

            session_bucket = self._get_session_bucket(item.target)
            s_wait = session_bucket.wait_time(1.0)
            if s_wait > 0.0:
                ready_at = float(self.clock()) + s_wait
                heapq.heappush(
                    self._deferred_heap,
                    (ready_at, item.priority, item.seq, item),
                )
                return

            g_wait = self.global_bucket.wait_time(1.0)
            if g_wait > 0.0:
                heapq.heappush(self._ready_heap, (item.priority, item.seq, item))
                await self._sleep_or_wake(g_wait)
                return

            raw_delay = float(self.rng(self.min_delay, self.max_delay))
            delay = max(self.min_delay, min(self.max_delay, raw_delay))
            if self.respect_elapsed_gap:
                if self._last_send_at is None:
                    delay = 0.0
                else:
                    elapsed = max(0.0, float(self.clock()) - self._last_send_at)
                    delay = max(0.0, delay - elapsed)
            if delay > 0.0:
                await self.sleeper(delay)

            if item.future.done() or self._stopped:
                return

            if not self.global_bucket.consume(1.0):
                g_wait = max(0.01, self.global_bucket.wait_time(1.0))
                heapq.heappush(self._ready_heap, (item.priority, item.seq, item))
                await self._sleep_or_wake(g_wait)
                return
            if not session_bucket.consume(1.0):
                # Refund global token if session bucket still lacks capacity.
                self.global_bucket.tokens = min(
                    self.global_bucket.capacity,
                    self.global_bucket.tokens + 1.0,
                )
                s_wait = max(0.01, session_bucket.wait_time(1.0))
                ready_at = float(self.clock()) + s_wait
                heapq.heappush(
                    self._deferred_heap,
                    (ready_at, item.priority, item.seq, item),
                )
                return

            chunk_req_id = self._chunk_request_id(item)
            chunk_text = item.chunks[item.chunk_index]
            try:
                result = await self.sender(chunk_req_id, item.target, chunk_text)
            except ManualSendDeferred as exc:
                # This exception is raised before any journal/input/send operation.
                self.global_bucket.tokens = min(self.global_bucket.capacity, self.global_bucket.tokens + 1.0)
                session_bucket.tokens = min(session_bucket.capacity, session_bucket.tokens + 1.0)
                heapq.heappush(self._deferred_heap, (exc.ready_at, item.priority, item.seq, item))
                return
            if self.respect_elapsed_gap:
                self._last_send_at = float(self.clock())
            item.results.append(result)
            item.chunk_index += 1

        if not item.future.done():
            payload = item.results[0] if len(item.results) == 1 else list(item.results)
            item.future.set_result(payload)

    def _cancel_pending_futures(self) -> None:
        if self._current_item is not None and not self._current_item.future.done():
            self._current_item.future.cancel()
        while self._ready_heap:
            _, _, item = heapq.heappop(self._ready_heap)
            if not item.future.done():
                item.future.cancel()
        while self._deferred_heap:
            _, _, _, item = heapq.heappop(self._deferred_heap)
            if not item.future.done():
                item.future.cancel()

    def stop_nowait(self) -> None:
        self._stopped = True
        if self._wakeup is not None:
            self._wakeup.set()
        if self._worker is not None and not self._worker.done():
            self._worker.cancel()
        self._cancel_pending_futures()

    async def stop(self) -> None:
        self._stopped = True
        if self._wakeup is not None:
            self._wakeup.set()
        if self._worker is not None:
            if not self._worker.done():
                self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None
        self._cancel_pending_futures()
