"""Narwhals plugin backend on top of :mod:`substrait.dataframe`.

Experimental: this covers a small slice of the Narwhals protocol (``collect``,
``schema``, ``select``, ``with_columns``, ``filter``, ``drop`` and elementwise
expressions). Everything else raises ``NotImplementedError`` naming what is
missing.

Substrait plans do not run by themselves, so ``collect`` hands the plan to the
engine registered with :func:`substrait.narwhals.set_executor`.

This builds on ``narwhals._sql``, which is private to Narwhals and may change
between releases.
"""

from __future__ import annotations

from typing import Any

import substrait.type_pb2 as stt

import narwhals as nw
import substrait.dataframe as sub
import substrait.narwhals
from narwhals._compliant import CompliantSelector, LazySelectorNamespace
from narwhals._sql.dataframe import SQLLazyFrame
from narwhals._sql.expr import SQLExpr
from narwhals._sql.expr_dt import SQLExprDateTimeNamesSpace
from narwhals._sql.expr_str import SQLExprStringNamespace
from narwhals._sql.namespace import SQLNamespace
from narwhals._utils import (
    Implementation,
    check_column_names_are_unique,
    not_implemented,
    parse_columns_to_drop,
)
from substrait.builders import type as _t
from substrait.builders.extended_expression import resolve_expression
from substrait.type_inference import (
    infer_extended_expression_schema,
    infer_plan_schema,
)

_PRIMITIVES = {
    "bool": "Boolean",
    "i8": "Int8",
    "i16": "Int16",
    "i32": "Int32",
    "i64": "Int64",
    "fp32": "Float32",
    "fp64": "Float64",
    "string": "String",
    "varchar": "String",
    "fixed_char": "String",
    "binary": "Binary",
    "date": "Date",
    "precision_time": "Time",
}
_BUILDERS = {
    "Boolean": _t.boolean,
    "Int8": _t.i8,
    "Int16": _t.i16,
    "Int32": _t.i32,
    "Int64": _t.i64,
    "Float32": _t.fp32,
    "Float64": _t.fp64,
    "String": _t.string,
    "Binary": _t.binary,
    "Date": _t.date,
}
_TIME_UNITS = {0: "s", 3: "ms", 6: "us", 9: "ns"}

# Numeric kinds from narrowest to widest, for operand promotion.
_NUMERIC = ["i8", "i16", "i32", "i64", "fp32", "fp64"]

# Narwhals' SQL function names that differ from the Substrait ones.
_FUNCTIONS = {
    "isnull": "is_null",
    "isnotnull": "is_not_null",
    "isnan": "is_nan",
    "ceiling": "ceil",
    "log": "ln",
    "length": "char_length",
    "to_lowercase": "lower",
    "to_uppercase": "upper",
}


def to_narwhals_dtype(type_: stt.Type, dtypes: Any) -> Any:
    kind = type_.WhichOneof("kind")
    if kind in _PRIMITIVES:
        return getattr(dtypes, _PRIMITIVES[kind])()
    if kind in ("precision_timestamp", "precision_timestamp_tz"):
        unit = _TIME_UNITS.get(getattr(type_, kind).precision)
        if unit is not None:
            # Substrait's *_tz type is an instant; it does not name a zone.
            return dtypes.Datetime(unit, "UTC" if kind.endswith("_tz") else None)
    if kind == "decimal":
        return dtypes.Decimal(type_.decimal.precision, type_.decimal.scale)
    if kind == "list":
        return dtypes.List(to_narwhals_dtype(type_.list.type, dtypes))
    return dtypes.Unknown()


def to_substrait_type(dtype: Any) -> stt.Type:
    name = dtype.__name__ if isinstance(dtype, type) else type(dtype).__name__
    if name in _BUILDERS:
        return _BUILDERS[name]()
    if name == "Datetime":
        precision = {u: p for p, u in _TIME_UNITS.items()}[
            getattr(dtype, "time_unit", "us")
        ]
        if getattr(dtype, "time_zone", None) is None:
            return _t.precision_timestamp(precision)
        return _t.precision_timestamp_tz(precision)
    raise NotImplementedError(f"dtype {dtype} has no Substrait mapping yet")


class _Null(sub.Expr):
    """``lit(None)`` with no type of its own; takes the type of its peer."""

    __slots__ = ()

    def __init__(self) -> None:
        super().__init__(sub.lit(None, _t.i64()).unbound)


def _type_of(bound: Any, registry: Any) -> stt.Type:
    return infer_extended_expression_schema(bound, registry=registry).types[0]


