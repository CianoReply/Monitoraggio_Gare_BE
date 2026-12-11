"""Test del client e della configurazione dei vettori (ADR-017). Nessuna rete (MockTransport)."""

import json
import math
from pathlib import Path

import httpx
import pytest

from backend.domain.config import ConfigError
from backend.domain.embeddings import (
    DEFAULT_MODEL,
    EmbeddingError,
    EmbeddingSettings,
    HttpEmbedder,
    check_vectors,
    content_hash,
    cosine_similarity,
    load_embedding_settings,
    query_text,
    tender_text,
    validate_model_name,
)

URL = "http://embeddings.invalid/v1"


def make_settings(**overrides: object) -> EmbeddingSettings:
    values: dict[str, object] = {
        "url": URL,
        "model": "test-model",
        "dimensions": 3,
        "timeout_seconds": 1.0,
        "api_key": None,
        "max_chars": 50,
        "batch_size": 4,
        "query_instruction": "Find tenders",
        "min_similarity": 0.5,
    }
    values.update(overrides)
    return EmbeddingSettings(**values)  # type: ignore[arg-type]


def make_embedder(handler, **overrides: object) -> HttpEmbedder:  # noqa: ANN001
    settings = make_settings(**overrides)
    return HttpEmbedder(settings, httpx.Client(transport=httpx.MockTransport(handler)))


def ok_response(request: httpx.Request, dims: int = 3) -> httpx.Response:
    inputs = json.loads(request.content)["input"]
    # Ordine volutamente invertito: il client riordina per `index`.
    data = [{"index": i, "embedding": [float(i + 1)] * dims} for i in reversed(range(len(inputs)))]
    return httpx.Response(200, json={"data": data})


# --- Testo e impronta ---


def test_tender_text_joins_title_and_description_and_truncates() -> None:
    assert (
        tender_text("  Servizi   SOC ", "Monitoraggio\n24/7", 100)
        == "Servizi SOC\n\nMonitoraggio 24/7"
    )
    assert tender_text("Titolo", None, 100) == "Titolo"
    assert tender_text("Titolo", "   ", 100) == "Titolo"
    assert tender_text("x" * 30, "y" * 30, 20) == "x" * 20


def test_content_hash_changes_with_text() -> None:
    assert content_hash("a") == content_hash("a")
    assert content_hash("a") != content_hash("b")
    assert len(content_hash("a")) == 64


def test_query_text_adds_instruction_only_when_configured() -> None:
    assert query_text(" cyber  security ", "Find tenders", 100) == (
        "Instruct: Find tenders\nQuery:cyber security"
    )
    assert query_text("cybersecurity", "", 100) == "cybersecurity"
    assert query_text("abcdef", "", 3) == "abc"


def test_validate_model_name() -> None:
    assert validate_model_name("qwen3-embedding:0.6b") == "qwen3-embedding:0.6b"
    for bad in ("", "x'; DROP TABLE tenders; --", "a b", "x" * 201):
        with pytest.raises(ConfigError):
            validate_model_name(bad)


def test_cosine_similarity() -> None:
    assert cosine_similarity([1, 0], [1, 0]) == pytest.approx(1.0)
    assert cosine_similarity([1, 0], [0, 1]) == pytest.approx(0.0)
    assert cosine_similarity([1, 0], [-1, 0]) == pytest.approx(-1.0)
    assert cosine_similarity([0, 0], [1, 0]) == 0.0


def test_check_vectors_rejects_wrong_count_dimension_and_non_finite() -> None:
    assert check_vectors([[1.0, 2.0]], 1, 2) == [[1.0, 2.0]]
    with pytest.raises(EmbeddingError):
        check_vectors([[1.0, 2.0]], 2, 2)
    with pytest.raises(EmbeddingError):
        check_vectors([[1.0]], 1, 2)
    with pytest.raises(EmbeddingError):
        check_vectors([[1.0, math.nan]], 1, 2)


# --- Configurazione ---


def test_settings_are_off_without_url() -> None:
    assert load_embedding_settings({}) is None
    assert load_embedding_settings({"EMBEDDING_URL": "  "}) is None


def test_settings_defaults_use_qwen3_from_config_toml() -> None:
    settings = load_embedding_settings({"EMBEDDING_URL": "http://localhost:11434/v1/"})
    assert settings is not None
    assert settings.url == "http://localhost:11434/v1"
    assert settings.model == DEFAULT_MODEL == "qwen3-embedding:0.6b"
    assert settings.dimensions == 1024
    assert settings.query_instruction  # Qwen3 vuole l'istruzione nelle query
    assert settings.api_key is None
    assert -1 <= settings.min_similarity <= 1


def test_settings_bge_m3_has_no_instruction() -> None:
    settings = load_embedding_settings(
        {"EMBEDDING_URL": "http://localhost:11434/v1", "EMBEDDING_MODEL": "bge-m3"}
    )
    assert settings is not None and settings.query_instruction == ""


