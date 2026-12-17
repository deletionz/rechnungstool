import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.main import create_app


@pytest.fixture
def config(tmp_path):
    return Config(data_dir=tmp_path, tz="Europe/Berlin")


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c
