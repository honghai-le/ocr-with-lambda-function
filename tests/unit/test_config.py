import pytest

from infrastructure.config import ConfigurationError, Settings
from infrastructure.secrets import resolve_api_key


class TestModelFeatureFlag:
    def test_defaults_to_opus(self):
        settings = Settings.from_env({})
        assert (settings.model_flag, settings.model_id) == ("opus", "claude-opus-5-5")
        assert settings.effort == "medium"
        assert settings.enable_fallback is True

    def test_sonnet_flag(self):
        assert Settings.from_env({"OCR_MODEL": " Sonnet "}).model_id == "claude-sonnet-5-5"

    def test_model_id_override_per_alias(self):
        env = {"OCR_MODEL": "sonnet", "CLAUDE_SONNET_MODEL_ID": "claude-sonnet-next"}
        assert Settings.from_env(env).model_id == "claude-sonnet-next"

    def test_invalid_values(self):
        with pytest.raises(ConfigurationError):
            Settings.from_env({"OCR_MODEL": "haiku"})
        with pytest.raises(ConfigurationError):
            Settings.from_env({"CLAUDE_EFFORT": "extreme"})
        with pytest.raises(ConfigurationError):
            Settings.from_env({"PDF_PAGES_PER_CHUNK": "0"})

    def test_bool_flag(self):
        assert Settings.from_env({"CLAUDE_ENABLE_FALLBACK": "false"}).enable_fallback is False


class FakeSecrets:
    def __init__(self, value):
        self.value = value

    def get_secret_value(self, SecretId):
        return {"SecretString": self.value}


def test_api_key_from_secret(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert resolve_api_key("arn:secret", FakeSecrets("sk-raw\n")) == "sk-raw"
    assert resolve_api_key("arn:secret", FakeSecrets('{"ANTHROPIC_API_KEY": "sk-json"}')) == "sk-json"
    assert resolve_api_key(None, FakeSecrets("unused")) is None


def test_env_key_takes_precedence(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env")
    assert resolve_api_key("arn:secret", FakeSecrets("sk-raw")) is None
