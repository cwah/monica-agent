"""Suite-wide guards."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _sample_seed(monkeypatch):
    """Tests run on the committed sample, never on a real household's
    `seed/private/` - its data would change what every planning test sees."""
    from monica.seed import loader

    monkeypatch.setattr(loader, "SEED_DIR", loader.SAMPLE_DIR)


@pytest.fixture(autouse=True)
def _no_page_fetches(monkeypatch):
    """The suite is offline: a PDF import must not reach the recipe site for its
    preview image. Tests of `ingestion/preview.py` pass their own getter."""
    from monica.ingestion import preview

    def offline(url):
        raise ConnectionError(f"tests are offline: {url}")

    monkeypatch.setattr(preview, "_http_get", offline)
