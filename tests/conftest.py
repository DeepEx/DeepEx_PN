import pathlib
import sys

import pytest


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nessun test chiama la BCE: il servizio risulta irraggiungibile se il test non lo simula."""
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "app"))
    import ecb

    def offline(url):
        raise OSError("rete disattivata nei test")
    monkeypatch.setattr(ecb, "fetch", offline)
