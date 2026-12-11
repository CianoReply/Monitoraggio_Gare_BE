"""Calcolo dei vettori nella pipeline e comando di ricalcolo (ADR-017, T6.2). Nessuna rete."""

import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy import Engine, StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.domain import repository
from backend.domain.database import create_session_factory
from backend.domain.embeddings import EmbeddingSettings
from backend.domain.models import Base, RunStatus, TenderEmbedding
from backend.domain.schemas import TenderCreate, TenderEvaluation
from backend.ingestion import embeddings as step
from backend.ingestion.pipeline import PipelineDeps, run_daily_ingestion
from backend.tests.embedding_helpers import DIMENSIONS, FakeEmbedder

SECRET_TITLE = "Servizi SOC per la Regione Segreta"


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def factory(engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(engine)


def add_tenders(factory: sessionmaker[Session], count: int, title: str = SECRET_TITLE) -> list[int]:
    ids = []
    with factory() as session:
        for n in range(count):
            tender, _ = repository.upsert_tender(
                session,
                TenderCreate(
                    publication_number=f"{n}-2026",
                    title=f"{title} {n}",
                    description="Monitoraggio delle minacce",
                    buyer_name="Ente",
                    cpv_codes=["72000000"],
                    notice_type="cn-standard",
                    publication_date=date(2026, 10, 1),
                    ted_url="https://example.invalid",
                ),
                TenderEvaluation(3, True),
            )
            ids.append(tender.id)
        session.commit()
    return ids


def stored(factory: sessionmaker[Session]) -> list[TenderEmbedding]:
    with factory() as session:
        return list(session.scalars(select(TenderEmbedding).order_by(TenderEmbedding.tender_id)))


def run(factory: sessionmaker[Session], embedder: FakeEmbedder, **kw: Any) -> step.EmbeddingSummary:
    return step.embed_missing(factory, embedder, max_chars=2000, batch_size=2, **kw)


def test_computes_missing_vectors_in_batches_with_model_and_dimension(
    factory: sessionmaker[Session],
) -> None:
    ids = add_tenders(factory, 5)
    embedder = FakeEmbedder()
    summary = run(factory, embedder)
    assert (summary.computed, summary.remaining, summary.stopped_by_error) == (5, 0, False)
    assert [len(call) for call in embedder.document_calls] == [2, 2, 1]
    rows = stored(factory)
    assert [r.tender_id for r in rows] == ids
    assert {(r.model, r.dimensions) for r in rows} == {("fake-model", DIMENSIONS)}


def test_second_run_skips_up_to_date_and_recomputes_changed_text(
    factory: sessionmaker[Session],
) -> None:
    ids = add_tenders(factory, 3)
    run(factory, FakeEmbedder())
    with factory() as session:  # una rettifica cambia il titolo
        tender = repository.get_tender(session, ids[1])
        assert tender is not None
        tender.title = "Titolo rettificato"
        session.commit()
    embedder = FakeEmbedder()
    summary = run(factory, embedder)
    assert (summary.computed, summary.skipped_up_to_date) == (1, 2)
    assert embedder.document_calls == [["Titolo rettificato\n\nMonitoraggio delle minacce"]]


def test_rebuild_and_limit(factory: sessionmaker[Session]) -> None:
    add_tenders(factory, 5)
    assert run(factory, FakeEmbedder(), limit=3).computed == 3
    assert run(factory, FakeEmbedder()).computed == 2
    assert run(factory, FakeEmbedder(), rebuild=True).computed == 5
    with pytest.raises(ValueError):
        step.embed_missing(factory, FakeEmbedder(), max_chars=0, batch_size=1)


def test_service_down_stops_without_raising_and_next_run_completes(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    add_tenders(factory, 3)
    caplog.set_level(logging.INFO)
    summary = run(factory, FakeEmbedder(fail=True))
    assert summary.stopped_by_error and summary.computed == 0 and summary.remaining == 3
    assert stored(factory) == []
    # Nessun contenuto delle gare nei log.
    assert "Segreta" not in caplog.text and "minacce" not in caplog.text
    assert "Ripresi al prossimo giro" in caplog.text

    later = run(factory, FakeEmbedder())
    assert (later.computed, later.remaining) == (3, 0)


def test_failure_after_first_batch_keeps_saved_batches(factory: sessionmaker[Session]) -> None:
    add_tenders(factory, 4)
    embedder = FakeEmbedder()
    original = embedder.embed_documents
    calls = {"n": 0}

    def flaky(texts: list[str]) -> list[list[float]]:
        calls["n"] += 1
        if calls["n"] == 2:
            embedder.fail = True
        try:
            return original(texts)
        finally:
            embedder.fail = False

    embedder.embed_documents = flaky  # type: ignore[method-assign]
    summary = run(factory, embedder)
    assert (summary.computed, summary.remaining, summary.stopped_by_error) == (2, 2, True)


def settings() -> EmbeddingSettings:
    return EmbeddingSettings(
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


def test_embed_after_ingestion_never_raises(factory: sessionmaker[Session]) -> None:
    add_tenders(factory, 2)
    assert step.embed_after_ingestion(factory, None) is None  # non configurato: saltato

    class Broken(FakeEmbedder):
        def embed_documents(self, texts):  # noqa: ANN001, ANN201
            raise RuntimeError("errore inatteso")

    assert step.embed_after_ingestion(factory, settings(), Broken()) is None
    summary = step.embed_after_ingestion(factory, settings(), FakeEmbedder())
    assert summary is not None and summary.computed == 2


# --- Nel job giornaliero ---


def notice(number: str) -> dict[str, Any]:
    return {
        "publication-number": number,
        "notice-title": {"ita": f"Servizi SOC {number}"},
        "description-proc": {"ita": "Monitoraggio della sicurezza"},
        "buyer-name": {"ita": ["Comune di Prova"]},
        "buyer-country": ["ITA"],
        "classification-cpv": ["72000000"],
        "notice-type": "cn-standard",
        "publication-date": "2026-10-14+02:00",
        "links": {"html": {"ITA": f"https://ted.europa.eu/it/notice/-/detail/{number}"}},
    }


def deps(factory: sessionmaker[Session], embedder: FakeEmbedder) -> PipelineDeps:
    return PipelineDeps(
        session_factory=factory,
        fetch_notices=lambda day: [notice("100001-2026"), notice("100002-2026")],
        lookup=lambda identifier: None,
        process_documents=lambda *a, **k: None,
        now=lambda: datetime(2026, 10, 15, 8, 0, tzinfo=UTC),
        embed_step=lambda f: step.embed_after_ingestion(f, settings(), embedder),
    )


def test_daily_run_succeeds_and_computes_vectors(factory: sessionmaker[Session]) -> None:
    summary = run_daily_ingestion(date(2026, 10, 14), deps(factory, FakeEmbedder()))
    assert summary.status is RunStatus.SUCCESS and summary.new_count == 2
    assert len(stored(factory)) == 2


def test_daily_run_succeeds_when_embedding_service_is_down(
    factory: sessionmaker[Session],
) -> None:
    summary = run_daily_ingestion(date(2026, 10, 14), deps(factory, FakeEmbedder(fail=True)))
    assert summary.status is RunStatus.SUCCESS and summary.new_count == 2
    assert stored(factory) == []
    # Giro successivo (altro giorno): le gare rimaste senza vettore sono completate.
    run_daily_ingestion(date(2026, 10, 13), deps(factory, FakeEmbedder()))
    assert len(stored(factory)) == 2


def test_daily_run_succeeds_when_embed_step_raises(factory: sessionmaker[Session]) -> None:
    def boom(_: sessionmaker[Session]) -> None:
        raise RuntimeError("inatteso")

    broken = deps(factory, FakeEmbedder())
    broken.embed_step = boom
    assert run_daily_ingestion(date(2026, 10, 14), broken).status is RunStatus.SUCCESS


def test_default_step_is_skipped_without_configuration(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.ingestion import pipeline

    monkeypatch.delenv("EMBEDDING_URL", raising=False)
    assert pipeline.default_embed_step(factory) is None
    monkeypatch.setenv("EMBEDDING_URL", "ftp://non-valido")
    assert pipeline.default_embed_step(factory) is None


# --- Comando ---


def test_command_without_configuration_returns_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_URL", raising=False)
    assert step.main([]) == 2
    monkeypatch.setenv("EMBEDDING_URL", "ftp://non-valido")
    assert step.main([]) == 2


def test_command_computes_vectors(
    factory: sessionmaker[Session], engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_tenders(factory, 3)
    monkeypatch.setenv("EMBEDDING_URL", "http://embeddings.invalid/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "fake-model")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", str(DIMENSIONS))
    monkeypatch.setattr("backend.domain.database.create_db_engine", lambda url=None: engine)
    monkeypatch.setattr(step, "HttpEmbedder", lambda s: _Closable())
    with factory() as session:  # un vettore di un vecchio modello, da cancellare
        repository.save_tender_embedding(
            session, 1, model="vecchio", dimensions=2, content_hash="h", vector=[1.0, 0.0]
        )
        session.commit()
    assert step.main(["--delete-other-models"]) == 0
    assert {r.model for r in stored(factory)} == {"fake-model"}
    assert len(stored(factory)) == 3


class _Closable(FakeEmbedder):
    def close(self) -> None:
        pass
