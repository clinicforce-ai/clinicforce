"""Insurance card inspection retains the worker memory bound after timeout."""
import asyncio
import threading

import pytest

from app.insurance.ecw import ecw_card_packets


def test_cancelled_card_inspection_keeps_exclusive_worker_until_decoder_returns():
    started = threading.Event()
    release = threading.Event()
    second_started = threading.Event()

    def slow_decoder():
        started.set()
        assert release.wait(3)

    def next_decoder():
        second_started.set()
        return "read"

    async def run():
        first = asyncio.create_task(ecw_card_packets.inspect_card_in_worker(slow_decoder))
        try:
            assert await asyncio.to_thread(started.wait, 1)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            second = asyncio.create_task(ecw_card_packets.inspect_card_in_worker(next_decoder))
            assert not await asyncio.to_thread(second_started.wait, 0.05)
            release.set()
            assert await asyncio.wait_for(second, 1) == "read"
        finally:
            release.set()

    asyncio.run(run())
