"""iter_build and aiter_build."""

import asyncio
import concurrent.futures
import contextlib
import itertools
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from flagpole import ERRORS_KEY, Builder


class Boom(Exception):
    pass


def counting(items, pulled):
    """Yield from `items`, recording each item as it is pulled."""
    for item in items:
        pulled.append(item)
        yield item


@pytest.fixture
def doubler():
    b = Builder()

    @b.field
    def doubled(n):
        return n * 2

    return b


class Tracker:
    """Records how many fields run at once."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = 0
        self.peak = 0

    def __enter__(self):
        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)

    def __exit__(self, *exc):
        with self.lock:
            self.running -= 1


# --- iter_build -------------------------------------------------------------------


def test_yields_item_and_result_pairs(doubler):
    items = [{"n": i} for i in range(5)]
    pairs = list(doubler.iter_build(items))
    assert sorted(result["doubled"] for _, result in pairs) == [0, 2, 4, 6, 8]
    for item, result in pairs:
        assert any(item is original for original in items)  # the caller's mapping
        assert result == {"doubled": item["n"] * 2}


def test_items_are_consumed_lazily(doubler):
    pulled = []
    results = doubler.iter_build(
        counting(({"n": i} for i in range(100)), pulled), window=2
    )
    assert pulled == []  # nothing happens until iteration starts
    next(results)
    assert 1 <= len(pulled) <= 2  # never more than `window` ahead
    assert len(list(results)) == 99
    assert len(pulled) == 100


def test_window_bounds_items_in_progress():
    b = Builder()
    tracker = Tracker()

    @b.field
    def work(n):
        with tracker:
            time.sleep(0.005)
        return n

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(
            b.iter_build(({"n": i} for i in range(30)), executor=pool, window=3)
        )
    assert len(results) == 30
    assert 1 < tracker.peak <= 3


def test_results_arrive_in_completion_order():
    b = Builder()

    @b.field
    def work(delay):
        time.sleep(delay)
        return delay

    with ThreadPoolExecutor(max_workers=2) as pool:
        order = [
            result["work"]
            for _, result in b.iter_build(
                [{"delay": 0.2}, {"delay": 0.0}], executor=pool
            )
        ]
    assert order == [0.0, 0.2]


def test_infinite_items_and_early_exit_cancels_queued_work():
    b = Builder()
    started = []

    @b.field
    def work(n):
        started.append(n)
        time.sleep(0.02)
        return n

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = b.iter_build(
            ({"n": n} for n in itertools.count()), executor=pool, window=20
        )
        first = next(results)
        results.close()  # what `break` does once the generator is released
        count_at_close = len(started)
        time.sleep(0.1)
    assert first[1]["work"] in started
    assert len(started) == count_at_close  # nothing new started after closing
    assert count_at_close < 20  # queued items were cancelled, not run


def test_record_mode_reports_errors_per_item():
    b = Builder()

    @b.field
    def check(n):
        if n % 2:
            raise Boom(n)
        return n

    results = dict(
        (item["n"], result)
        for item, result in b.iter_build(
            [{"n": i} for i in range(4)], on_error="record"
        )
    )
    assert results[0] == {"check": 0}
    assert isinstance(results[1][ERRORS_KEY]["check"], Boom)
    assert results[2] == {"check": 2}


def test_raise_mode_stops_iteration_and_pulling():
    b = Builder()

    @b.field
    def check(n):
        if n == 1:
            raise Boom()
        return n

    pulled = []
    results = b.iter_build(counting(({"n": i} for i in range(100)), pulled), window=1)
    assert next(results)[1] == {"check": 0}
    with pytest.raises(Boom):
        next(results)
    assert len(pulled) == 2


def test_arguments_validated_before_iteration(doubler):
    with pytest.raises(ValueError, match="on_error"):
        doubler.iter_build([], on_error="nope")
    with pytest.raises(KeyError, match="unknown field"):
        doubler.iter_build([], only="nope")
    with pytest.raises(TypeError, match="iterable of mappings"):
        doubler.iter_build({"n": 1})
    with pytest.raises(ValueError, match="window must be a positive integer or None"):
        doubler.iter_build([], window=0)
    with pytest.raises(TypeError, match="window must be a positive integer or None"):
        doubler.iter_build([], window="10")


def test_per_item_problems_raise_when_reached(doubler):
    results = doubler.iter_build([{"n": 1}, {}, {"n": 3}], window=1)
    assert next(results)[1] == {"doubled": 2}
    with pytest.raises(TypeError, match="requires 'n'"):
        next(results)


def test_non_mapping_item_rejected(doubler):
    with pytest.raises(TypeError, match="each item must be a mapping"):
        list(doubler.iter_build([1]))


def test_sync_iter_build_rejects_async_fields():
    b = Builder()

    @b.field
    async def remote():
        pass

    with pytest.raises(TypeError, match="aiter_build"):
        b.iter_build([{}])


def test_empty_items_and_unbounded_window(doubler):
    assert list(doubler.iter_build([])) == []
    assert len(list(doubler.iter_build([{"n": i} for i in range(5)], window=None))) == 5


class SlowFirstExecutor:
    """Item n == 0 runs on a thread pool; every other item completes inside submit()."""

    def __init__(self, pool):
        self.pool = pool

    def submit(self, fn, /, **kwargs):
        if kwargs["n"] == 0:
            return self.pool.submit(fn, **kwargs)
        future = concurrent.futures.Future()
        future.set_result(fn(**kwargs))
        return future


def test_completed_pending_work_is_not_starved_by_instant_results():
    # Every item after the first completes instantly, forever.  The first
    # item's result must still be collected once its future finishes.
    b = Builder()

    @b.field
    def work(n):
        time.sleep(0.02 if n == 0 else 0.001)
        return n

    deadline = time.monotonic() + 3
    seen_first = False
    with ThreadPoolExecutor(max_workers=1) as pool:
        results = b.iter_build(
            ({"n": n} for n in itertools.count()),
            executor=SlowFirstExecutor(pool),
            window=2,
        )
        with contextlib.closing(results):
            for item, _ in results:
                if item["n"] == 0:
                    seen_first = True
                    break
                if time.monotonic() > deadline:
                    break
    assert seen_first


def test_non_iterable_items_rejected_at_call_time(doubler):
    with pytest.raises(TypeError, match="items must be an iterable of mappings"):
        doubler.iter_build(123)
    with pytest.raises(TypeError, match="items must be an iterable of mappings"):
        doubler.aiter_build(123)
    with pytest.raises(TypeError, match="items must be an iterable of mappings"):
        doubler.build_many(123)


# --- aiter_build ------------------------------------------------------------------


def test_aiter_build_schedules_items_while_waiting_for_input():
    # The source yields one item, then waits for that item's field to run
    # before yielding the next.  Filling the window before scheduling would
    # deadlock.
    b = Builder()

    async def main():
        ran = asyncio.Event()

        @b.field
        async def work(n):
            ran.set()
            return n

        async def source():
            yield {"n": 0}
            await ran.wait()
            yield {"n": 1}

        return await asyncio.wait_for(collect(b.aiter_build(source(), window=10)), 2)

    assert sorted(item["n"] for item, _ in asyncio.run(main())) == [0, 1]


def test_aiter_build_delivers_results_while_input_is_slow():
    b = Builder()

    @b.field
    async def work(n):
        return n

    async def source():
        yield {"n": 0}
        await asyncio.sleep(0.5)  # a slow next page
        yield {"n": 1}

    async def main():
        start = time.monotonic()
        async with contextlib.aclosing(b.aiter_build(source(), window=10)) as results:
            async for item, _ in results:
                return item["n"], time.monotonic() - start

    first, elapsed = asyncio.run(main())
    assert first == 0
    assert elapsed < 0.3  # not held back until the slow page arrives


async def collect(agen):
    return [pair async for pair in agen]


def test_aiter_build_with_sync_iterable(doubler):
    pairs = asyncio.run(collect(doubler.aiter_build([{"n": i} for i in range(4)])))
    assert sorted(result["doubled"] for _, result in pairs) == [0, 2, 4, 6]


def test_aiter_build_with_async_iterable():
    b = Builder()
    pulled = []

    @b.field
    async def doubled(n):
        await asyncio.sleep(0)
        return n * 2

    async def pages():  # e.g. an async paginator
        for n in range(50):
            pulled.append(n)
            yield {"n": n}

    async def main():
        results = b.aiter_build(pages(), window=5)
        first = await anext(results)
        pulled_after_first = len(pulled)
        rest = await collect(results)
        return first, pulled_after_first, rest

    first, pulled_after_first, rest = asyncio.run(main())
    assert 1 <= pulled_after_first <= 5  # never more than `window` ahead
    assert len(rest) == 49
    assert sorted([first] + rest, key=lambda p: p[0]["n"])[3][1] == {"doubled": 6}


def test_aiter_build_completion_order_and_limits():
    b = Builder()
    state = {"running": 0, "peak": 0}

    @b.field
    async def work(delay):
        state["running"] += 1
        state["peak"] = max(state["peak"], state["running"])
        await asyncio.sleep(delay)
        state["running"] -= 1
        return delay

    items = [{"delay": 0.05}, {"delay": 0.0}, {"delay": 0.01}, {"delay": 0.0}]
    pairs = asyncio.run(collect(b.aiter_build(items, limit=2)))
    assert pairs[0][1]["work"] == 0.0  # a fast item finished first
    assert state["peak"] == 2

    state["peak"] = 0
    asyncio.run(collect(b.aiter_build(items, window=1)))
    assert state["peak"] == 1


def test_aiter_build_aclosing_cancels_in_flight():
    b = Builder()
    cancelled = []

    @b.field
    async def work(delay):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            cancelled.append(delay)
            raise
        return delay

    async def main():
        items = [{"delay": 0.0}, {"delay": 10}, {"delay": 10}]
        async with contextlib.aclosing(b.aiter_build(items)) as results:
            async for _, result in results:
                assert result == {"work": 0.0}
                break
        # Checked inside the event loop: cleanup must be finished when the
        # aclosing block exits, not deferred to asyncio.run()'s shutdown.
        return list(cancelled)

    assert asyncio.run(main()) == [10, 10]


def test_aiter_build_validation_and_errors():
    b = Builder()

    @b.field
    async def check(n):
        if n:
            raise Boom()
        return n

    with pytest.raises(ValueError, match="window"):
        b.aiter_build([], window=0)
    with pytest.raises(ValueError, match="limit"):
        b.aiter_build([], limit=0)
    with pytest.raises(TypeError, match="iterable of mappings"):
        b.aiter_build({"n": 0})

    pairs = asyncio.run(collect(b.aiter_build([{"n": 0}, {"n": 1}], on_error="record")))
    errors = [r for _, r in pairs if ERRORS_KEY in r]
    assert len(errors) == 1 and isinstance(errors[0][ERRORS_KEY]["check"], Boom)

    with pytest.raises(Boom):
        asyncio.run(collect(b.aiter_build([{"n": 1}])))
