"""Ricerca per significato nel repository (ADR-017), su SQLite con embedding finto."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.domain import repository
from backend.domain.embeddings import content_hash, tender_text
from backend.domain.models import Report, TenderEmbedding
from backend.domain.repository import InvalidQueryError, search_tenders
from backend.domain.schemas import TenderEvaluation
from backend.tests.domain.conftest import make_tender
from backend.tests.embedding_helpers import DIMENSIONS, vector_for

MODEL = "fake-model"


def add(
    session: Session,
    number: str,
    title: str,
    description: str | None = None,
    *,
    score: int = 3,
    embed: bool = True,
    model: str = MODEL,
    discard: str | None = None,
    **fields: object,
) -> int:
    tender, _ = repository.upsert_tender(
        session,
        make_tender(publication_number=number, title=title, description=description, **fields),
        TenderEvaluation(score, score >= 3 and discard is None, discard),
    )
    if embed:
        text = tender_text(title, description, 2000)
        repository.save_tender_embedding(
            session,
            tender.id,
            model=model,
            dimensions=DIMENSIONS,
            content_hash=content_hash(text),
            vector=vector_for(text),
        )
    return tender.id


@pytest.fixture
def data(session: Session) -> dict[str, int]:
    ids = {
        "soc": add(session, "1-2026", "Servizi SOC", "Monitoraggio delle minacce", score=2),
        "privacy": add(session, "2-2026", "Protezione dei dati personali", None, score=4),
        "cloud": add(session, "3-2026", "Migrazione al cloud", "Datacenter regionale", score=5),
        "mensa": add(session, "4-2026", "Servizio mensa", None, score=1),
        "pending": add(session, "5-2026", "Centro SOC regionale", None, score=3, embed=False),
    }
    session.commit()
    return ids


def search(session: Session, query: str, **kw: object) -> repository.TenderPage:
    params: dict[str, object] = {"model": MODEL, "min_similarity": 0.5, "q": query, **kw}
    return search_tenders(session, query_vector=vector_for(query), **params)  # type: ignore[arg-type]


def ids_of(page: repository.TenderPage) -> list[int]:
    return [row.tender.id for row in page.items]


def test_cybersecurity_finds_soc_and_data_protection(
    session: Session, data: dict[str, int]
) -> None:
    page = search(session, "cybersecurity")
    assert set(ids_of(page)) == {data["soc"], data["privacy"]}
    assert page.total == 2
    assert all(row.similarity is not None and row.similarity >= 0.5 for row in page.items)
    assert all(row.match == "semantic" for row in page.items)
    # Il testo esatto "cybersecurity" non compare in nessuna gara: la ricerca per parole non trova.
    assert repository.list_tenders(session, q="cybersecurity").total == 0


def test_results_are_ordered_by_similarity_then_score(
    session: Session, data: dict[str, int]
) -> None:
    page = search(session, "sicurezza SOC minacce cloud")
    sims = [row.similarity for row in page.items]
    assert sims == sorted(sims, reverse=True)  # type: ignore[type-var]
    # SOC e protezione dei dati hanno la stessa somiglianza: prima il punteggio più alto (4 > 2).
    assert ids_of(page)[:2] == [data["privacy"], data["soc"]]


def test_tender_without_vector_is_counted_not_hidden(
    session: Session, data: dict[str, int]
) -> None:
    page = search(session, "cybersecurity")
    assert data["pending"] not in ids_of(page)
    assert page.not_embedded == 1


def test_hybrid_includes_text_matches_without_vector(
    session: Session, data: dict[str, int]
) -> None:
    page = search(session, "SOC", mode="hybrid")
    by_id = {row.tender.id: row for row in page.items}
    assert by_id[data["pending"]].match == "text"
    assert by_id[data["pending"]].similarity is None
    assert by_id[data["soc"]].match == "both"
    assert page.not_embedded == 0
    # RRF: la gara trovata in entrambi i modi è prima.
    assert page.items[0].tender.id == data["soc"]


def test_hybrid_requires_q(session: Session, data: dict[str, int]) -> None:
    with pytest.raises(InvalidQueryError):
        search(session, "cybersecurity", mode="hybrid", q=None)


def test_threshold_controls_the_result_set(session: Session, data: dict[str, int]) -> None:
    assert search(session, "cybersecurity", min_similarity=-1).total == 4  # tutte con vettore
    assert search(session, "cybersecurity", min_similarity=0.999).total == 0


def test_filters_combine_with_similarity(session: Session, data: dict[str, int]) -> None:
    assert ids_of(search(session, "cybersecurity", min_score=3)) == [data["privacy"]]
    assert search(session, "cybersecurity", cpv="99").total == 0
    assert search(session, "cybersecurity", report_status="verified").total == 0
    assert search(session, "cybersecurity", report_status="none").total == 2


def test_report_status_and_discarded(session: Session, data: dict[str, int]) -> None:
    session.add(Report(tender_id=data["soc"], summary="s", ai_label="IA"))
    hidden = add(session, "9-2026", "Sicurezza informatica", None, discard="Fuori soglia")
    session.commit()
    assert search(session, "cybersecurity", report_status="to_review").items[0].report_status == (
        "to_review"
    )
    assert hidden not in ids_of(search(session, "cybersecurity"))
    assert hidden in ids_of(search(session, "cybersecurity", include_discarded=True))


def test_other_sorts_keep_the_same_set(session: Session, data: dict[str, int]) -> None:
    by_similarity = search(session, "cybersecurity")
    by_relevance = search(session, "cybersecurity", sort="relevance")
    assert set(ids_of(by_similarity)) == set(ids_of(by_relevance))
    assert ids_of(by_relevance) == [data["privacy"], data["soc"]]  # punteggio 4, poi 2
    assert search(session, "cybersecurity", sort="published").total == 2
    assert search(session, "cybersecurity", sort="deadline").total == 2


def test_deadline_sort_puts_tenders_without_deadline_last(session: Session) -> None:
    a = add(session, "a", "Sicurezza", None, submission_deadline=None)
    b = add(session, "b", "Sicurezza", None, submission_deadline=datetime(2027, 1, 1, tzinfo=UTC))
    c = add(session, "c", "Sicurezza", None, submission_deadline=datetime(2026, 12, 1, tzinfo=UTC))
    session.commit()
    assert ids_of(search(session, "sicurezza", sort="deadline")) == [c, b, a]


def test_pagination_and_total(session: Session, data: dict[str, int]) -> None:
    first = search(session, "cybersecurity", page_size=1)
    second = search(session, "cybersecurity", page_size=1, page=2)
    beyond = search(session, "cybersecurity", page_size=1, page=5)
    assert first.total == second.total == beyond.total == 2
    assert len(first.items) == len(second.items) == 1
    assert ids_of(first) != ids_of(second)
    assert beyond.items == []


def test_vectors_of_other_models_or_dimensions_are_ignored(session: Session) -> None:
    add(session, "x", "Sicurezza informatica", None, model="altro-modello")
    session.commit()
    page = search(session, "cybersecurity")
    assert page.total == 0 and page.not_embedded == 1


@pytest.mark.parametrize(
    "kw",
    [
        {"mode": "text"},
        {"sort": "inventato"},
        {"min_similarity": 2},
        {"page": 0},
        {"page_size": 101},
        {"min_value": Decimal("10"), "max_value": Decimal("1")},
        {"deadline_from": date(2027, 1, 2), "deadline_to": date(2027, 1, 1)},
    ],
)
def test_invalid_parameters(session: Session, kw: dict[str, object]) -> None:
    with pytest.raises(InvalidQueryError):
        search(session, "cybersecurity", **kw)


def test_invalid_query_vector(session: Session) -> None:
    for vector in ([], [float("nan"), 1.0]):
        with pytest.raises(InvalidQueryError):
            search_tenders(session, query_vector=vector, model=MODEL, min_similarity=0.5)


# --- Salvataggio dei vettori ---


def test_save_embedding_replaces_previous_vector(session: Session) -> None:
    tender_id = add(session, "z", "Sicurezza", None)
    repository.save_tender_embedding(
        session,
        tender_id,
        model=MODEL,
        dimensions=DIMENSIONS,
        content_hash="h2",
        vector=[1.0] * DIMENSIONS,
    )
    session.commit()
    rows = session.scalars(
        select(TenderEmbedding).where(TenderEmbedding.tender_id == tender_id)
    ).all()
    assert len(rows) == 1
    assert (rows[0].content_hash, rows[0].model, rows[0].dimensions) == ("h2", MODEL, DIMENSIONS)
    assert rows[0].embedding == [1.0] * DIMENSIONS


def test_save_embedding_rejects_wrong_vectors(session: Session) -> None:
    tender_id = add(session, "z", "Sicurezza", None, embed=False)
    for vector in ([1.0], [float("inf")] * DIMENSIONS):
        with pytest.raises(ValueError):
            repository.save_tender_embedding(
                session,
                tender_id,
                model=MODEL,
                dimensions=DIMENSIONS,
                content_hash="h",
                vector=vector,
            )


def test_candidates_counts_and_cleanup(session: Session, data: dict[str, int]) -> None:
    candidates = repository.list_embedding_candidates(session, MODEL, DIMENSIONS, limit=10)
    assert [c.tender_id for c in candidates] == sorted(data.values())
    pending = next(c for c in candidates if c.tender_id == data["pending"])
    assert pending.stored_hash is None
    assert repository.list_embedding_candidates(
        session, MODEL, DIMENSIONS, after_id=data["mensa"], limit=10
    ) == [pending]
    assert repository.count_tenders_without_embedding(session, MODEL, DIMENSIONS) == 1
    assert repository.count_tenders_without_embedding(session, "altro", DIMENSIONS) == 5
    with pytest.raises(InvalidQueryError):
        repository.list_embedding_candidates(session, MODEL, DIMENSIONS, limit=0)

    add(session, "o", "Altro", None, model="vecchio-modello")
    assert repository.delete_embeddings_of_other_models(session, MODEL) == 1
    assert repository.ensure_vector_index(session, MODEL, DIMENSIONS) is False  # solo PostgreSQL


def test_deleting_a_tender_deletes_its_vectors(session: Session, data: dict[str, int]) -> None:
    session.delete(repository.get_tender(session, data["soc"]))
    session.commit()
    assert (
        session.scalar(select(TenderEmbedding).where(TenderEmbedding.tender_id == data["soc"]))
        is None
    )
