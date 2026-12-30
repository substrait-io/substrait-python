"""Narwhals plugin backend on top of :mod:`substrait.dataframe`.

Experimental: this covers a small slice of the Narwhals protocol (``collect``,
``schema``, ``select``, ``with_columns``, ``filter``, ``drop``, ``sort``, ``join``,
``group_by``, aggregations and elementwise expressions). Everything else raises
``NotImplementedError`` naming what is missing.

Substrait plans do not run by themselves, so ``collect`` hands the plan to the
engine registered with :func:`substrait.narwhals.set_executor`.

Built on the public ``narwhals.compliant`` protocols. The few helpers imported from
the private ``narwhals._utils`` are the ones other Narwhals plugins rely on too.
"""

from __future__ import annotations

import string
from functools import partial, reduce
from operator import and_, or_
from typing import Any

import substrait.type_pb2 as stt

import narwhals as nw
import substrait.dataframe as sub
import substrait.narwhals
from narwhals._utils import (
    check_column_names_are_unique,
    not_implemented,
    parse_columns_to_drop,
)
from narwhals.compliant import (
    CompliantExpr,
    CompliantExprNameNamespace,
    CompliantGroupBy,
    CompliantLazyFrame,
    CompliantNamespace,
    CompliantSelector,
    CompliantSelectorNamespace,
    DateTimeNamespace,
    StringNamespace,
)
from narwhals.exceptions import MultiOutputExpressionError
from narwhals.utils import Implementation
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
    """Call the Substrait function ``name``, aligning the argument types."""
    return _align([_lit(a) for a in args], getattr(sub.f, name))


def _lit(value: Any) -> sub.Expr:
    if isinstance(value, sub.Expr):
        return value
    return _Null() if value is None else sub.lit(value)


def _coalesce(*exprs: Any) -> sub.Expr:
    return _align([_lit(e) for e in exprs], sub.coalesce)


def _when(condition: sub.Expr, value: Any, otherwise: Any = None) -> sub.Expr:
    return _align(
        [_lit(value), _lit(otherwise)],
        lambda then, else_: sub.when(condition).then(then).otherwise(else_),
    )


def _true_divide(left: sub.Expr, right: sub.Expr) -> sub.Expr:
    # Substrait's integer divide truncates; Narwhals' `/` never does.
    return _call("divide", left.cast(_t.fp64()), right.cast(_t.fp64()))


def _xor(left: sub.Expr, right: sub.Expr) -> sub.Expr:
    return (left | right) & ~(left & right)


def _unary(func: Any) -> Any:
    """An ``Expr`` method applying ``func`` (or a named function) to each value."""
    if isinstance(func, str):
        return lambda self: self._elementwise(lambda expr: _call(func, expr))
    return lambda self: self._elementwise(func)


def _binary(func: Any, *, swap: bool = False) -> Any:
    """An operator method; ``swap`` builds the reflected one."""

    def apply(left: sub.Expr, right: sub.Expr) -> sub.Expr:
        return _call(func, left, right) if isinstance(func, str) else func(left, right)

    if swap:
        return lambda self, other: self._elementwise(
            lambda expr, other: apply(other, expr), other
        ).alias("literal")
    return lambda self, other: self._elementwise(apply, other)


def _length_changing(instead_of: str, use: str) -> Any:
    return not_implemented(
        hint="Length-changing expressions are not supported for this backend.\n\n"
        f"Hint: instead of `{instead_of}`, use `{use}`."
    )


def _ignoring_nulls(name: str, cols: Any) -> sub.Expr:
    """``least``/``greatest`` over the non-null ``cols``, null only if all are.

    The standard ``*_skip_null`` variants say this directly, but DataFusion does
    not support them. Replacing each null with another column's value does not
    change the result.
    """
    return _call(name, *(_coalesce(col, *cols) for col in cols))


