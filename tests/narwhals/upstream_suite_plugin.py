"""Pytest plugin that points Narwhals' own test suite at ``substrait.narwhals``.

Loaded by ``run_upstream_suite.py``. Plans run on DataFusion, so a failure can be the
engine's and not ours.
"""

import itertools
from pathlib import Path

import pyarrow as pa
import pytest
from datafusion import SessionConfig, SessionContext
from datafusion import substrait as ss

import substrait.dataframe as sub
import substrait.narwhals
from substrait.builders import type as t

KNOWN_FAILURES = Path(__file__).with_name("known_failures.txt")

# One partition, so that row order does not depend on the number of CPUs.
_ctx = SessionContext(SessionConfig().with_target_partitions(1))
_ids = itertools.count()

_TYPES = {
    pa.bool_(): t.boolean,
    pa.int8(): t.i8,
    pa.int16(): t.i16,
    pa.int32(): t.i32,
    pa.int64(): t.i64,
    pa.float32(): t.fp32,
    pa.float64(): t.fp64,
    pa.string(): t.string,
    pa.binary(): t.binary,
    pa.date32(): t.date,
}
_PRECISION = {"s": 0, "ms": 3, "us": 6, "ns": 9}


def _to_substrait_type(type_):
    if type_ in _TYPES:
        return _TYPES[type_]()
    if pa.types.is_timestamp(type_):
        precision = _PRECISION[type_.unit]
        if type_.tz is None:
            return t.precision_timestamp(precision)
        return t.precision_timestamp_tz(precision)
    if pa.types.is_decimal128(type_):
        return t.decimal(type_.scale, type_.precision)
    if pa.types.is_list(type_):
        return t.list(_to_substrait_type(type_.value_type))
    raise NotImplementedError(f"test data type {type_} has no Substrait mapping yet")


def _execute(plan):
    substrait_plan = ss.Serde.deserialize_bytes(plan.SerializeToString())
    logical_plan = ss.Consumer.from_substrait_plan(_ctx, substrait_plan)
    return _ctx.create_dataframe_from_logical_plan(logical_plan).to_arrow_table()


substrait.narwhals.set_executor(_execute)


def substrait_constructor(obj):
    table = pa.table(obj)
    schema = {field.name: _to_substrait_type(field.type) for field in table.schema}
    name = f"t{next(_ids)}"
    _ctx.register_record_batches(name, [table.to_batches()])
    return sub.read_named_table(name, schema)


@pytest.hookimpl(tryfirst=True)
def pytest_generate_tests(metafunc):
    if "constructor_eager" in metafunc.fixturenames:
        metafunc.parametrize("constructor_eager", [], ids=[])
    elif "constructor" in metafunc.fixturenames:
        metafunc.parametrize("constructor", [substrait_constructor], ids=["substrait"])
    if "constructor_pandas_like" in metafunc.fixturenames:
        metafunc.parametrize("constructor_pandas_like", [], ids=[])


def pytest_addoption(parser):
    parser.addoption("--update-known-failures", action="store_true")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """Keep the tests that use our constructor and mark the known failures."""
    ours = [i for i in items if "substrait" in i.name]
    config.hook.pytest_deselected(items=[i for i in items if "substrait" not in i.name])
    items[:] = ours
    if config.getoption("--update-known-failures"):
        return
    known = set(KNOWN_FAILURES.read_text(encoding="utf-8").splitlines())
    for item in ours:
        if item.nodeid in known:
            item.add_marker(pytest.mark.xfail(reason="known failure", strict=True))
            # Formatting hundreds of tracebacks nobody reads takes most of the run.
            item.repr_failure = lambda _excinfo: "known failure"


_failed = set()


def pytest_runtest_logreport(report):
    if report.failed:
        _failed.add(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    if not session.config.getoption("--update-known-failures"):
        return
    # Anything but "all passed" or "some failed" means the run is incomplete.
    if exitstatus not in (pytest.ExitCode.OK, pytest.ExitCode.TESTS_FAILED):
        return
    KNOWN_FAILURES.write_text("".join(f"{t}\n" for t in sorted(_failed)), "utf-8")
    session.exitstatus = pytest.ExitCode.OK
