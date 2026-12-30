"""Pytest plugin that runs Narwhals' own test suite against ``substrait.narwhals``.

From a Narwhals checkout matching the installed version::

    PYTHONPATH=<this directory> pytest tests -p upstream_suite_plugin \
        --use-external-constructor

Plans run on DataFusion, so a failure can be the engine's and not ours.
"""

import itertools

import pyarrow as pa
import pytest
from datafusion import SessionContext
from datafusion import substrait as ss

import substrait.dataframe as sub
import substrait.narwhals
from substrait.builders import type as t

_ctx = SessionContext()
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