class SubstraitExpr(CompliantExpr["SubstraitLazyFrame", sub.Expr]):
    """A function from a frame to one ``substrait.dataframe`` expression per output.

    ``window`` does the same for the expression evaluated over a partition. It is
    only defined where that needs no window function, i.e. for literals and
    elementwise functions of them.
    """

    _implementation = Implementation.UNKNOWN
    _window: Any = None

    def __init__(
        self,
        call: Any,
        window: Any = None,
        *,
        evaluate_output_names: Any,
        alias_output_names: Any,
        version: Any,
    ) -> None:
        self._call = call
        self._window = window
        self._evaluate_output_names = evaluate_output_names
        self._alias_output_names = alias_output_names
        self._version = version

    def __call__(self, df: Any) -> Any:
        return self._call(df)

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
        def names(df: Any) -> Any:
            # Positions count every column of the frame, hidden or not.
            columns = df._with_native(df.native).columns if df._hidden else df.columns
            selected = [columns[i] for i in column_indices]
            return [name for name in selected if name in df.columns]

        return cls.from_column_names(names, context=context)

    def _over_partition(self, df: Any) -> Any:
        if self._window is None:
            raise NotImplementedError("window expressions are not implemented yet")
        return self._window(df)

    def _replace(self, call: Any, window: Any) -> Any:
        return SubstraitExpr(
            call,
            window,
            evaluate_output_names=self._evaluate_output_names,
            alias_output_names=self._alias_output_names,
            version=self._version,
        )

    def _elementwise(self, func: Any, *others: Any) -> Any:
        """Apply ``func`` to each output, along with the single output of ``others``."""

        def evaluate(df: Any, run: Any) -> Any:
            args = [_single(run(other, df)) for other in others]
            return [func(expr, *args) for expr in run(self, df)]

        return self._replace(
            lambda df: evaluate(df, SubstraitExpr.__call__),
            lambda df: evaluate(df, SubstraitExpr._over_partition),
        )

    def over(self, partition_by: Any, order_by: Any) -> Any:
        if order_by:
            raise NotImplementedError("window expressions are not implemented yet")
        return self._replace(self._over_partition, None)

    def broadcast(self) -> Any:
        return self.over([], [])

    # -- names ------------------------------------------------------------
    def _output_names(self, df: Any) -> Any:
        names = self._evaluate_output_names(df)
        rename = self._alias_output_names
        return names if rename is None else rename(names)

    def _with_alias_output_names(self, func: Any) -> Any:
        current = self._alias_output_names
        if func is None or current is None:
            combined = func
        else:

            def combined(names: Any) -> Any:
                return func(current(names))

        return SubstraitExpr(
            self._call,
            self._window,
            evaluate_output_names=self._evaluate_output_names,
            alias_output_names=combined,
            version=self._version,
        )

    def alias(self, name: str) -> Any:
        def rename(names: Any) -> Any:
            if len(names) != 1:
                raise ValueError(
                    f"Expected function with single output, found output names: {names}"
                )
            return [name]

        return self._with_alias_output_names(rename)

    @property
    def name(self) -> Any:
        return SubstraitNameNamespace(self)

    # -- operators --------------------------------------------------------
    __eq__ = _binary("equal")  # type: ignore[assignment]
    __ne__ = _binary("not_equal")  # type: ignore[assignment]
    __lt__ = _binary("lt")
    __le__ = _binary("lte")
    __gt__ = _binary("gt")
    __ge__ = _binary("gte")
    __add__ = _binary("add")
    __sub__ = _binary("subtract")
    __rsub__ = _binary("subtract", swap=True)
    __mul__ = _binary("multiply")
    __truediv__ = _binary(_true_divide)
    __rtruediv__ = _binary(_true_divide, swap=True)
    __and__ = _binary("and")
    __or__ = _binary("or")
    __xor__ = _binary(_xor)
    __invert__ = _unary(lambda expr: ~expr)
    __neg__ = _unary(lambda expr: -expr)

    # -- elementwise ------------------------------------------------------
    abs = _unary("abs")
    ceil = _unary("ceil")
    cos = _unary("cos")
    exp = _unary("exp")
    floor = _unary("floor")
    is_finite = _unary("is_finite")
    is_nan = _unary("is_nan")
    is_null = _unary("is_null")
    sin = _unary("sin")

    def cast(self, dtype: Any) -> Any:
        target = to_substrait_type(dtype)
        return self._elementwise(lambda expr: expr.cast(target))

    # least/greatest return null if any argument is null, but some engines (e.g.
    # DataFusion) skip nulls instead, so a null value is kept null explicitly.
    def clip(self, lower_bound: Any, upper_bound: Any) -> Any:
        return self._elementwise(
            lambda expr, low, high: _when(
                expr.is_not_null(), _call("greatest", _call("least", expr, high), low)
            ),
            lower_bound,
            upper_bound,
        )

    def clip_lower(self, lower_bound: Any) -> Any:
        return self._elementwise(
            lambda expr, low: _when(expr.is_not_null(), _call("greatest", expr, low)),
            lower_bound,
        )

    def clip_upper(self, upper_bound: Any) -> Any:
        return self._elementwise(
            lambda expr, high: _when(expr.is_not_null(), _call("least", expr, high)),
            upper_bound,
        )

    def fill_nan(self, value: Any) -> Any:
        return self._elementwise(lambda expr: _when(expr.is_nan(), value, expr))

    def fill_null(self, value: Any, strategy: Any, limit: Any) -> Any:
        if strategy is not None:
            raise NotImplementedError("fill_null(strategy=...) is not implemented yet")
        return self._elementwise(_coalesce, value)

    def is_in(self, other: Any) -> Any:
        return self._elementwise(lambda expr: expr.is_in(list(other)))

    def log(self, base: float) -> Any:
        def func(expr: sub.Expr) -> sub.Expr:
            logarithm = _true_divide(_call("ln", expr), _call("ln", float(base)))
            return _when(
                _call("lt", expr, 0),
                float("nan"),
                _when(_call("equal", expr, 0), float("-inf"), logarithm),
            )

        return self._elementwise(func)

    def round(self, decimals: int) -> Any:
        return self._elementwise(
            lambda expr: sub.f.round(expr, sub.lit(decimals, _t.i32()))
        )

    def sqrt(self) -> Any:
        return self._elementwise(
            lambda expr: _when(_call("lt", expr, 0), float("nan"), _call("sqrt", expr))
        )

    # -- aggregations -----------------------------------------------------
    def _aggregation(self, func: Any) -> Any:
        """Aggregate each output with ``func(expr, measure)``.

        ``measure`` adds an aggregate call to the relation being built and returns
        a reference to its result, so ``func`` can go on computing with it.
        """
        return self._replace(
            lambda df: [func(expr, df._add_measure) for expr in self(df)], None
        )

    def all(self) -> Any:
        return self._aggregation(
            lambda expr, measure: _coalesce(measure(sub.f.bool_and(expr)), True)
        )

    def any(self) -> Any:
        return self._aggregation(
            lambda expr, measure: _coalesce(measure(sub.f.bool_or(expr)), False)
        )

    def any_value(self, *, ignore_nulls: bool) -> Any:
        option = "TRUE" if ignore_nulls else "FALSE"
        return self._aggregation(
            lambda expr, measure: measure(sub.f.any_value(expr, ignore_nulls=option))
        )

    def count(self) -> Any:
        return self._aggregation(lambda expr, measure: measure(sub.f.count(expr)))

    def len(self) -> Any:
        return self._aggregation(lambda _expr, measure: measure(sub.f.count()))

    def max(self) -> Any:
        return self._aggregation(lambda expr, measure: measure(sub.f.max(expr)))

    def min(self) -> Any:
        return self._aggregation(lambda expr, measure: measure(sub.f.min(expr)))

    def mean(self) -> Any:
        # The standard avg keeps its input type, so integers would be truncated.
        return self._aggregation(
            lambda expr, measure: measure(sub.f.avg(expr.cast(_t.fp64())))
        )

    def median(self) -> Any:
        return self._aggregation(
            lambda expr, measure: measure(
                sub.f.median(sub.enum("EXACT"), expr.cast(_t.fp64()))
            )
        )

    def null_count(self) -> Any:
        return self._aggregation(
            lambda expr, measure: _call(
                "subtract", measure(sub.f.count()), measure(sub.f.count(expr))
            )
        )

    def n_unique(self) -> Any:
        # Narwhals counts null as a value; count(distinct) does not.
        def func(expr: sub.Expr, measure: Any) -> sub.Expr:
            distinct = measure(sub.f.count(expr).distinct())
            has_null = _call("lt", measure(sub.f.count(expr)), measure(sub.f.count()))
            return _call("add", distinct, _when(has_null, 1, 0))

        return self._aggregation(func)

    def sum(self) -> Any:
        return self._aggregation(
            lambda expr, measure: _coalesce(measure(sub.f.sum(expr)), 0)
        )

    def _spread(self, function: str, ddof: int) -> Any:
        """``variance`` or ``std_dev``, rescaled for a ``ddof`` other than 0 and 1."""

        def func(expr: sub.Expr, measure: Any) -> sub.Expr:
            distribution = "POPULATION" if ddof == 0 else "SAMPLE"
            result = measure(
                getattr(sub.f, function)(sub.enum(distribution), expr.cast(_t.fp64()))
            )
            if ddof in (0, 1):
                return result
            count = measure(sub.f.count(expr))
            factor = _true_divide(
                _call("subtract", count, 1), _call("subtract", count, ddof)
            )
            if function == "std_dev":
                factor = _call("sqrt", factor)
            return _when(_call("gt", count, ddof), _call("multiply", result, factor))

        return self._aggregation(func)

    def std(self, *, ddof: int) -> Any:
        return self._spread("std_dev", ddof)

    def var(self, *, ddof: int) -> Any:
        return self._spread("variance", ddof)

    @property
    def str(self) -> Any:
        return SubstraitStringNamespace(self)

    @property
    def dt(self) -> Any:
        return SubstraitDateTimeNamespace(self)

    __floordiv__ = not_implemented()
    __mod__ = not_implemented()
    __pow__ = not_implemented()
    __rfloordiv__ = not_implemented()
    __rmod__ = not_implemented()
    __rpow__ = not_implemented()
    bin_intervals = not_implemented()
    cat = not_implemented()
    cum_count = not_implemented()
    cum_max = not_implemented()
    cum_min = not_implemented()
    cum_prod = not_implemented()
    cum_sum = not_implemented()
    diff = not_implemented()
    drop_nulls = _length_changing(
        "lf.select(nw.col('a').drop_nulls())", "lf.drop_nulls(subset=['a'])"
    )
    ewm_mean = not_implemented()
    filter = _length_changing(
        "lf.select(nw.col('a').filter(nw.col('b') > 0))",
        "lf.filter(nw.col('b') > 0).select('a')",
    )
    first = not_implemented()
    is_first_distinct = not_implemented()
    is_last_distinct = not_implemented()
    is_unique = not_implemented()
    kurtosis = not_implemented()
    last = not_implemented()
    list = not_implemented()
    map = not_implemented()
    map_batches = not_implemented()
    mode = not_implemented()
    quantile = not_implemented()
    rank = not_implemented()
    replace_strict = not_implemented()
    rolling_mean = not_implemented()
    rolling_std = not_implemented()
    rolling_sum = not_implemented()
    rolling_var = not_implemented()
    shift = not_implemented()
    skew = not_implemented()
    struct = not_implemented()
    unique = _length_changing(
        "lf.select(nw.col('a').unique())", "lf.select('a').unique()"
    )


