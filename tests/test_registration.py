"""The enrichments register whatever is imported first: this package or Datasette.

Each case runs in a fresh interpreter, because import order only matters the first time.
"""

import subprocess
import sys
import textwrap

import pytest

CHECK = """
import asyncio

from datasette.app import Datasette
from datasette_enrichments import get_enrichments


async def main():
    ds = Datasette(memory=True)
    await ds.invoke_startup()
    print(" ".join(sorted(await get_enrichments(ds))))


asyncio.run(main())
"""

FIRST = {
    "package first": "import datasette_enrichments_mollusk\n",
    "a submodule first": "from datasette_enrichments_mollusk import _MolluskEnrichment\n",
    "datasette first": "import datasette.app\nimport datasette_enrichments_mollusk\n",
}


@pytest.mark.parametrize("first", FIRST.values(), ids=FIRST.keys())
def test_enrichments_registered_whatever_is_imported_first(first):
    code = textwrap.dedent(first) + CHECK
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    names = out.stdout.split()
    assert "mollusk-geocode" in names
    assert "mollusk-reverse-geocode" in names
