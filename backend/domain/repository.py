"""Accesso ai dati: unico punto da cui gli altri moduli leggono e scrivono le gare.

Le funzioni usano la `Session` ricevuta e fanno solo `flush`: il `commit` spetta a chi
possiede la transazione (job di ingestion, endpoint API).
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal, NamedTuple

from sqlalchemy import (
    Float,
    String,
    and_,
    case,
    cast,
    delete,
    false,
    func,
    literal,
    or_,
    select,
    text,
)
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from backend.domain.embeddings import cosine_similarity
from backend.domain.models import (
    EmbeddingSource,
    IngestionRun,
    PgVector,
    Report,
    ReportStatus,
    RunStatus,
    Tender,
    TenderEmbedding,
    vector_index_ddl,
    vector_literal,
)
from backend.domain.schemas import TenderCreate, TenderEvaluation
from backend.domain.timeutil import ROME, as_utc, utcnow

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_QUERY_LENGTH = 200
MAX_OFFSET = 2**31 - 1  # oltre, l'OFFSET non sta nel tipo intero del database

# Valori di `sort` del contratto API (docs/API_CONTRACT.yaml).
SortKey = Literal["relevance", "deadline", "published"]
# Stato del report derivato: `none` se la gara non ha report (ADR-012).
ReportStatusFilter = Literal["none", "to_review", "verified"]


class InvalidQueryError(ValueError):
    """Parametro non valido di una lettura (filtri, ordinamento, paginazione): l'API dà 422."""


class UpsertResult(NamedTuple):
    tender: Tender
    created: bool


# Ricerca per significato (ADR-017).
SearchMode = Literal["semantic", "hybrid"]
SearchSort = Literal["relevance", "deadline", "published", "similarity"]
MatchKind = Literal["semantic", "text", "both"]
RRF_K = 60  # costante della Reciprocal Rank Fusion nella ricerca ibrida


class TenderRow(NamedTuple):
    """Una gara dell'elenco con lo stato derivato del suo report (senza query per gara).

    `similarity` e `match` sono valorizzati solo dalla ricerca per significato (`search_tenders`).
    """

    tender: Tender
    report_status: ReportStatusFilter
    similarity: float | None = None
    match: MatchKind | None = None


class TenderPage(NamedTuple):
    items: list[TenderRow]
    total: int
    page: int
    page_size: int
    # Solo ricerca per significato: gare che soddisfano i filtri ma non hanno ancora il vettore.
    not_embedded: int | None = None


def upsert_tender(
    session: Session, data: TenderCreate, evaluation: TenderEvaluation
) -> UpsertResult:
    """Inserisce la gara o, se `publication_number` esiste già, la aggiorna.

    La gara si salva già valutata (ADR-010): `evaluation` (punteggio, rilevanza, motivo di
    scarto) viene scritto sia in inserimento sia in aggiornamento. La scadenza è salvata in UTC.
    Restituisce la gara e `created=True` se è nuova.
    """
    values = data.model_dump()
    if data.submission_deadline is not None:
        values["submission_deadline"] = data.submission_deadline.astimezone(UTC)
    values.update(
        relevance_score=evaluation.relevance_score,
        is_relevant=evaluation.is_relevant,
        discard_reason=evaluation.discard_reason,
    )
    tender = get_tender_by_publication_number(session, data.publication_number)
    if tender is None:
        tender = Tender(**values)
        session.add(tender)
        session.flush()
        return UpsertResult(tender, True)
    for field, value in values.items():
        setattr(tender, field, value)
    tender.updated_at = utcnow()
    session.flush()
    return UpsertResult(tender, False)


def get_tender(session: Session, tender_id: int) -> Tender | None:
    """Gara per id interno, `None` se non esiste."""
    return session.get(Tender, tender_id)


def get_tender_by_publication_number(session: Session, publication_number: str) -> Tender | None:
    """Gara per numero di pubblicazione TED, `None` se non esiste."""
    return session.scalar(select(Tender).where(Tender.publication_number == publication_number))