@pytest.mark.parametrize(
    "env",
    [
        {"EMBEDDING_URL": "ftp://host/v1"},
        {"EMBEDDING_URL": "file:///etc/passwd"},
        {"EMBEDDING_URL": "http://h/v1", "EMBEDDING_DIMENSIONS": "abc"},
        {"EMBEDDING_URL": "http://h/v1", "EMBEDDING_DIMENSIONS": "0"},
        {"EMBEDDING_URL": "http://h/v1", "EMBEDDING_DIMENSIONS": "4096"},
        {"EMBEDDING_URL": "http://h/v1", "EMBEDDING_TIMEOUT": "0"},
        {"EMBEDDING_URL": "http://h/v1", "EMBEDDING_MODEL": "bad model"},
    ],
)
def test_invalid_settings_raise_config_error(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_embedding_settings(env)


def test_unknown_model_uses_default_threshold(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        "[embeddings]\nmax_chars = 10\nbatch_size = 2\ndefault_min_similarity = 0.3\n"
    )
    settings = load_embedding_settings(
        {"EMBEDDING_URL": "http://h/v1", "EMBEDDING_MODEL": "altro"}, config
    )
    assert settings is not None
    assert (settings.min_similarity, settings.query_instruction, settings.max_chars) == (
        0.3,
        "",
        10,
    )


def test_missing_section_or_threshold_raise(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text("[filters]\n")
    with pytest.raises(ConfigError):
        load_embedding_settings({"EMBEDDING_URL": "http://h/v1"}, config)
    config.write_text("[embeddings]\nmax_chars = 10\nbatch_size = 2\n")
    with pytest.raises(ConfigError):
        load_embedding_settings({"EMBEDDING_URL": "http://h/v1"}, config)


# --- Client HTTP ---


def test_embed_documents_posts_to_configured_url_and_keeps_order() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return ok_response(request)

    embedder = make_embedder(handler)
    vectors = embedder.embed_documents(["primo", "secondo testo molto lungo " * 10])
    assert vectors == [[1.0, 1.0, 1.0], [2.0, 2.0, 2.0]]
    body = json.loads(seen[0].content)
    assert str(seen[0].url) == f"{URL}/embeddings"
    assert body["model"] == "test-model"
    assert all(len(text) <= 50 for text in body["input"])
    assert "authorization" not in seen[0].headers
    assert embedder.embed_documents([]) == []


def test_embed_query_sends_instruction_and_api_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return ok_response(request)

    settings = make_settings(api_key="segreto")
    embedder = HttpEmbedder(settings)
    embedder._client = httpx.Client(  # stesso header del client vero, trasporto finto
        transport=httpx.MockTransport(handler), headers=embedder._client.headers
    )
    assert embedder.embed_query("cybersecurity") == [1.0, 1.0, 1.0]
    assert json.loads(seen[0].content)["input"] == ["Instruct: Find tenders\nQuery:cybersecurity"]
    assert seen[0].headers["authorization"] == "Bearer segreto"


@pytest.mark.parametrize(
    ("handler", "message"),
    [
        (lambda r: httpx.Response(500, text="Titolo segreto"), "HTTP 500"),
        (lambda r: httpx.Response(200, text="non json"), "non valida"),
        (lambda r: httpx.Response(200, json={"data": [{"index": 0}]}), "non valida"),
        (lambda r: ok_response(r, dims=2), "2 valori"),
    ],
)
def test_bad_responses_raise_embedding_error_without_content(handler, message: str) -> None:  # noqa: ANN001
    embedder = make_embedder(handler)
    with pytest.raises(EmbeddingError) as info:
        embedder.embed_documents(["Servizi SOC per la Regione"])
    assert message in str(info.value)
    assert "SOC" not in str(info.value) and "segreto" not in str(info.value)


def test_timeout_and_connection_errors_raise_embedding_error() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("lento", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("rifiutata", request=request)

    with pytest.raises(EmbeddingError, match="tempo scaduto"):
        make_embedder(timeout).embed_query("x")
    with pytest.raises(EmbeddingError, match="ConnectError"):
        make_embedder(refused).embed_query("x")


def test_redirects_are_not_followed() -> None:
    embedder = make_embedder(
        lambda r: httpx.Response(302, headers={"location": "http://altro.invalid/"})
    )
    with pytest.raises(EmbeddingError, match="HTTP 302"):
        embedder.embed_query("x")


def test_real_client_has_timeout_and_no_redirects() -> None:
    embedder = HttpEmbedder(make_settings(timeout_seconds=7.0))
    assert embedder._client.timeout.read == 7.0
    assert embedder._client.follow_redirects is False
    assert (embedder.model, embedder.dimensions) == ("test-model", 3)
    embedder.close()