def _align(exprs: Any, build: Any) -> sub.Expr:
    """Give ``exprs`` a common type at resolve time, then call ``build`` on them.

    Substrait functions do not coerce mixed numeric operands, and Narwhals
    expects them to be. Untyped nulls take the type of the other operands.
    """
    exprs = list(exprs)

    def resolve(schema: Any, registry: Any) -> Any:
        types = [
            None
            if isinstance(e, _Null)
            else _type_of(resolve_expression(e.unbound, schema, registry), registry)
            for e in exprs
        ]
        known = [t for t in types if t is not None]
        kinds = {t.WhichOneof("kind") for t in known}
        target = None
        if len(kinds) > 1 and kinds <= set(_NUMERIC):
            widest = max(kinds, key=_NUMERIC.index)
            # fp32 cannot hold every i32/i64.
            if widest == "fp32" and kinds & {"i32", "i64"}:
                widest = "fp64"
            target = getattr(_t, widest)()
        aligned = []
        for e, t in zip(exprs, types):
            if t is None:
                typed = stt.Type()
                typed.CopyFrom(target or (known[0] if known else _t.i64()))
                kind = typed.WhichOneof("kind")
                getattr(typed, kind).nullability = stt.Type.NULLABILITY_NULLABLE
                aligned.append(sub.lit(None, typed))
            elif target is not None and t.WhichOneof("kind") != target.WhichOneof(
                "kind"
            ):
                aligned.append(e.cast(target))
            else:
                aligned.append(e)
        return build(*aligned).unbound(schema, registry)

    return sub.Expr(resolve)


def _call(name: str, *args: Any) -> sub.Expr:
    name = _FUNCTIONS.get(name, name)
    if name not in sub.f:
        raise NotImplementedError(f"function {name!r} has no Substrait mapping yet")
    exprs = [a if isinstance(a, sub.Expr) else sub.lit(a) for a in args]
    return _align(exprs, getattr(sub.f, name))


def _op(name: str, *, swap: bool = False) -> Any:
    def method(self: Any, other: Any) -> Any:
        def call(expr: Any, other: Any) -> sub.Expr:
            return _call(name, other, expr) if swap else _call(name, expr, other)

        result = self._with_binary(call, other)
        return result.alias("literal") if swap else result

    return method


class SubstraitExpr(SQLExpr["SubstraitLazyFrame", sub.Expr]):
    _implementation = Implementation.UNKNOWN

    def __init__(
        self,
        call: Any,
        window_function: Any = None,
        *,
        evaluate_output_names: Any,
        alias_output_names: Any,
        version: Any,
        implementation: Any = Implementation.UNKNOWN,
    ) -> None:
        self._call = call
        self._window_function = window_function
        self._evaluate_output_names = evaluate_output_names
        self._alias_output_names = alias_output_names
        self._version = version

    def __narwhals_namespace__(self) -> SubstraitNamespace:
        return SubstraitNamespace(version=self._version)

    @classmethod
    def from_column_names(cls, evaluate_column_names: Any, /, *, context: Any) -> Any:
        return cls(
            lambda df: [sub.col(name) for name in evaluate_column_names(df)],
            evaluate_output_names=evaluate_column_names,
            alias_output_names=None,
            version=context._version,
        )

    @classmethod
    def from_column_indices(cls, *column_indices: int, context: Any) -> Any:
        return cls(
            lambda df: [sub.col(df.columns[i]) for i in column_indices],
            evaluate_output_names=cls._eval_names_indices(column_indices),
            alias_output_names=None,
            version=context._version,
        )

    @classmethod
    def _alias_native(cls, expr: sub.Expr, name: str, /) -> sub.Expr:
        return expr.alias(name)

    def _window_expression(self, *args: Any, **kwargs: Any) -> sub.Expr:
        raise NotImplementedError("window expressions are not implemented yet")

    def _count_star(self) -> sub.Expr:
        raise NotImplementedError("count(*) is not implemented yet")

    def broadcast(self) -> Any:
        return self.over([sub.lit(1)], [])

    __eq__ = _op("equal")  # type: ignore[assignment]
    __ne__ = _op("not_equal")  # type: ignore[assignment]
    __lt__ = _op("lt")
    __le__ = _op("lte")
    __gt__ = _op("gt")
    __ge__ = _op("gte")
    __add__ = _op("add")
    __sub__ = _op("subtract")
    __rsub__ = _op("subtract", swap=True)
    __mul__ = _op("multiply")
    __and__ = _op("and")
    __or__ = _op("or")

    @staticmethod
    def _true_divide(expr: sub.Expr, other: sub.Expr) -> sub.Expr:
        # Substrait's integer divide truncates; Narwhals' `/` never does.
        return _call("divide", expr.cast(_t.fp64()), other.cast(_t.fp64()))

    def __truediv__(self, other: Any) -> Any:
        return self._with_binary(self._true_divide, other)

    def __rtruediv__(self, other: Any) -> Any:
        return self._with_binary(
            lambda expr, other: self._true_divide(other, expr), other
        ).alias("literal")

    def __invert__(self) -> Any:
        return self._with_elementwise(lambda expr: ~expr)

    def __neg__(self) -> Any:
        return self._with_elementwise(lambda expr: -expr)

    def is_nan(self) -> Any:
        return self._with_elementwise(lambda expr: _call("is_nan", expr))

    def is_finite(self) -> Any:
        return self._with_elementwise(lambda expr: _call("is_finite", expr))

    def is_in(self, other: Any) -> Any:
        return self._with_elementwise(lambda expr: expr.is_in(list(other)))

    def fill_null(self, value: Any, strategy: Any, limit: Any) -> Any:
        if strategy is not None:
            raise NotImplementedError("fill_null(strategy=...) is not implemented yet")
        return self._with_elementwise(
            lambda expr, value: self._coalesce(expr, value),
            expression_args={"value": value},
        )

    def cast(self, dtype: Any) -> Any:
        target = to_substrait_type(dtype)
        return self._with_elementwise(lambda expr: expr.cast(target))

    @property
    def str(self) -> Any:
        return SubstraitStringNamespace(self)

    @property
    def dt(self) -> Any:
        return SubstraitDateTimeNamespace(self)

    __mod__ = not_implemented()
    __rmod__ = not_implemented()
    __floordiv__ = not_implemented()
    __rfloordiv__ = not_implemented()
    __pow__ = not_implemented()
    __rpow__ = not_implemented()
    first = not_implemented()
    last = not_implemented()
    any_value = not_implemented()
    mode = not_implemented()
    skew = not_implemented()
    kurtosis = not_implemented()
    quantile = not_implemented()
    len = not_implemented()
    null_count = not_implemented()
    replace_strict = not_implemented()
    list = not_implemented()
    map = not_implemented()
    struct = not_implemented()


