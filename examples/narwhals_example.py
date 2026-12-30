# Example of the `substrait.narwhals` integration layer: drive Substrait plan
# construction through Narwhals (`nw.from_native`), so backend-agnostic Narwhals
# code compiles to a Substrait plan.
#
# For building plans directly (without Narwhals), see `dataframe_example.py`,
# which uses the Substrait-native DataFrame in `substrait.dataframe`.
#
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "narwhals==2.31.0",
#   "substrait[extensions] @ file:///${PROJECT_ROOT}/"
# ]
# ///

import narwhals as nw
from narwhals.typing import FrameT

import substrait.dataframe as sub


# Backend-agnostic: this function only knows about Narwhals.
def total_by_customer(orders: FrameT) -> FrameT:
    return (
        orders.filter(nw.col("amount") > 0)
        .group_by("customer")
        .agg(total=nw.col("amount").sum(), orders=nw.len())
        .sort("total", descending=True)
    )


orders = sub.read_named_table("orders", {"customer": sub.string, "amount": sub.fp64})

# `to_native()` gives back a `substrait.dataframe.DataFrame`.
result = total_by_customer(nw.from_native(orders)).to_native()

print(result.to_plan())
