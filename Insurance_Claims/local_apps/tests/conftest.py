import pytest
from claims_core.storage import get_store
from client_portal import rate_limit


@pytest.fixture
def local_store(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMS_STORE", "local")
    monkeypatch.setenv("CLAIMS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BACKEND", "local")
    monkeypatch.delenv("CLAIMS_EVIDENCE_BUCKET", raising=False)
    monkeypatch.delenv("CLAIMS_GCS_BUCKET", raising=False)
    get_store.cache_clear()
    yield get_store()
    get_store.cache_clear()


@pytest.fixture(autouse=True)
def reset_rate_limits():
    rate_limit.session_limiter.reset()
    rate_limit.message_limiter.reset()
    yield