def reset_report_to_review(session: Session, tender: Tender) -> bool:
    """Riporta a `to_review` il report della gara, per esempio dopo una rettifica (T1.4).

    Vale anche se il report era `verified`. I campi del report (`report_fields`) e l'etichetta
    `ai_label` restano invariati. Restituisce `True` se la gara ha un report, `False` altrimenti.
    """
    report = session.scalar(select(Report).where(Report.tender_id == tender.id))
    if report is None:
        return False
    report.status = ReportStatus.TO_REVIEW
    session.flush()
    return True


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _day_start_utc(day: date) -> datetime:
    """Mezzanotte del giorno in Europe/Rome, espressa in UTC.

    `InvalidQueryError` se il giorno è fuori dall'intervallo rappresentabile (es. anno 1).
    """
    try:
        return datetime.combine(day, time.min, tzinfo=ROME).astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise InvalidQueryError(f"data fuori dall'intervallo supportato: {day}") from exc


def _next_day(day: date) -> date:
    try:
        return day + timedelta(1)
    except OverflowError as exc:
        raise InvalidQueryError(f"data fuori dall'intervallo supportato: {day}") from exc


def _order_by(sort: SortKey) -> list[ColumnElement]:
    """Ordinamento con le gare senza scadenza sempre in fondo (uguale su PostgreSQL e SQLite)."""
    deadline_asc = [Tender.submission_deadline.is_(None), Tender.submission_deadline.asc()]
    if sort == "relevance":
        order = [Tender.relevance_score.desc(), *deadline_asc]
    elif sort == "deadline":
        order = deadline_asc
    elif sort == "published":
        order = [Tender.publication_date.desc(), *deadline_asc]
    else:
        raise InvalidQueryError(f"sort non valido: {sort!r}")
    return [*order, Tender.id.asc()]


def _validate_filters(
    *,
    min_score: int | None,
    cpv: str | None,
    deadline_from: date | None,
    deadline_to: date | None,
    min_value: Decimal | None,
    max_value: Decimal | None,
    report_status: ReportStatusFilter | None,
    q: str | None,
    page: int,
    page_size: int,
) -> None:
    """Controlli comuni a `list_tenders` e `search_tenders` (`InvalidQueryError` → 422)."""
    if min_score is not None and not 1 <= min_score <= 5:
        raise InvalidQueryError("min_score deve essere tra 1 e 5")
    if cpv is not None and not re.fullmatch(r"\d{2,8}", cpv):
        raise InvalidQueryError("cpv deve essere un prefisso di 2-8 cifre")
    if (min_value is not None and min_value < 0) or (max_value is not None and max_value < 0):
        raise InvalidQueryError("min_value e max_value devono essere >= 0")
    if min_value is not None and max_value is not None and min_value > max_value:
        raise InvalidQueryError("min_value non può superare max_value")
    if deadline_from is not None and deadline_to is not None and deadline_from > deadline_to:
        raise InvalidQueryError("deadline_from non può superare deadline_to")
    if report_status is not None and report_status not in ("none", "to_review", "verified"):
        raise InvalidQueryError(f"report_status non valido: {report_status!r}")
    if q is not None and chr(0) in q:
        raise InvalidQueryError("q non può contenere il carattere NUL")
    if q is not None and len(q) > MAX_QUERY_LENGTH:
        raise InvalidQueryError(f"q non può superare {MAX_QUERY_LENGTH} caratteri")
    if page < 1:
        raise InvalidQueryError("page deve essere >= 1")
    if not 1 <= page_size <= MAX_PAGE_SIZE:
        raise InvalidQueryError(f"page_size deve essere tra 1 e {MAX_PAGE_SIZE}")
    if (page - 1) * page_size > MAX_OFFSET:
        raise InvalidQueryError("page troppo grande")


def _status_col() -> ColumnElement[str]:
    """Stato del report calcolato nella query (LEFT JOIN: al massimo un report per gara)."""
    return func.coalesce(cast(Report.status, String), "none")


