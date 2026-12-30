"""The Narwhals integration layer for Substrait.

Installing this package registers it as a Narwhals plugin, so ``nw.from_native``
accepts a :class:`substrait.dataframe.DataFrame` and Narwhals code builds Substrait
plans on top of it. ``to_native()`` gives the Substrait DataFrame back.

The backend itself is in ``substrait.narwhals._plugin``, which is imported on demand
because Narwhals is not a dependency of this package.

Status: experimental -- it implements a subset of the Narwhals API.
"""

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