class SubstraitStringNamespace(SQLExprStringNamespace[SubstraitExpr]):
    strip_chars_start = not_implemented()
    strip_chars_end = not_implemented()
    to_datetime = not_implemented()
    to_date = not_implemented()
    to_time = not_implemented()
    to_titlecase = not_implemented()
    replace = not_implemented()


class SubstraitDateTimeNamespace(SQLExprDateTimeNamesSpace[SubstraitExpr]):
    to_string = not_implemented()
    replace_time_zone = not_implemented()
    convert_time_zone = not_implemented()
    timestamp = not_implemented()
    millisecond = not_implemented()
    microsecond = not_implemented()
    nanosecond = not_implemented()
    weekday = not_implemented()
    total_minutes = not_implemented()
    total_seconds = not_implemented()
    total_milliseconds = not_implemented()
    total_microseconds = not_implemented()
    total_nanoseconds = not_implemented()
    truncate = not_implemented()
    offset_by = not_implemented()


class SubstraitSelector(  # type: ignore[misc]
    CompliantSelector["SubstraitLazyFrame", sub.Expr], SubstraitExpr
):
    _window_function: Any = None

    def _to_expr(self) -> SubstraitExpr:
        return SubstraitExpr(
            self._call,
            self._window_function,
            evaluate_output_names=self._evaluate_output_names,
            alias_output_names=self._alias_output_names,
            version=self._version,
        )


class SubstraitSelectorNamespace(LazySelectorNamespace["SubstraitLazyFrame", sub.Expr]):
    @property
    def _selector(self) -> type[SubstraitSelector]:
        return SubstraitSelector


class SubstraitNamespace(
    SQLNamespace["SubstraitLazyFrame", SubstraitExpr, sub.DataFrame, sub.Expr]
):
    _implementation = Implementation.UNKNOWN

    def __init__(self, *, version: Any) -> None:
        self._version = version

    @property
    def _expr(self) -> type[SubstraitExpr]:
        return SubstraitExpr

    @property
    def _lazyframe(self) -> type[SubstraitLazyFrame]:
        return SubstraitLazyFrame

    @property
    def selectors(self) -> SubstraitSelectorNamespace:
        return SubstraitSelectorNamespace.from_namespace(self)

    def _function(self, name: str, *args: Any) -> sub.Expr:
        return _call(name, *args)

    def _lit(self, value: Any) -> sub.Expr:
        return _Null() if value is None else sub.lit(value)

    def _coalesce(self, *exprs: sub.Expr) -> sub.Expr:
        return _align(exprs, sub.coalesce)

    def _when(self, condition: Any, value: Any, otherwise: Any = None) -> sub.Expr:
        return _align(
            [value, _Null() if otherwise is None else otherwise],
            lambda then, else_: sub.when(condition).then(then).otherwise(else_),
        )

    def lit(self, value: Any, dtype: Any) -> SubstraitExpr:
        def func(_df: Any) -> list[sub.Expr]:
            if dtype is None:
                return [self._lit(value)]
            target = to_substrait_type(dtype)
            if value is None:
                return [sub.lit(None, target)]
            return [sub.lit(value).cast(target)]

        return SubstraitExpr(
            func,
            lambda df, _inputs: func(df),
            evaluate_output_names=lambda _df: ["literal"],
            alias_output_names=None,
            version=self._version,
        )

    len = not_implemented()
    concat = not_implemented()
    concat_str = not_implemented()
    mean_horizontal = not_implemented()
    corr = not_implemented()
    cov = not_implemented()
    struct = not_implemented()
    list = not_implemented()
    scan_csv = not_implemented()
    scan_parquet = not_implemented()