def _filter_conditions(
    *,
    min_score: int | None = None,
    cpv: str | None = None,
    deadline_from: date | None = None,
    deadline_to: date | None = None,
    min_value: Decimal | None = None,
    max_value: Decimal | None = None,
    report_status: ReportStatusFilter | None = None,
    include_discarded: bool = False,
    is_relevant: bool | None = None,
    publication_from: date | None = None,
    publication_to: date | None = None,
) -> list[ColumnElement[bool]]:
    """Condizioni in AND dei filtri di `GET /tenders`, escluso il testo `q`."""
    conditions: list[ColumnElement[bool]] = []
    if not include_discarded:
        conditions.append(Tender.discard_reason.is_(None))
    if min_score is not None:
        conditions.append(Tender.relevance_score >= min_score)
    if is_relevant is not None:
        conditions.append(Tender.is_relevant.is_(is_relevant))
    if cpv:
        # cpv_codes è JSON (ADR-007): testo serializzato `["72000000", ...]`, quindi il
        # prefisso di un codice si cerca come `"<prefisso>`. Vale su PostgreSQL e SQLite.
        conditions.append(cast(Tender.cpv_codes, String).like(f'%"{cpv}%'))
    if deadline_from is not None:
        conditions.append(Tender.submission_deadline >= _day_start_utc(deadline_from))
    if deadline_to is not None:
        conditions.append(Tender.submission_deadline < _day_start_utc(_next_day(deadline_to)))
    if publication_from is not None:
        conditions.append(Tender.publication_date >= publication_from)
    if publication_to is not None:
        conditions.append(Tender.publication_date <= publication_to)
    if min_value is not None:
        conditions.append(Tender.estimated_value >= min_value)
    if max_value is not None:
        conditions.append(Tender.estimated_value <= max_value)
    if report_status is not None:
        conditions.append(_status_col() == report_status)
    return conditions


def _text_condition(q: str) -> ColumnElement[bool]:
    """`q` contenuto (senza maiuscole) in titolo, descrizione, ente o numero di pubblicazione."""
    pattern = f"%{_escape_like(q.strip().lower())}%"
    return or_(
        func.lower(Tender.title).like(pattern, escape="\\"),
        func.lower(func.coalesce(Tender.description, "")).like(pattern, escape="\\"),
        func.lower(Tender.buyer_name).like(pattern, escape="\\"),
        func.lower(Tender.publication_number).like(pattern, escape="\\"),
    )


def list_tenders(
    session: Session,
    *,
    min_score: int | None = None,
    cpv: str | None = None,
    deadline_from: date | None = None,
    deadline_to: date | None = None,
    min_value: Decimal | None = None,
    max_value: Decimal | None = None,
    report_status: ReportStatusFilter | None = None,
    q: str | None = None,
    include_discarded: bool = False,
    sort: SortKey = "relevance",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    is_relevant: bool | None = None,
    publication_from: date | None = None,
    publication_to: date | None = None,
) -> TenderPage:
    """Elenco paginato di gare con filtri in AND, come `GET /tenders` del contratto API.

    - `cpv`: prefisso di 2-8 cifre; basta un CPV della gara che inizi così.
    - `deadline_from`/`deadline_to`: giorni inclusivi in Europe/Rome, cioè
      scadenza in [da 00:00, a+1 00:00). Le gare senza scadenza sono escluse se il filtro c'è.
    - `min_value`/`max_value`: le gare senza importo sono escluse se il filtro c'è.
    - `report_status`: `none` / `to_review` / `verified` (ADR-012).
    - `q`: testo cercato (senza distinzione di maiuscole) in titolo, descrizione, ente e numero
      di pubblicazione (anche in parte, es. `228503` per `228503-2026`); max 200.
    - `include_discarded`: se `False` esclude le gare con `discard_reason` (ADR-012).
    - `page` da 1; `page_size` da 1 a 100.
    - `is_relevant`, `publication_from`, `publication_to`: NON fanno parte di `GET /tenders`;
      uso interno (`/deadlines`, `/stats`).
    Parametri non validi o intervalli invertiti sollevano `ValueError`.
    """
    _validate_filters(
        min_score=min_score,
        cpv=cpv,
        deadline_from=deadline_from,
        deadline_to=deadline_to,
        min_value=min_value,
        max_value=max_value,
        report_status=report_status,
        q=q,
        page=page,
        page_size=page_size,
    )
    status_col = _status_col()
    conditions = _filter_conditions(
        min_score=min_score,
        cpv=cpv,
        deadline_from=deadline_from,
        deadline_to=deadline_to,
        min_value=min_value,
        max_value=max_value,
        report_status=report_status,
        include_discarded=include_discarded,
        is_relevant=is_relevant,
        publication_from=publication_from,
        publication_to=publication_to,
    )
    if q and q.strip():
        conditions.append(_text_condition(q))

    total = (
        session.scalar(
            select(func.count())
            .select_from(Tender)
            .outerjoin(Report, Report.tender_id == Tender.id)
            .where(*conditions)
        )
        or 0
    )
    rows = session.execute(
        select(Tender, status_col)
        .outerjoin(Report, Report.tender_id == Tender.id)
        .where(*conditions)
        .order_by(*_order_by(sort))
        .limit(page_size)
        .offset((page - 1) * page_size)
    ).all()
    items = [TenderRow(tender, status) for tender, status in rows]
    return TenderPage(items, total, page, page_size)


