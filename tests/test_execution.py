"""Error handling, executors, async, and build_many."""

import asyncio
import concurrent.futures
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from flagpole import ERRORS_KEY, Builder, DependencyError


class Boom(Exception):
    pass


@pytest.fixture
def flaky():
    """
    base -> tags (fails) -> tag_summary
    base -> listeners
    raw (internal, fails) -> derived
    """
    b = Builder("flaky")
    b.calls = []

    @b.field
    def base(arn):
        b.calls.append("base")
        return arn

    @b.field(needs=[base])
    def tags(base):
        b.calls.append("tags")
        raise Boom("AccessDenied")

    @b.field(needs=[tags])
    def tag_summary(tags):
        b.calls.append("tag_summary")
        return len(tags)

    @b.field(needs=[base])
    def listeners(base):
        b.calls.append("listeners")
        return ["l1"]

    @b.field(internal=True)
    def raw():
        raise Boom("raw failed")

    @b.field(needs=[raw])
    def derived(raw):
        return raw

    return b


INPUTS = {"arn": "arn:x"}


# --- on_error ---------------------------------------------------------------


def test_raise_is_default_and_keeps_exception_type(flaky):
    with pytest.raises(Boom, match="AccessDenied") as info:
        flaky.build(only="tag_summary", inputs=INPUTS)
    if sys.version_info >= (3, 11):
        assert "while building field 'tags'" in info.value.__notes__
    assert "tag_summary" not in flaky.calls


def test_record_collects_errors_and_skips_dependents(flaky):
    result = flaky.build(inputs=INPUTS, on_error="record")
    assert result["base"] == "arn:x"
    assert result["listeners"] == ["l1"]
    assert "tags" not in result and "tag_summary" not in result

    errors = result[ERRORS_KEY]
    assert list(errors) == ["tags", "tag_summary", "raw", "derived"]
    assert isinstance(errors["tags"], Boom)
    assert isinstance(errors["tag_summary"], DependencyError)
    assert errors["tag_summary"].field == "tag_summary"
    assert errors["tag_summary"].dependency == "tags"
    assert (
        str(errors["tag_summary"])
        == "field 'tag_summary' skipped because 'tags' failed"
    )
    # Internal fields' failures are recorded so dependents' errors make sense.
    assert isinstance(errors["raw"], Boom)
    assert errors["derived"].dependency == "raw"
    assert "tag_summary" not in flaky.calls


def test_dependency_errors_cascade():
    b = Builder()

    @b.field
    def a():
        raise Boom()

    @b.field(needs=[a])
    def b_(a):
        pass

    @b.field(needs=[b_])
    def c(b_):
        pass

    errors = b.build(on_error="record")[ERRORS_KEY]
    assert errors["b_"].dependency == "a"
    assert errors["c"].dependency == "b_"


def test_skip_omits_failures_without_errors_key(flaky):
    result = flaky.build(inputs=INPUTS, on_error="skip")
    assert result == {"base": "arn:x", "listeners": ["l1"]}


def test_record_without_failures_has_no_errors_key(flaky):
    result = flaky.build(only="listeners", inputs=INPUTS, on_error="record")
    assert result == {"base": "arn:x", "listeners": ["l1"]}


def test_invalid_on_error(flaky):
    with pytest.raises(ValueError, match="on_error must be one of raise, record, skip"):
        flaky.build(inputs=INPUTS, on_error="ignore")


def test_errors_key_is_reserved():
    b = Builder()
    with pytest.raises(ValueError, match="reserved"):

        @b.field(name=ERRORS_KEY)
        def errors():
            pass


def test_base_exceptions_are_never_recorded():
    b = Builder()

    @b.field
    def interrupted():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        b.build(on_error="record")


def test_configuration_errors_raise_before_any_field_runs(flaky):
    @flaky.field
    def needs_conn(conn):
        pass

    with pytest.raises(TypeError, match="requires 'conn'"):
        flaky.build(inputs=INPUTS, on_error="record")
    assert flaky.calls == []


# --- executors ----------------------------------------------------------------


def barrier_builder(parties):
    """`parties` independent fields that can only finish if they run concurrently."""
    b = Builder()
    barrier = threading.Barrier(parties, timeout=5)
    for i in range(parties):

        def wait(i=i):
            barrier.wait()
            return i

        b.field(wait, name="f%d" % i)
    return b


def test_independent_fields_run_concurrently_on_executor():
    b = barrier_builder(3)
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert b.build(executor=pool) == {"f0": 0, "f1": 1, "f2": 2}