def _single(exprs: Any) -> sub.Expr:
    if len(exprs) != 1:
        raise MultiOutputExpressionError(
            "multi-output expressions not allowed in this context"
        )
    return exprs[0]


class SubstraitNameNamespace(CompliantExprNameNamespace[SubstraitExpr]):
    def __init__(self, expr: SubstraitExpr) -> None:
        self._expr = expr

    def _from_callable(self, func: Any, /) -> Any:
        return self._expr._with_alias_output_names(
            None if func is None else lambda names: [func(name) for name in names]
        )


class SubstraitStringNamespace(StringNamespace[SubstraitExpr]):
    def __init__(self, expr: SubstraitExpr) -> None:
        self._expr = expr

    def contains(self, pattern: Any, *, literal: bool) -> Any:
        if not literal:
            raise NotImplementedError(
                "str.contains with a regex is not implemented yet"
            )
        return self._expr._elementwise(partial(_call, "contains"), pattern)

    def ends_with(self, suffix: Any) -> Any:
        return self._expr._elementwise(partial(_call, "ends_with"), suffix)

    def starts_with(self, prefix: Any) -> Any:
        return self._expr._elementwise(partial(_call, "starts_with"), prefix)

    def len_chars(self) -> Any:
        return self._expr._elementwise(partial(_call, "char_length"))

    def replace_all(self, value: Any, pattern: str, *, literal: bool) -> Any:
        # Substrait's regexp_replace replaces every match unless told otherwise.
        function = "replace" if literal else "regexp_replace"
        return self._expr._elementwise(
            lambda expr, value: _call(function, expr, pattern, value), value
        )

    def strip_chars(self, characters: str | None) -> Any:
        chars = string.whitespace if characters is None else characters
        return self._expr._elementwise(lambda expr: _call("trim", expr, chars))

    def to_lowercase(self) -> Any:
        return self._expr._elementwise(partial(_call, "lower"))

    def to_uppercase(self) -> Any:
        return self._expr._elementwise(partial(_call, "upper"))

    pad_end = not_implemented()
    pad_start = not_implemented()
    replace = not_implemented()
    slice = not_implemented()
    split = not_implemented()
    strip_chars_end = not_implemented()
    strip_chars_start = not_implemented()
    to_date = not_implemented()
    to_datetime = not_implemented()
    to_time = not_implemented()
    to_titlecase = not_implemented()
    zfill = not_implemented()