# --- Registro delle esecuzioni (ingestion_runs; ADR-009) ---

DEFAULT_RUNS_LIMIT = 20


def start_run(session: Session, run_date: date, now: datetime | None = None) -> IngestionRun:
    """Registra l'inizio dell'elaborazione del giorno `run_date` (stato `running`)."""
    run = IngestionRun(run_date=run_date, started_at=as_utc(now), status=RunStatus.RUNNING)
    session.add(run)
    session.flush()
    return run


def finish_run(
    session: Session,
    run: IngestionRun,
    *,
    status: RunStatus,
    fetched_count: int = 0,
    new_count: int = 0,
    updated_count: int = 0,
    relevant_count: int = 0,
    error_message: str | None = None,
    now: datetime | None = None,
) -> IngestionRun:
    """Chiude l'esecuzione con `success` o `failed`, salvando i conteggi e `finished_at`."""
    if status not in (RunStatus.SUCCESS, RunStatus.FAILED):
        raise ValueError("status deve essere success o failed")
    counts = (fetched_count, new_count, updated_count, relevant_count)
    if any(count < 0 for count in counts):
        raise ValueError("i conteggi devono essere >= 0")
    finished_at = as_utc(now)
    run.status = status
    run.finished_at = finished_at
    run.fetched_count = fetched_count
    run.new_count = new_count
    run.updated_count = updated_count
    run.relevant_count = relevant_count
    run.error_message = error_message
    session.flush()
    return run


def get_run(session: Session, run_id: int) -> IngestionRun | None:
    """Esecuzione per id, `None` se non esiste."""
    return session.get(IngestionRun, run_id)


def get_running_run(session: Session) -> IngestionRun | None:
    """L'esecuzione `running` più recente, `None` se non ce ne sono."""
    return session.scalar(
        select(IngestionRun)
        .where(IngestionRun.status == RunStatus.RUNNING)
        .order_by(IngestionRun.started_at.desc(), IngestionRun.id.desc())
        .limit(1)
    )


def has_successful_run(session: Session, run_date: date) -> bool:
    """Vero se il giorno `run_date` ha almeno un'esecuzione `success`."""
    return (
        session.scalar(
            select(IngestionRun.id)
            .where(IngestionRun.run_date == run_date, IngestionRun.status == RunStatus.SUCCESS)
            .limit(1)
        )
        is not None
    )


def last_successful_run_date(session: Session) -> date | None:
    """Il `run_date` più recente con un'esecuzione `success`, `None` se non ce ne sono."""
    return session.scalar(
        select(func.max(IngestionRun.run_date)).where(IngestionRun.status == RunStatus.SUCCESS)
    )


def list_runs(session: Session, limit: int = DEFAULT_RUNS_LIMIT) -> list[IngestionRun]:
    """Le ultime `limit` esecuzioni, dalla più recente (per `GET /runs`)."""
    if limit < 1:
        raise InvalidQueryError("limit deve essere >= 1")
    return list(
        session.scalars(
            select(IngestionRun)
            .order_by(IngestionRun.started_at.desc(), IngestionRun.id.desc())
            .limit(limit)
        )
    )


