from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from generation_server import product_analysis


@pytest.fixture(autouse=True)
def _no_live_product_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never call the real vision model from tests; tests opt in with their own stub."""

    monkeypatch.setattr(product_analysis, "_build_client", lambda _settings: None)