class SubstraitDateTimeNamespace(DateTimeNamespace[SubstraitExpr]):
    def __init__(self, expr: SubstraitExpr) -> None:
        self._expr = expr

    convert_time_zone = not_implemented()
    date = not_implemented()
    day = not_implemented()
    hour = not_implemented()
    microsecond = not_implemented()
    millisecond = not_implemented()
    minute = not_implemented()
    month = not_implemented()
    nanosecond = not_implemented()
    offset_by = not_implemented()
    ordinal_day = not_implemented()
    replace_time_zone = not_implemented()
    second = not_implemented()
    timestamp = not_implemented()
    to_string = not_implemented()
    total_microseconds = not_implemented()
    total_milliseconds = not_implemented()
    total_minutes = not_implemented()
    total_nanoseconds = not_implemented()
    total_seconds = not_implemented()
    truncate = not_implemented()
    weekday = not_implemented()
    year = not_implemented()


class SubstraitSelector(  # type: ignore[misc]
    CompliantSelector["SubstraitLazyFrame", sub.Expr], SubstraitExpr
):
    def _to_expr(self) -> SubstraitExpr:
        return self._replace(self._call, self._window)


class SubstraitSelectorNamespace(
    CompliantSelectorNamespace["SubstraitLazyFrame", sub.Expr]
):
    @property
    def _selector(self) -> type[SubstraitSelector]:
        return SubstraitSelector

    def _iter_columns(self, df: Any, /) -> Any:
        return (sub.col(name) for name in df.columns)

    def _iter_schema(self, df: Any, /) -> Any:
        return iter(df.schema.items())

    def _iter_columns_dtypes(self, df: Any, /) -> Any:
        return ((sub.col(name), dtype) for name, dtype in df.schema.items())


