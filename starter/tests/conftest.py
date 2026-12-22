import importlib
import sys

import pytest
from fastapi.testclient import TestClient

sys.dont_write_bytecode = True

from provider import mock_provider
from service import app as service_app
from wrapper.state import SubmissionStore


@pytest.fixture
def provider():
    mock_provider.reset_state()
    with TestClient(mock_provider.app, base_url="http://provider") as client:
        yield client


@pytest.fixture
def service(provider, monkeypatch):
    monkeypatch.setattr(service_app, "http", provider)
    monkeypatch.setattr(service_app, "PROVIDER_URL", "http://provider")
    service_app.LEDGER.clear()
    # raising=False: the original service has no SUBMISSIONS, and the regression tests must run on it too.
    monkeypatch.setattr(service_app, "SUBMISSIONS", SubmissionStore(), raising=False)
    return TestClient(service_app.app, raise_server_exceptions=False)


@pytest.fixture
def wrapper(provider, monkeypatch):
    wrapper_app = importlib.reload(importlib.import_module("wrapper.app"))
    monkeypatch.setattr(wrapper_app, "http", provider)
    monkeypatch.setattr(wrapper_app, "PROVIDER_URL", "http://provider")
    return TestClient(wrapper_app.app, raise_server_exceptions=False)