def count_tenders_created_between(session: Session, start: datetime, end: datetime) -> int:
    """Numero di gare inserite con `start <= created_at < end` (per `/stats`).

    `start` e `end` devono avere il fuso orario e sono convertiti in UTC (SQLite salva senza
    fuso). `ValueError` se uno è naive o se `start > end`.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start e end devono avere il fuso orario (datetime aware)")
    start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)
    if start_utc > end_utc:
        raise ValueError("start non può superare end")
    return (
        session.scalar(
            select(func.count())
            .select_from(Tender)
            .where(Tender.created_at >= start_utc, Tender.created_at < end_utc)
        )
        or 0
    )


# --- Ricerca per significato (ADR-017) ---


class _Candidate(NamedTuple):
    tender_id: int
    relevance_score: int
    deadline: datetime | None
    publication_date: date
    similarity: float | None
    text_match: bool


def _deadline_key(candidate: _Candidate) -> tuple[bool, float]:
    """Scadenza crescente con le gare senza scadenza in fondo (come `_order_by`)."""
    deadline = candidate.deadline
    if deadline is None:
        return (True, 0.0)
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    return (False, deadline.timestamp())


def _sort_key(sort: SortKey, candidate: _Candidate) -> tuple:
    """Stesso ordine di `_order_by` per `relevance`, `deadline` e `published`."""
    if sort == "relevance":
        return (-candidate.relevance_score, *_deadline_key(candidate), candidate.tender_id)
    if sort == "deadline":
        return (*_deadline_key(candidate), candidate.tender_id)
    return (
        -candidate.publication_date.toordinal(),
        *_deadline_key(candidate),
        candidate.tender_id,
    )


def _similarity_key(candidate: _Candidate) -> tuple:
    """Somiglianza decrescente, poi punteggio, scadenza e id."""
    similarity = -2.0 if candidate.similarity is None else candidate.similarity
    return (-similarity, *_sort_key("relevance", candidate))


def _rank_hybrid(candidates: list[_Candidate], semantic_ids: set[int]) -> list[_Candidate]:
    """Reciprocal Rank Fusion: rango per somiglianza + rango del testo (punteggio, scadenza)."""
    by_similarity = sorted(
        (c for c in candidates if c.tender_id in semantic_ids), key=_similarity_key
    )
    by_text = sorted(
        (c for c in candidates if c.text_match), key=lambda c: _sort_key("relevance", c)
    )
    score: dict[int, float] = {}
    for ranking in (by_similarity, by_text):
        for position, candidate in enumerate(ranking, start=1):
            score[candidate.tender_id] = score.get(candidate.tender_id, 0.0) + 1 / (
                RRF_K + position
            )
    return sorted(candidates, key=lambda c: (-score[c.tender_id], *_similarity_key(c)))


def _check_query_vector(vector: Sequence[float]) -> list[float]:
    values = [float(v) for v in vector]
    if not values or not all(math.isfinite(v) for v in values):
        raise InvalidQueryError("vettore della query non valido")
    return values


def search_tenders(
    session: Session,
    *,
    query_vector: Sequence[float],
    model: str,
    mode: SearchMode = "semantic",
    min_similarity: float,
    q: str | None = None,
    min_score: int | None = None,
    cpv: str | None = None,
    deadline_from: date | None = None,
    deadline_to: date | None = None,
    min_value: Decimal | None = None,
    max_value: Decimal | None = None,
    report_status: ReportStatusFilter | None = None,
    include_discarded: bool = False,
    sort: SearchSort = "similarity",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> TenderPage:
    """Ricerca per significato con gli stessi filtri e la stessa paginazione di `list_tenders`.

    - `query_vector`: vettore della frase cercata, calcolato con lo stesso `model` dei vettori
      salvati; si usano solo i vettori di quel modello e della stessa dimensione.
    - `semantic`: gare con `similarity >= min_similarity`. `hybrid`: anche le gare che contengono
      `q` come testo (come `list_tenders`), con `match` che dice perché sono presenti.
    - `sort="similarity"`: somiglianza decrescente (in `hybrid` Reciprocal Rank Fusion tra rango
      per somiglianza e rango del testo); gli altri valori ordinano come `list_tenders`.
    - Gare senza vettore: escluse dal significato e contate in `not_embedded` (in `hybrid` sono
      nei risultati se contengono `q`).
    Somiglianza esatta (coseno) su tutte le gare filtrate: su PostgreSQL con pgvector, su SQLite
    in Python. `total` e `not_embedded` sono quindi esatti.
    """
    _validate_filters(
        min_score=min_score,
        cpv=cpv,
        deadline_from=deadline_from,
        deadline_to=deadline_to,
        min_value=min_value,
        max_value=max_value,
        report_status=report_status,
        q=q,
        page=page,
        page_size=page_size,
    )
    if mode not in ("semantic", "hybrid"):
        raise InvalidQueryError(f"mode non valido per la ricerca per significato: {mode!r}")
    if sort not in ("relevance", "deadline", "published", "similarity"):
        raise InvalidQueryError(f"sort non valido: {sort!r}")
    if not -1 <= min_similarity <= 1:
        raise InvalidQueryError("min_similarity deve essere tra -1 e 1")
    if mode == "hybrid" and not (q and q.strip()):
        raise InvalidQueryError("q è obbligatorio con mode=hybrid")
    vector = _check_query_vector(query_vector)
    dimensions = len(vector)

    conditions = _filter_conditions(
        min_score=min_score,
        cpv=cpv,
        deadline_from=deadline_from,
        deadline_to=deadline_to,
        min_value=min_value,
        max_value=max_value,
        report_status=report_status,
        include_discarded=include_discarded,
    )
    on_postgres = session.get_bind().dialect.name == "postgresql"
    if on_postgres:
        # Stesso cast dell'indice HNSW del modello (`vector_index_ddl`).
        distance = cast(TenderEmbedding.embedding, PgVector(dimensions)).op(
            "<=>", return_type=Float
        )(literal(vector_literal(vector), type_=PgVector(dimensions)))
        vector_col = (1 - distance).label("similarity")
    else:
        vector_col = TenderEmbedding.embedding
    text_col = case((_text_condition(q or ""), True), else_=False) if mode == "hybrid" else false()
    embedding_join = and_(
        TenderEmbedding.tender_id == Tender.id,
        TenderEmbedding.model == model,
        TenderEmbedding.source == EmbeddingSource.TENDER,
        TenderEmbedding.chunk_index == 0,
        TenderEmbedding.dimensions == dimensions,
    )
    rows = session.execute(
        select(
            Tender.id,
            Tender.relevance_score,
            Tender.submission_deadline,
            Tender.publication_date,
            vector_col,
            text_col,
        )
        .select_from(Tender)
        .outerjoin(Report, Report.tender_id == Tender.id)
        .outerjoin(TenderEmbedding, embedding_join)
        .where(*conditions)
    ).all()

    candidates: list[_Candidate] = []
    for tender_id, score, deadline, published, value, text_match in rows:
        if value is None:
            similarity = None
        elif on_postgres:
            similarity = float(value)
        else:
            similarity = cosine_similarity(value, vector)
        candidates.append(
            _Candidate(tender_id, score, deadline, published, similarity, bool(text_match))
        )

    semantic_ids = {
        c.tender_id
        for c in candidates
        if c.similarity is not None and c.similarity >= min_similarity
    }
    selected = [c for c in candidates if c.tender_id in semantic_ids or c.text_match]
    # Senza vettore: non ordinabili per significato. Se non sono già nei risultati per il testo
    # (solo `hybrid`) non spariscono in silenzio: sono contate in `not_embedded`.
    not_embedded = sum(1 for c in candidates if c.similarity is None and not c.text_match)
    if sort == "similarity":
        ordered = (
            _rank_hybrid(selected, semantic_ids)
            if mode == "hybrid"
            else sorted(selected, key=_similarity_key)
        )
    else:
        ordered = sorted(selected, key=lambda c: _sort_key(sort, c))

    offset = (page - 1) * page_size
    page_items = ordered[offset : offset + page_size]
    loaded = {
        tender.id: (tender, status)
        for tender, status in session.execute(
            select(Tender, _status_col())
            .outerjoin(Report, Report.tender_id == Tender.id)
            .where(Tender.id.in_([c.tender_id for c in page_items]))
        ).all()
    }
    items: list[TenderRow] = []
    for candidate in page_items:
        tender, status = loaded[candidate.tender_id]
        in_semantic = candidate.tender_id in semantic_ids
        match: MatchKind = (
            "both"
            if in_semantic and candidate.text_match
            else "semantic"
            if in_semantic
            else "text"
        )
        similarity = None if candidate.similarity is None else round(candidate.similarity, 6)
        items.append(TenderRow(tender, status, similarity, match))
    return TenderPage(items, len(selected), page, page_size, not_embedded)


# --- Vettori delle gare (ADR-017) ---


class EmbeddingCandidate(NamedTuple):
    """Gara da cui calcolare un vettore, con l'impronta del vettore già salvato (o `None`)."""

    tender_id: int
    title: str
    description: str | None
    stored_hash: str | None