def test_without_executor_fields_run_one_at_a_time():
    b = Builder()
    running, peak = [0], [0]
    lock = threading.Lock()

    def track():
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.01)
        with lock:
            running[0] -= 1

    for i in range(3):
        b.field(lambda: track(), name="f%d" % i)
    b.build()
    assert peak[0] == 1


def test_executor_respects_dependencies_and_registration_order():
    b = Builder()

    @b.field
    def slow():
        time.sleep(0.05)
        return "slow"

    @b.field
    def fast():
        return "fast"

    @b.field(needs=[slow, fast])
    def both(slow, fast):
        return slow + fast

    with ThreadPoolExecutor(max_workers=4) as pool:
        result = b.build(executor=pool)
    # fast finishes first, but the result follows registration order.
    assert list(result) == ["slow", "fast", "both"]
    assert result["both"] == "slowfast"


def test_executor_record_mode(flaky):
    with ThreadPoolExecutor(max_workers=4) as pool:
        result = flaky.build(inputs=INPUTS, on_error="record", executor=pool)
    assert set(result[ERRORS_KEY]) == {"tags", "tag_summary", "raw", "derived"}
    assert result["listeners"] == ["l1"]


def test_executor_raise_mode_cancels_queued_work():
    b = Builder()
    started = []

    @b.field
    def fails():
        time.sleep(0.02)  # let the other fields queue up behind it
        raise Boom()

    for i in range(20):

        def slow(i=i):
            started.append(i)
            time.sleep(0.05)

        b.field(slow, name="slow%d" % i)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with pytest.raises(Boom):
            b.build(executor=pool)
        # The caller's executor is still usable afterwards.
        assert pool.submit(lambda: 42).result() == 42
    assert len(started) < 20


class MixedExecutor:
    """Runs fields named in `inline` immediately; everything else on a thread pool."""

    def __init__(self, pool, inline):
        self.pool = pool
        self.inline = inline

    def submit(self, fn, /, **kwargs):
        if fn.name in self.inline:
            future = concurrent.futures.Future()
            future.set_result(fn(**kwargs))
            return future
        return self.pool.submit(fn, **kwargs)


def test_work_released_by_instant_results_is_submitted_before_blocking():
    # `fast` completes during submit() and releases `child`.  `slow` is pending
    # and waits for `child` to run.  The engine must submit `child` before
    # blocking on `slow`, or `slow` times out (previously a deadlock).
    b = Builder()
    child_ran = threading.Event()

    @b.field
    def fast():
        return 1

    @b.field
    def slow():
        return child_ran.wait(timeout=2)

    @b.field(needs=[fast])
    def child(fast):
        child_ran.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = b.build(executor=MixedExecutor(pool, inline={"fast"}))
    assert result["slow"] is True


def test_fields_pickle_by_reference():
    import pickle

    from tests.process_fields import doubled

    assert pickle.loads(pickle.dumps(doubled)) is doubled


def test_process_pool_executor():
    import os
    from concurrent.futures import ProcessPoolExecutor

    from tests.process_fields import builder

    with ProcessPoolExecutor(max_workers=2) as pool:
        results = builder.build_many([{"n": 1}, {"n": 2}], executor=pool)
    assert [r["doubled"][1] for r in results] == [2, 4]
    assert all(r["pid"] != os.getpid() for r in results)


def test_sync_build_rejects_async_fields():
    b = Builder()

    @b.field
    async def remote():
        return 1

    assert remote.is_async
    with pytest.raises(TypeError, match="field 'remote' is async; use abuild"):
        b.build()


# --- async --------------------------------------------------------------------


def test_abuild_awaits_async_fields_and_threads_sync_ones():
    b = Builder()
    main_thread = threading.current_thread()

    @b.field
    async def base(arn):
        await asyncio.sleep(0)
        return arn

    @b.field(needs=[base])
    def sync_child(base):
        return (base, threading.current_thread() is main_thread)

    @b.field(needs=[base])
    async def async_child(base):
        return base.upper()

    result = asyncio.run(b.abuild(inputs={"arn": "a"}))
    assert result == {"base": "a", "sync_child": ("a", False), "async_child": "A"}


def test_abuild_runs_independent_fields_concurrently():
    b = Builder()
    events = {}

    @b.field
    async def ping():
        events["ping"].set()
        await asyncio.wait_for(events["pong"].wait(), timeout=5)
        return "ping"

    @b.field
    async def pong():
        events["pong"].set()
        await asyncio.wait_for(events["ping"].wait(), timeout=5)
        return "pong"

    async def main():
        events.update(ping=asyncio.Event(), pong=asyncio.Event())
        return await b.abuild()

    assert asyncio.run(main()) == {"ping": "ping", "pong": "pong"}