class SubstraitNamespace(CompliantNamespace["SubstraitLazyFrame", SubstraitExpr]):
    _implementation = Implementation.UNKNOWN

    def __init__(self, *, version: Any) -> None:
        self._version = version

    @property
    def _expr(self) -> type[SubstraitExpr]:
        return SubstraitExpr

    @property
    def selectors(self) -> SubstraitSelectorNamespace:
        return SubstraitSelectorNamespace.from_namespace(self)

    def is_native(self, obj: Any, /) -> bool:
        return isinstance(obj, sub.DataFrame)

    def from_native(self, data: Any, /) -> SubstraitLazyFrame:
        if not self.is_native(data):
            raise TypeError(f"Unsupported type: {type(data).__name__!r}")
        return SubstraitLazyFrame(data, version=self._version)

    def lit(self, value: Any, dtype: Any) -> SubstraitExpr:
        def func(_df: Any) -> list[sub.Expr]:
            if dtype is None:
                return [_lit(value)]
            target = to_substrait_type(dtype)
            if value is None:
                return [sub.lit(None, target)]
            return [sub.lit(value).cast(target)]

        return SubstraitExpr(
            func,
            func,
            evaluate_output_names=lambda _df: ["literal"],
            alias_output_names=None,
            version=self._version,
        )

    def len(self) -> SubstraitExpr:
        return SubstraitExpr(
            lambda df: [df._add_measure(sub.f.count())],
            evaluate_output_names=lambda _df: ["len"],
            alias_output_names=None,
            version=self._version,
        )

    # -- horizontal -------------------------------------------------------
    def _horizontal(self, func: Any, *exprs: SubstraitExpr) -> SubstraitExpr:
        """Combine every output of ``exprs`` into one, named after the first."""

        def evaluate(df: Any, run: Any) -> Any:
            return [func([out for expr in exprs for out in run(expr, df)])]

        return SubstraitExpr(
            lambda df: evaluate(df, SubstraitExpr.__call__),
            lambda df: evaluate(df, SubstraitExpr._over_partition),
            evaluate_output_names=lambda df: exprs[0]._output_names(df)[:1],
            alias_output_names=None,
            version=self._version,
        )

    def all_horizontal(self, *exprs: Any, ignore_nulls: bool) -> Any:
        def func(cols: Any) -> sub.Expr:
            return reduce(
                and_, [_coalesce(c, True) if ignore_nulls else c for c in cols]
            )

        return self._horizontal(func, *exprs)

    def any_horizontal(self, *exprs: Any, ignore_nulls: bool) -> Any:
        def func(cols: Any) -> sub.Expr:
            return reduce(
                or_, [_coalesce(c, False) if ignore_nulls else c for c in cols]
            )

        return self._horizontal(func, *exprs)

    def coalesce(self, *exprs: Any) -> Any:
        return self._horizontal(lambda cols: _coalesce(*cols), *exprs)

    def max_horizontal(self, *exprs: Any) -> Any:
        return self._horizontal(partial(_ignoring_nulls, "greatest"), *exprs)

    def min_horizontal(self, *exprs: Any) -> Any:
        return self._horizontal(partial(_ignoring_nulls, "least"), *exprs)

    def sum_horizontal(self, *exprs: Any) -> Any:
        return self._horizontal(
            lambda cols: reduce(partial(_call, "add"), [_coalesce(c, 0) for c in cols]),
            *exprs,
        )

    def when_then(self, predicate: Any, then: Any, otherwise: Any = None) -> Any:
        others = [predicate] if otherwise is None else [predicate, otherwise]
        return self._horizontal(
            lambda cols: _when(cols[1], cols[0], *cols[2:]), then, *others
        )

    concat = not_implemented()
    concat_str = not_implemented()
    corr = not_implemented()
    cov = not_implemented()
    list = not_implemented()
    mean_horizontal = not_implemented()
    scan_csv = not_implemented()
    scan_parquet = not_implemented()
    struct = not_implemented()


