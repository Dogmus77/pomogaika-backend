import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="session")
def catalogue() -> list[dict]:
    """Real rows from the live /search (see the fixture's _source), plus one synthetic row."""
    return json.loads((FIXTURES / "catalogue_sample.json").read_text())["wines"]
