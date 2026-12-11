"""`GET /tenders` con `mode=semantic|hybrid` (ADR-017, T6.3): embedding finto, nessuna rete."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from openapi_schema_validator import OAS31Validator, oas31_format_checker
from sqlalchemy import Engine

from backend.api.deps import QueryEmbedder, get_query_embedder
from backend.domain import repository
from backend.domain.database import create_session_factory
from backend.domain.embeddings import EmbeddingSettings, content_hash, tender_text
from backend.tests.api_db import make_app, make_seeded_engine
from backend.tests.contract_utils import resolve
from backend.tests.embedding_helpers import DIMENSIONS, FakeEmbedder, vector_for

pytestmark = pytest.mark.contract

SETTINGS = EmbeddingSettings(
    url="http://embeddings.invalid/v1",
    model="fake-model",
    dimensions=DIMENSIONS,
    timeout_seconds=1.0,
    api_key=None,
    max_chars=2000,
    batch_size=8,
    query_instruction="",
    min_similarity=0.5,
)


def embed_all_but_one(engine: Engine) -> int:
    """Salva i vettori di tutte le gare del seed tranne una; restituisce l'id senza vettore."""
    with create_session_factory(engine)() as session:
        candidates = repository.list_embedding_candidates(
            session, "fake-model", DIMENSIONS, limit=1000
        )
        for candidate in candidates[1:]:
            text = tender_text(candidate.title, candidate.description, 2000)
            repository.save_tender_embedding(
                session,
                candidate.tender_id,
                model="fake-model",
                dimensions=DIMENSIONS,
                content_hash=content_hash(text),
                vector=vector_for(text),
            )
        session.commit()
        return candidates[0].tender_id


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = make_seeded_engine()
    yield eng
    eng.dispose()


@pytest.fixture
def embedder() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture
def client(engine: Engine, embedder: FakeEmbedder) -> TestClient:
    embed_all_but_one(engine)
    app = make_app(engine)
    query_embedder = QueryEmbedder(embedder, SETTINGS)
    app.dependency_overrides[get_query_embedder] = lambda: query_embedder
    return TestClient(app)


def assert_contract(spec: dict, response) -> None:  # noqa: ANN001
    media = spec["paths"]["/tenders"]["get"]["responses"][str(response.status_code)]
    schema = resolve(spec, media)["content"]["application/json"]["schema"]
    validator = OAS31Validator(schema, format_checker=oas31_format_checker)
    assert [e.message for e in validator.iter_errors(response.json())] == []


def test_semantic_results_have_similarity_and_conform(spec: dict, client: TestClient) -> None:
    response = client.get("/tenders", params={"q": "sicurezza", "mode": "semantic"})
    assert response.status_code == 200
    body = response.json()
    assert_contract(spec, response)
    assert body["total"] == len(body["items"]) > 0
    sims = [item["similarity"] for item in body["items"]]
    assert all(s >= 0.5 for s in sims) and sims == sorted(sims, reverse=True)
    assert {item["match"] for item in body["items"]} == {"semantic"}
    assert "not_embedded" in body


def test_text_mode_is_unchanged(spec: dict, client: TestClient) -> None:
    response = client.get("/tenders", params={"q": "cloud"})
    assert response.status_code == 200
    body = response.json()
    assert_contract(spec, response)
    assert "not_embedded" not in body
    assert all("similarity" not in item and "match" not in item for item in body["items"])


def test_hybrid_mode_and_not_embedded(spec: dict, engine: Engine, client: TestClient) -> None:
    semantic = client.get(
        "/tenders",
        params={
            "q": "sicurezza",
            "mode": "semantic",
            "include_discarded": True,
            "min_similarity": -1,
        },
    ).json()
    with create_session_factory(engine)() as session:
        total = repository.list_tenders(session, include_discarded=True).total
    assert semantic["total"] + semantic["not_embedded"] == total
    assert semantic["not_embedded"] == 1

    response = client.get("/tenders", params={"q": "sicurezza", "mode": "hybrid"})
    assert response.status_code == 200
    assert_contract(spec, response)
    assert {item["match"] for item in response.json()["items"]} <= {"semantic", "text", "both"}