def list_embedding_candidates(
    session: Session, model: str, dimensions: int, *, after_id: int = 0, limit: int = 100
) -> list[EmbeddingCandidate]:
    """Gare con `id > after_id` in ordine di id, con l'impronta del loro vettore per `model`.

    Chi chiama confronta l'impronta con quella del testo attuale e decide se ricalcolare.
    """
    if limit < 1:
        raise InvalidQueryError("limit deve essere >= 1")
    rows = session.execute(
        select(Tender.id, Tender.title, Tender.description, TenderEmbedding.content_hash)
        .outerjoin(
            TenderEmbedding,
            and_(
                TenderEmbedding.tender_id == Tender.id,
                TenderEmbedding.model == model,
                TenderEmbedding.source == EmbeddingSource.TENDER,
                TenderEmbedding.chunk_index == 0,
                TenderEmbedding.dimensions == dimensions,
            ),
        )
        .where(Tender.id > after_id)
        .order_by(Tender.id)
        .limit(limit)
    ).all()
    return [EmbeddingCandidate(*row) for row in rows]


def save_tender_embedding(
    session: Session,
    tender_id: int,
    *,
    model: str,
    dimensions: int,
    content_hash: str,
    vector: Sequence[float],
) -> TenderEmbedding:
    """Inserisce o sostituisce il vettore della gara per `model` (uno per gara e modello)."""
    values = [float(v) for v in vector]
    if len(values) != dimensions or not all(math.isfinite(v) for v in values):
        raise ValueError("vettore non valido: dimensione diversa o valori non finiti")
    existing = session.scalar(
        select(TenderEmbedding).where(
            TenderEmbedding.tender_id == tender_id,
            TenderEmbedding.model == model,
            TenderEmbedding.source == EmbeddingSource.TENDER,
            TenderEmbedding.chunk_index == 0,
        )
    )
    if existing is None:
        existing = TenderEmbedding(
            tender_id=tender_id,
            source=EmbeddingSource.TENDER,
            chunk_index=0,
            model=model,
        )
        session.add(existing)
    existing.dimensions = dimensions
    existing.content_hash = content_hash
    existing.embedding = values
    existing.created_at = utcnow()
    session.flush()
    return existing


def count_tenders_without_embedding(session: Session, model: str, dimensions: int) -> int:
    """Gare senza vettore per `model` e `dimensions` (tutte, anche scartate)."""
    has_vector = (
        select(TenderEmbedding.id)
        .where(
            TenderEmbedding.tender_id == Tender.id,
            TenderEmbedding.model == model,
            TenderEmbedding.source == EmbeddingSource.TENDER,
            TenderEmbedding.dimensions == dimensions,
        )
        .exists()
    )
    return session.scalar(select(func.count()).select_from(Tender).where(~has_vector)) or 0


def delete_embeddings_of_other_models(session: Session, model: str) -> int:
    """Cancella i vettori di modelli diversi da `model` (dopo un cambio di modello)."""
    result = session.execute(delete(TenderEmbedding).where(TenderEmbedding.model != model))
    session.flush()
    return int(getattr(result, "rowcount", 0) or 0)


def ensure_vector_index(session: Session, model: str, dimensions: int) -> bool:
    """Crea, se manca, l'indice HNSW del modello (solo PostgreSQL). `True` se è PostgreSQL."""
    if session.get_bind().dialect.name != "postgresql":
        return False
    session.execute(text(vector_index_ddl(model, dimensions)))
    session.flush()
    return True
