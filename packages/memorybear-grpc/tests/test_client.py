"""Unit tests for ChannelPool shutdown resilience."""

from __future__ import annotations

import asyncio

import grpc
import pytest

from memorybear_grpc.client import ChannelPool


class _FakeChannel:
    def __init__(
        self,
        *,
        error: BaseException | None = None,
        hang_first: bool = False,
    ) -> None:
        self._error = error
        self._hang_first = hang_first
        self.close_started = asyncio.Event()
        self._never = asyncio.Event()
        self.grace_args: list[float | None] = []
        self.close_count = 0
        self.closed = False

    async def close(self, grace: float | None = None) -> None:
        self.close_count += 1
        self.grace_args.append(grace)
        self.close_started.set()
        if self._hang_first and self.close_count == 1:
            await self._never.wait()
        if self._error is not None:
            raise self._error
        await asyncio.sleep(0)
        self.closed = True


def _make_pool() -> ChannelPool:
    return ChannelPool(
        max_message_bytes=1024,
        keepalive_time_ms=1000,
        keepalive_timeout_ms=1000,
    )


@pytest.mark.asyncio
async def test_channel_pool_aclose_cancellation_closes_remaining_and_keeps_unclosed(
    monkeypatch,
) -> None:
    """Cancelling one channel close still closes remaining channels and keeps unclosed ones."""
    ch_a = _FakeChannel(hang_first=True)
    ch_b = _FakeChannel()
    channels_by_target = {"svc-a:9090": ch_a, "svc-b:9090": ch_b}

    monkeypatch.setattr(
        grpc.aio,
        "insecure_channel",
        lambda target, options=None: channels_by_target[target],
    )

    pool = _make_pool()
    assert await pool.channel("svc-a:9090") is ch_a
    assert await pool.channel("svc-b:9090") is ch_b

    task = asyncio.create_task(pool.aclose(grace_s=5.0))
    await ch_a.close_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert ch_a.closed is False
    assert ch_a.grace_args == [5.0]
    assert ch_b.closed is True
    assert ch_b.close_count == 1
    assert ch_b.grace_args == [None]
    assert "svc-a:9090" in pool._channels
    assert "svc-b:9090" not in pool._channels

    with pytest.raises(RuntimeError, match="closed"):
        await pool.channel("svc-a:9090")

    await pool.aclose(grace_s=1.0)
    assert ch_a.closed is True
    assert ch_a.close_count == 2
    assert ch_b.close_count == 1
    assert pool._channels == {}


@pytest.mark.asyncio
async def test_channel_pool_aclose_preserves_cancellation_over_earlier_error(
    monkeypatch,
) -> None:
    """CancelledError must take precedence over an earlier ordinary channel close error."""
    ch_1 = _FakeChannel(error=RuntimeError("ch1 close failed"))
    ch_2 = _FakeChannel(hang_first=True)
    ch_3 = _FakeChannel()
    channels_by_target = {
        "svc-1:9090": ch_1,
        "svc-2:9090": ch_2,
        "svc-3:9090": ch_3,
    }

    monkeypatch.setattr(
        grpc.aio,
        "insecure_channel",
        lambda target, options=None: channels_by_target[target],
    )

    pool = _make_pool()
    for target in channels_by_target:
        await pool.channel(target)

    task = asyncio.create_task(pool.aclose(grace_s=5.0))
    await ch_2.close_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert ch_1.close_count == 1
    assert ch_2.close_count == 1
    assert ch_3.closed is True
    assert ch_3.grace_args == [None]
    assert set(pool._channels) == {"svc-1:9090", "svc-2:9090"}


@pytest.mark.asyncio
async def test_channel_pool_aclose_ordinary_error_closes_remaining_and_reraises(
    monkeypatch,
) -> None:
    """An ordinary error closing the first channel still closes remaining channels and re-raises."""
    ch_1 = _FakeChannel(error=RuntimeError("ch1 boom"))
    ch_2 = _FakeChannel()
    channels_by_target = {"svc-1:9090": ch_1, "svc-2:9090": ch_2}

    monkeypatch.setattr(
        grpc.aio,
        "insecure_channel",
        lambda target, options=None: channels_by_target[target],
    )

    pool = _make_pool()
    for target in channels_by_target:
        await pool.channel(target)

    with pytest.raises(RuntimeError, match="ch1 boom"):
        await pool.aclose(grace_s=5.0)

    assert ch_1.closed is False
    assert ch_2.closed is True
    assert ch_2.grace_args == [5.0]
    assert list(pool._channels) == ["svc-1:9090"]