class SubstraitLazyFrame(
    SQLLazyFrame[SubstraitExpr, sub.DataFrame, "nw.LazyFrame[sub.DataFrame]"]
):
    _implementation = Implementation.UNKNOWN

    def __init__(self, df: sub.DataFrame, *, version: Any) -> None:
        self._native_frame = df
        self._version = version
        self._cached_schema: dict[str, Any] | None = None

    @staticmethod
    def _is_native(obj: Any) -> bool:
        return isinstance(obj, sub.DataFrame)

    @classmethod
    def from_native(cls, data: sub.DataFrame, /, *, context: Any) -> Any:
        return cls(data, version=context._version)

    def to_narwhals(self) -> Any:
        return self._version.lazyframe(self, level="lazy")

    def __narwhals_lazyframe__(self) -> Any:
        return self

    def __native_namespace__(self) -> Any:
        return sub

    def __narwhals_namespace__(self) -> SubstraitNamespace:
        return SubstraitNamespace(version=self._version)

    def _with_version(self, version: Any) -> Any:
        return type(self)(self.native, version=version)

    def _with_native(self, df: sub.DataFrame) -> Any:
        return type(self)(df, version=self._version)

    def _iter_columns(self) -> Any:
        for name in self.columns:
            yield sub.col(name)

    @property
    def schema(self) -> dict[str, Any]:
        if self._cached_schema is None:
            struct = infer_plan_schema(
                self.native.to_plan(), registry=self.native._registry
            )
            dtypes = self._version.dtypes
            self._cached_schema = {
                name: to_narwhals_dtype(type_, dtypes)
                for name, type_ in zip(
                    sub.frame.top_level_names(struct), struct.struct.types, strict=True
                )
            }
        return self._cached_schema

    def collect_schema(self) -> dict[str, Any]:
        return self.schema

    @property
    def columns(self) -> list[str]:
        return list(self.schema)

    def _evaluate(self, *exprs: SubstraitExpr) -> dict[str, sub.Expr]:
        pairs = [
            (name, native.alias(name))
            for expr in exprs
            for name, native in zip(expr._evaluate_aliases(self), expr(self))
        ]
        check_column_names_are_unique([name for name, _ in pairs])
        return dict(pairs)

    def simple_select(self, *column_names: str) -> Any:
        return self._with_native(self.native.select(*column_names))

    def select(self, *exprs: SubstraitExpr) -> Any:
        return self._with_native(self.native.select(*self._evaluate(*exprs).values()))

    def with_columns(self, *exprs: SubstraitExpr) -> Any:
        new = self._evaluate(*exprs)
        selection = [new.pop(name, sub.col(name)) for name in self.columns]
        return self._with_native(self.native.select(*selection, *new.values()))

    def _filter(self, predicate: SubstraitExpr) -> Any:
        return self._with_native(self.native.filter(predicate(self)[0]))

    def drop(self, columns: Any, *, strict: bool) -> Any:
        dropped = parse_columns_to_drop(self, columns, strict=strict)
        return self.simple_select(*(c for c in self.columns if c not in dropped))

    def collect(self, backend: Any, **kwargs: Any) -> Any:
        table = substrait.narwhals._execute(self.native.to_plan())
        if backend is None or backend is Implementation.PYARROW:
            native = table
        elif backend is Implementation.PANDAS:
            native = table.to_pandas()
        elif backend is Implementation.POLARS:
            import polars as pl

            native = pl.from_arrow(table)
        else:
            raise ValueError(f"Unsupported `backend` value: {backend}")
        return nw.from_native(native, eager_only=True)._compliant_frame._with_version(
            self._version
        )

    aggregate = not_implemented()
    drop_nulls = not_implemented()
    explode = not_implemented()
    group_by = not_implemented()
    head = not_implemented()
    join = not_implemented()
    join_asof = not_implemented()
    rename = not_implemented()
    sink_parquet = not_implemented()
    sort = not_implemented()
    top_k = not_implemented()
    unique = not_implemented()
    unpivot = not_implemented()
    with_row_index = not_implemented()
