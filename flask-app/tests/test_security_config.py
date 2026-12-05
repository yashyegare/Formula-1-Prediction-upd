"""Production-only guards: session key and dev CORS origins."""
import pytest

import security

PROD_SIGNALS = [("APP_ENV", "production"), ("K_SERVICE", "f1-api"), ("RENDER", "true")]


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("APP_ENV", "K_SERVICE", "RENDER", "SECRET_KEY", "CORS_ORIGINS"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize("name,value", PROD_SIGNALS)
def test_production_is_detected(clean_env, name, value):
    clean_env.setenv(name, value)
    assert security.is_production()


def test_development_by_default(clean_env):
    assert not security.is_production()


def test_production_refuses_to_start_without_secret_key(clean_env):
    clean_env.setenv("K_SERVICE", "f1-api")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        security.get_secret_key()


def test_production_uses_the_configured_key(clean_env):
    clean_env.setenv("K_SERVICE", "f1-api")
    clean_env.setenv("SECRET_KEY", "configured")
    assert security.get_secret_key() == "configured"


def test_development_falls_back_to_a_random_key(clean_env):
    assert len(security.get_secret_key()) == 64


def test_localhost_origins_are_dev_only(clean_env):
    clean_env.setenv("CORS_ORIGINS", "https://app.example")
    assert "http://localhost:3000" in security.get_allowed_origins()
    clean_env.setenv("APP_ENV", "production")
    assert security.get_allowed_origins() == ["https://app.example"]