class SubstraitGroupBy(CompliantGroupBy["SubstraitLazyFrame", SubstraitExpr]):
    def __init__(self, df: Any, keys: Any, /, *, drop_null_keys: bool) -> None:
        ns = df.__narwhals_namespace__()
        self._keys = df._evaluate(
            *(ns.col(key) if isinstance(key, str) else key for key in keys)
        )
        if drop_null_keys:
            not_null = reduce(and_, (key.is_not_null() for key in self._keys.values()))
            df = df._with_native(df.native.filter(not_null))
        self._compliant_frame = df

    def agg(self, *exprs: SubstraitExpr) -> Any:
        return self._compliant_frame._aggregate(self._keys, exprs)


_JOINS = {
    "inner": "inner",
    "left": "left",
    "full": "outer",
    "semi": "left_semi",
    "anti": "left_anti",
}


class SubstraitLazyFrame(
    CompliantLazyFrame[SubstraitExpr, sub.DataFrame, "nw.LazyFrame[sub.DataFrame]"]
):
    _implementation = Implementation.UNKNOWN

    def __init__(self, df: sub.DataFrame, *, version: Any) -> None:
        self._native_frame = df
        self._version = version
        self._cached_schema: dict[str, Any] | None = None
        # Aggregate calls collected while evaluating expressions for an aggregation.
        self._measures: list[sub.Expr] | None = None
        # Group keys, which expressions like `nw.all()` leave out.
        self._hidden: frozenset[str] = frozenset()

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
        """The outputs of ``exprs`` by name."""
        pairs = []
        for expr in exprs:
            df = self
            if self._hidden and expr._metadata.expansion_kind.is_multi_unnamed():
                df = self._without_hidden()
            pairs += [
                (name, native.alias(name))
                for name, native in zip(expr._output_names(df), expr(df))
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

    def filter(self, predicate: SubstraitExpr) -> Any:
        return self._with_native(self.native.filter(_single(predicate(self))))

    def _without_hidden(self) -> Any:
        """This frame as seen by expressions that must not expand to hidden columns."""
        df = self._with_native(self.native)
        df._measures = self._measures
        df._hidden = self._hidden
        df._cached_schema = {
            name: dtype
            for name, dtype in self.schema.items()
            if name not in self._hidden
        }
        return df

    def _add_measure(self, measure: sub.Expr) -> sub.Expr:
        if self._measures is None:
            raise NotImplementedError(
                "aggregations are only implemented in `select` and `group_by`"
            )
        self._measures.append(measure)
        return sub.col(f"measure_{len(self._measures) - 1}")

    def _aggregate(self, keys: dict[str, sub.Expr], exprs: Any) -> Any:
        """Group by ``keys`` and evaluate ``exprs`` over each group.

        An aggregate relation only holds plain aggregate calls. What an expression
        computes from their results, like the ``+ 1`` of ``sum(a) + 1``, goes into
        a projection on top.
        """
        context = self._with_native(self.native)
        context._measures = []
        context._hidden = frozenset(keys)
        outputs = context._evaluate(*exprs)
        check_column_names_are_unique([*keys, *outputs])
        # Without keys, some measure is needed to get the single row expected.
        measures = context._measures or ([] if keys else [sub.f.count()])
        aggregated = self.native.group_by(
            *(key.alias(f"key_{i}") for i, key in enumerate(keys.values()))
        ).agg(*(m.alias(f"measure_{i}") for i, m in enumerate(measures)))
        return self._with_native(
            aggregated.select(
                *(sub.col(f"key_{i}").alias(name) for i, name in enumerate(keys)),
                *outputs.values(),
            )
        )

    def aggregate(self, *exprs: SubstraitExpr) -> Any:
        return self._aggregate({}, exprs)

    def group_by(self, keys: Any, *, drop_null_keys: bool) -> SubstraitGroupBy:
        return SubstraitGroupBy(self, keys, drop_null_keys=drop_null_keys)

    def sort(self, *by: str, descending: Any, nulls_last: bool) -> Any:
        if not isinstance(descending, bool):
            descending = list(descending)
        return self._with_native(
            self.native.sort(*by, descending=descending, nulls_last=nulls_last)
        )

    def join(
        self, other: Any, *, how: str, left_on: Any, right_on: Any, suffix: str
    ) -> Any:
        # Join conditions refer to columns by name across both inputs, so give the
        # right ones names that cannot clash.
        prefix = "right_"
        while any(name.startswith(prefix) for name in self.columns):
            prefix = f"_{prefix}"
        renamed = {name: f"{prefix}{i}" for i, name in enumerate(other.columns)}
        right = other.native.select(
            *(sub.col(name).alias(new) for name, new in renamed.items())
        )
        if how == "cross":
            joined = self.native.cross_join(right)
        else:
            condition = reduce(
                and_,
                (
                    _call("equal", sub.col(left), sub.col(renamed[right_name]))
                    for left, right_name in zip(left_on, right_on, strict=True)
                ),
            )
            joined = self.native.join(right, condition, how=_JOINS[how])
        if how in ("semi", "anti"):
            return self._with_native(joined)

        # The right keys repeat the left ones, except in a full join.
        dropped = () if how in ("full", "cross") else right_on
        right_names = {
            new: f"{name}{suffix}" if name in self.columns else name
            for name, new in renamed.items()
            if name not in dropped
        }
        check_column_names_are_unique([*self.columns, *right_names.values()])
        return self._with_native(
            joined.select(
                *self.columns,
                *(sub.col(new).alias(name) for new, name in right_names.items()),
            )
        )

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

    drop_nulls = not_implemented()
    explode = not_implemented()
    head = not_implemented()
    join_asof = not_implemented()
    rename = not_implemented()
    sink_parquet = not_implemented()
    top_k = not_implemented()
    unique = not_implemented()
    unpivot = not_implemented()
    with_row_index = not_implemented()