def test_filters_and_sort_combine(client: TestClient) -> None:
    base = {"q": "sicurezza", "mode": "semantic", "min_similarity": -1}
    everything = client.get("/tenders", params=base).json()
    filtered = client.get("/tenders", params={**base, "min_score": 4}).json()
    assert filtered["total"] <= everything["total"]
    assert all(item["relevance_score"] >= 4 for item in filtered["items"])
    by_deadline = client.get("/tenders", params={**base, "sort": "deadline"}).json()
    assert by_deadline["total"] == everything["total"]
    paged = client.get("/tenders", params={**base, "page_size": 1, "page": 2}).json()
    assert paged["total"] == everything["total"] and len(paged["items"]) == 1


def test_query_vector_is_cached_between_pages(client: TestClient, embedder: FakeEmbedder) -> None:
    for page in (1, 2, 1):
        client.get("/tenders", params={"q": "sicurezza", "mode": "semantic", "page": page})
    assert embedder.query_calls == ["sicurezza"]


@pytest.mark.parametrize(
    "params",
    [
        {"mode": "semantic"},
        {"mode": "semantic", "q": "   "},
        {"mode": "hybrid"},
        {"mode": "inventato", "q": "x"},
        {"q": "x", "sort": "similarity"},
        {"q": "x", "min_similarity": 0.5},
        {"mode": "semantic", "q": "x", "min_similarity": 2},
    ],
)
def test_invalid_combinations_return_422(spec: dict, client: TestClient, params: dict) -> None:
    response = client.get("/tenders", params=params)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_error"


def test_service_not_configured_returns_503(spec: dict, engine: Engine) -> None:
    app = make_app(engine)
    app.dependency_overrides[get_query_embedder] = lambda: None
    response = TestClient(app).get("/tenders", params={"q": "x", "mode": "semantic"})
    assert response.status_code == 503
    assert response.json()["error"] == "semantic_search_unavailable"
    assert_contract(spec, response)
    # La ricerca per parole funziona comunque.
    assert TestClient(app).get("/tenders", params={"q": "x"}).status_code == 200


def test_service_down_returns_503_without_query_text(
    spec: dict, engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    app = make_app(engine)
    down = QueryEmbedder(FakeEmbedder(fail=True), SETTINGS)
    app.dependency_overrides[get_query_embedder] = lambda: down
    response = TestClient(app).get("/tenders", params={"q": "segretissimo", "mode": "hybrid"})
    assert response.status_code == 503
    assert_contract(spec, response)
    # Solo i log del backend (il client di test registra l'URL della richiesta).
    backend_logs = [r.getMessage() for r in caplog.records if r.name.startswith("backend")]
    assert backend_logs and not any("segretissimo" in message for message in backend_logs)


def test_detail_has_no_similarity(client: TestClient) -> None:
    item = client.get("/tenders", params={"q": "sicurezza", "mode": "semantic"}).json()["items"][0]
    detail = client.get(f"/tenders/{item['id']}").json()
    assert "similarity" not in detail and "match" not in detail
    assert {k: v for k, v in item.items() if k not in ("similarity", "match")} == detail


def test_real_dependency_is_none_without_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.api import deps

    monkeypatch.delenv("EMBEDDING_URL", raising=False)
    deps._query_embedder.cache_clear()
    assert deps.get_query_embedder() is None
    monkeypatch.setenv("EMBEDDING_URL", "ftp://non-valido")
    deps._query_embedder.cache_clear()
    assert deps.get_query_embedder() is None
    monkeypatch.setenv("EMBEDDING_URL", "http://embeddings.invalid/v1")
    deps._query_embedder.cache_clear()
    configured = deps.get_query_embedder()
    assert configured is not None and configured.settings.model == "qwen3-embedding:0.6b"
    deps._query_embedder.cache_clear()
