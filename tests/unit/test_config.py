import json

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


class TestOcrFallback:
    def test_textract_by_default(self):
        settings = Settings.from_env({})
        assert settings.ocr_fallback == "textract"
        assert settings.fallback_cooldown_seconds == 60
        assert settings.textract_region is None

    def test_options(self):
        env = {"OCR_FALLBACK": "None", "FALLBACK_COOLDOWN_SECONDS": "0", "TEXTRACT_REGION": "eu-west-1"}
        settings = Settings.from_env(env)
        assert (settings.ocr_fallback, settings.fallback_cooldown_seconds, settings.textract_region) == (
            "none",
            0,
            "eu-west-1",
        )

    def test_invalid(self):
        with pytest.raises(ConfigurationError):
            Settings.from_env({"OCR_FALLBACK": "tesseract"})
        with pytest.raises(ConfigurationError):
            Settings.from_env({"FALLBACK_COOLDOWN_SECONDS": "-1"})


@pytest.mark.parametrize("flag, expected", [("textract", "FallbackVisionModel"), ("none", "ClaudeVisionModel")])
def test_container_wires_the_fallback(monkeypatch, flag, expected):
    from entrypoints.bootstrap import Container

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    use_case = Container(Settings.from_env({"OCR_FALLBACK": flag})).process_file
    assert type(use_case._vision_model).__name__ == expected


class TestContentRouting:
    def test_defaults(self):
        settings = Settings.from_env({})
        assert (settings.content_routing, settings.chart_format) == ("auto", "table")

    def test_options(self):
        settings = Settings.from_env({"CONTENT_ROUTING": "Off", "CHART_FORMAT": "chartjs"})
        assert (settings.content_routing, settings.chart_format) == ("off", "chartjs")

    def test_invalid(self):
        with pytest.raises(ConfigurationError):
            Settings.from_env({"CONTENT_ROUTING": "smart"})
        with pytest.raises(ConfigurationError):
            Settings.from_env({"CHART_FORMAT": "png"})


@pytest.mark.parametrize("flag, expected", [("auto", "RoutedPdfLoader"), ("off", "PdfLoader")])
def test_container_wires_content_routing(flag, expected):
    from domain.models import FileType
    from entrypoints.bootstrap import Container

    loaders = Container(Settings.from_env({"CONTENT_ROUTING": flag})).loaders
    assert type(loaders[FileType.PDF]).__name__ == expected


def test_cli_plan_needs_no_api_key(tmp_path, monkeypatch, capsys):
    from entrypoints.cli import main
    from tests.factories import PdfPageSpec, make_rich_pdf, prose_lines

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    path = tmp_path / "doc.pdf"
    path.write_bytes(make_rich_pdf([PdfPageSpec(texts=prose_lines(10)), PdfPageSpec(images=[(0, 0, 612, 792)])]))

    assert main([str(path), "--plan"]) == 0
    text = capsys.readouterr().out
    assert "page 1  text     local" in text and "page 2  scanned  vision" in text

    assert main([str(path), "--plan", "--json", "--routing", "off"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert [u["route"] for u in plan["units"]] == ["vision", "vision"]
    assert plan["units"][0]["reason"] == "content routing is off"
