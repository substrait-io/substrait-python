import substrait.narwhals
from substrait.builders.extended_expression import column
from substrait.narwhals.dataframe import DataFrame
from substrait.narwhals.expression import Expression

__all__ = ["DataFrame", "Expression"]


def col(name: str) -> Expression:
    """Column selection."""
    return Expression(column(name))


# TODO handle str_as_lit argument
def parse_into_expr(expr, str_as_lit: bool):
    return expr._to_compliant_expr(substrait.narwhals)


# -- Narwhals plugin entry point ----------------------------------------------
# Lets `nw.from_native` accept a `substrait.dataframe.DataFrame`. The backend is
# imported on demand because Narwhals is not a dependency of this package.
NATIVE_PACKAGE = "substrait"

_executor = None


def set_executor(executor) -> None:
    """Register the engine behind ``LazyFrame.collect``: ``Plan -> pyarrow.Table``."""
    global _executor
    _executor = executor


def _execute(plan):
    if _executor is None:
        raise RuntimeError(
            "Substrait plans need an engine to run; register one with "
            "substrait.narwhals.set_executor(...)"
        )
    return _executor(plan)


def is_native(native_object) -> bool:
    from substrait.dataframe import DataFrame as NativeDataFrame

    return isinstance(native_object, NativeDataFrame)


def __narwhals_namespace__(version):
    from substrait.narwhals._plugin import SubstraitNamespace

    return SubstraitNamespace(version=version)
