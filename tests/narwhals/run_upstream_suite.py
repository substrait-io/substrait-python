"""Run Narwhals' own test suite against the ``substrait.narwhals`` plugin.

    uv run --group narwhals tests/narwhals/run_upstream_suite.py
    uv run --group narwhals tests/narwhals/run_upstream_suite.py --update
    uv run --group narwhals tests/narwhals/run_upstream_suite.py -k join -x

The tests are not part of the Narwhals package, so this fetches the repository at the
tag of the installed version. Tests listed in ``known_failures.txt`` are expected to
fail; the run is red when any other test fails, or when a listed one passes.
``--update`` rewrites the list from a full run. Other arguments go to pytest.
"""

import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECKOUTS = HERE.parents[1] / ".narwhals"
REPOSITORY = "https://github.com/narwhals-dev/narwhals"


def checkout() -> Path:
    tag = f"v{version('narwhals')}"
    path = CHECKOUTS / tag
    if not path.exists():
        # Clone under another name first: an interrupted clone must not look complete.
        partial = CHECKOUTS / f"{tag}.partial-{os.getpid()}"
        subprocess.run(
            ["git", "-c", "advice.detachedHead=false", "clone", "--quiet"]
            + ["--depth=1", f"--branch={tag}", REPOSITORY, str(partial)],
            check=True,
        )
        partial.rename(path)
    return path


def main(args: list[str]) -> int:
    if "--update" in args:
        if len(args) > 1:
            raise SystemExit(
                "--update needs a full run, so it takes no other arguments"
            )
        args = ["--update-known-failures", "--tb=no"]
    command = [sys.executable, "-m", "pytest", "tests", "-q"]
    command += ["-p", "upstream_suite_plugin", "--use-external-constructor", *args]
    env = {**os.environ, "PYTHONPATH": str(HERE)}
    return subprocess.run(command, cwd=checkout(), env=env, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
