from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_weather_db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test away from the real runtime database."""
    monkeypatch.setenv("BIELSKO_WEATHER_DB_PATH", str(tmp_path / "weather.sqlite3"))
