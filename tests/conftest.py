import os
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def fixtures_path() -> Path:
    default_path = Path(__file__).resolve().parents[1] / "fixtures"
    path = Path(os.environ.get("GWL_FIXTURES", default_path)).resolve()
    if not path.is_dir():
        pytest.skip(f"Fixture directory is unavailable: {path}")
    return path
