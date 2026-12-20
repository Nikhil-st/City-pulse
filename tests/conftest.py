import time

import pytest
from fastapi.testclient import TestClient

from citypulse.api import Settings, create_app
from citypulse.core import City


@pytest.fixture
def city():
    return City(":memory:")


def run(city: City, seconds: float, start: float | None = None, step: float = 5.0) -> float:
    now = start or time.time()
    for _ in range(int(seconds / step)):
        now += step
        city.tick(now)
    return now


@pytest.fixture
def client(city):
    s = Settings()
    s.run_loop = False
    s.operator_token = None
    s.ingest_key = None
    with TestClient(create_app(s, city)) as c:
        yield c