def concurrency_probe(n):
    b = Builder()
    state = {"running": 0, "peak": 0}

    for i in range(n):

        async def probe():
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
            await asyncio.sleep(0.01)
            state["running"] -= 1

        b.field(probe, name="p%d" % i)
    return b, state


@pytest.mark.parametrize("limit, expected_peak", [(None, 5), (1, 1), (2, 2)])
def test_abuild_limit(limit, expected_peak):
    b, state = concurrency_probe(5)
    asyncio.run(b.abuild(limit=limit))
    assert state["peak"] == expected_peak


@pytest.mark.parametrize("limit", [0, -1])
def test_abuild_rejects_nonpositive_limit(limit):
    b, state = concurrency_probe(2)
    with pytest.raises(ValueError, match="limit must be a positive integer or None"):
        asyncio.run(b.abuild(limit=limit))
    assert state["peak"] == 0


@pytest.mark.parametrize("limit", [1.5, "2", True])
def test_abuild_rejects_non_integer_limit(limit):
    b, _ = concurrency_probe(1)
    with pytest.raises(TypeError, match="limit must be a positive integer or None"):
        asyncio.run(b.abuild(limit=limit))


def test_abuild_error_modes(flaky):
    result = asyncio.run(flaky.abuild(inputs=INPUTS, on_error="record"))
    assert set(result[ERRORS_KEY]) == {"tags", "tag_summary", "raw", "derived"}
    with pytest.raises(Boom):
        asyncio.run(flaky.abuild(inputs=INPUTS))


def test_abuild_record_ends_on_skipped_dependents():
    b = Builder()

    @b.field
    async def first():
        raise Boom()

    @b.field(needs=[first])
    async def second(first):
        pass

    result = asyncio.run(b.abuild(on_error="record"))
    assert isinstance(result[ERRORS_KEY]["first"], Boom)
    assert result[ERRORS_KEY]["second"].dependency == "first"


def test_abuild_raise_cancels_in_flight_tasks():
    b = Builder()
    cancelled = []

    @b.field
    async def hangs():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    @b.field
    async def fails():
        await asyncio.sleep(0)
        raise Boom()

    with pytest.raises(Boom):
        asyncio.run(b.abuild())
    assert cancelled == [True]


# --- build_many ---------------------------------------------------------------


def test_build_many_layers_item_inputs_over_shared():
    b = Builder()

    @b.field
    def label(arn, region):
        return "%s@%s" % (arn, region)

    results = b.build_many(
        [{"arn": "a"}, {"arn": "b"}, {"arn": "c", "region": "eu-west-1"}],
        inputs={"region": "us-east-1"},
    )
    assert results == [
        {"label": "a@us-east-1"},
        {"label": "b@us-east-1"},
        {"label": "c@eu-west-1"},
    ]


def test_build_many_empty_and_type_check():
    b = Builder()
    assert b.build_many([]) == []
    with pytest.raises(TypeError, match="iterable of mappings"):
        b.build_many({"arn": "a"})


def test_build_many_shares_executor_across_items():
    b = Builder()
    barrier = threading.Barrier(4, timeout=5)

    @b.field
    def only_field(arn):
        barrier.wait()  # passes only if all 4 items run at once
        return arn

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = b.build_many([{"arn": i} for i in range(4)], executor=pool)
    assert results == [{"only_field": i} for i in range(4)]


def test_build_many_record_isolates_item_errors():
    b = Builder()

    @b.field
    def check(n):
        if n == 1:
            raise Boom("bad item")
        return n

    results = b.build_many([{"n": 0}, {"n": 1}, {"n": 2}], on_error="record")
    assert results[0] == {"check": 0}
    assert isinstance(results[1][ERRORS_KEY]["check"], Boom)
    assert results[2] == {"check": 2}


def test_build_many_raise_stops_batch():
    b = Builder()
    seen = []

    @b.field
    def check(n):
        seen.append(n)
        if n == 1:
            raise Boom()

    with pytest.raises(Boom):
        b.build_many([{"n": i} for i in range(5)])
    assert seen == [0, 1]


def test_build_many_validates_every_item_before_running(flaky):
    with pytest.raises(TypeError, match="requires 'arn'"):
        flaky.build_many([{"arn": "a"}, {}], on_error="record")
    assert flaky.calls == []


def test_abuild_many():
    b, state = concurrency_probe(2)
    results = asyncio.run(b.abuild_many([{}, {}, {}], limit=3))
    assert results == [{"p0": None, "p1": None}] * 3
    assert state["peak"] == 3
