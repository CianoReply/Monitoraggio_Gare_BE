"""Endpoint delle gare e dei loro documenti."""

import logging
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from backend.api.convert import aware
from backend.api.deps import QueryEmbedder, get_query_embedder, get_session
from backend.api.errors import ApiError, error_responses
from backend.api.schemas import (
    INT32_MAX,
    MAX_AMOUNT,
    NO_NUL,
    YEAR_RANGE,
    Document,
    DocumentList,
    DocumentsDownload,
    PageNumber,
    PositiveId,
    ReportStatusFilter,
    Tender,
    TenderList,
    at_most,
)
from backend.domain import repository
from backend.domain.documents import (
    DocumentsDownloadResult,
    document_file,
    download_tender_documents,
)
from backend.domain.embeddings import EmbeddingError
from backend.domain.models import Document as DocumentModel
from backend.domain.models import Tender as TenderModel
from backend.domain.repository import InvalidQueryError, TenderRow

ROME = ZoneInfo("Europe/Rome")
router = APIRouter(tags=["tenders"])
logger = logging.getLogger(__name__)
SEMANTIC_UNAVAILABLE = (
    "La ricerca per significato non è disponibile; riprova più tardi o usa mode=text."
)


def tender_from_row(row: TenderRow) -> Tender:
    """Converte una riga del repository nello schema del contratto.

    La scadenza è mostrata in Europe/Rome; `created_at` e `updated_at` restano in UTC.
    """
    tender = row.tender
    computed = ("report_status", "similarity", "match")
    data = {name: getattr(tender, name) for name in Tender.model_fields if name not in computed}
    if tender.submission_deadline is not None:
        data["submission_deadline"] = aware(tender.submission_deadline).astimezone(ROME)
    data["created_at"] = aware(tender.created_at)
    data["updated_at"] = aware(tender.updated_at)
    if row.match is not None:  # solo ricerca per significato (ADR-017)
        data.update(similarity=row.similarity, match=row.match)
    return Tender.model_validate({**data, "report_status": row.report_status})


@router.get(
    "/tenders",
    operation_id="listTenders",
    summary="Elenco gare",
    response_model=TenderList,
    response_model_exclude_unset=True,
    responses=error_responses(422, 503),
)
def list_tenders(
    session: Annotated[Session, Depends(get_session)],
    embedder: Annotated[QueryEmbedder | None, Depends(get_query_embedder)],
    min_score: Annotated[int | None, Query(ge=1, le=5)] = None,
    cpv: Annotated[str | None, Query(pattern=r"^[0-9]{2,8}$")] = None,
    deadline_from: Annotated[date | None, YEAR_RANGE] = None,
    deadline_to: Annotated[date | None, YEAR_RANGE] = None,
    min_value: Annotated[
        float | None, Query(ge=0, allow_inf_nan=False), at_most(MAX_AMOUNT)
    ] = None,
    max_value: Annotated[
        float | None, Query(ge=0, allow_inf_nan=False), at_most(MAX_AMOUNT)
    ] = None,
    report_status: ReportStatusFilter | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=200), NO_NUL] = None,
    mode: Literal["text", "semantic", "hybrid"] = "text",
    min_similarity: Annotated[float | None, Query(ge=-1, le=1, allow_inf_nan=False)] = None,
    include_discarded: bool = False,
    sort: Literal["relevance", "deadline", "published", "similarity"] | None = None,
    page: PageNumber = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> TenderList:
    # Filtri, ordinamento e paginazione sono del repository: qui solo traduzione dei tipi.
    filters = {
        "min_score": min_score,
        "cpv": cpv,
        "deadline_from": deadline_from,
        "deadline_to": deadline_to,
        "min_value": None if min_value is None else Decimal(str(min_value)),
        "max_value": None if max_value is None else Decimal(str(max_value)),
        "report_status": report_status,
        "q": q,
        "include_discarded": include_discarded,
        "page": page,
        "page_size": page_size,
    }
    if mode == "text":
        if sort == "similarity" or min_similarity is not None:
            raise ApiError(
                422,
                "validation_error",
                "sort=similarity e min_similarity richiedono mode=semantic o mode=hybrid.",
            )
        try:
            result = repository.list_tenders(session, sort=sort or "relevance", **filters)
        except InvalidQueryError as exc:
            raise ApiError(422, "validation_error", str(exc)) from exc
        return TenderList(
            items=[tender_from_row(row) for row in result.items],
            total=result.total,
            page=result.page,
            page_size=result.page_size,
        )

    if q is None or not q.strip():
        raise ApiError(422, "validation_error", f"q: obbligatorio con mode={mode}.")
    if embedder is None:
        raise ApiError(503, "semantic_search_unavailable", SEMANTIC_UNAVAILABLE)
    try:
        vector = embedder.embed_query(q)
    except EmbeddingError as exc:
        logger.warning("Ricerca per significato non disponibile: %s", exc)
        raise ApiError(503, "semantic_search_unavailable", SEMANTIC_UNAVAILABLE) from exc
    threshold = embedder.settings.min_similarity if min_similarity is None else min_similarity
    try:
        result = repository.search_tenders(
            session,
            query_vector=vector,
            model=embedder.settings.model,
            mode=mode,
            min_similarity=threshold,
            sort=sort or "similarity",
            **filters,
        )
    except InvalidQueryError as exc:
        raise ApiError(422, "validation_error", str(exc)) from exc
    return TenderList(
        items=[tender_from_row(row) for row in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
        not_embedded=result.not_embedded,
    )


@router.get(
    "/tenders/{id}",
    operation_id="getTender",
    summary="Dettaglio di una gara",
    response_model=Tender,
    response_model_exclude_unset=True,  # `similarity` e `match` solo nell'elenco (ADR-017)
    responses=error_responses(404, 422),
)
def get_tender(id: PositiveId, session: Annotated[Session, Depends(get_session)]) -> Tender:
    tender = repository.get_tender(session, id)
    if tender is None:
        raise tender_not_found(id)
    return tender_from_row(TenderRow(tender, _report_status(tender)))


def tender_not_found(tender_id: int) -> ApiError:
    """Errore 404 `tender_not_found`."""
    return ApiError(404, "tender_not_found", f"La gara {tender_id} non esiste.")


def _report_status(tender: TenderModel) -> ReportStatusFilter:
    """Stato del report della gara (relazione del dominio): `none` se non esiste."""
    return "none" if tender.report is None else tender.report.status.value


def _document_from_model(document: DocumentModel) -> Document:
    return Document(
        id=document.id,
        tender_id=document.tender_id,
        name=document.name,
        url=document.url,
        status=document.status.value,
        local_path=document.local_path,
        downloaded_at=aware(document.downloaded_at) if document.downloaded_at else None,
    )


@router.get(
    "/tenders/{id}/documents",
    operation_id="listTenderDocuments",
    summary="Documenti della gara",
    response_model=DocumentList,
    responses=error_responses(404, 422),
)
def list_tender_documents(
    id: PositiveId, session: Annotated[Session, Depends(get_session)]
) -> DocumentList:
    tender = repository.get_tender(session, id)
    if tender is None:
        raise tender_not_found(id)
    documents = sorted(tender.documents, key=lambda d: d.id)
    return DocumentList(items=[_document_from_model(d) for d in documents])


# --- Download degli allegati su richiesta (T7.2): tasto del frontend e agente ---

Downloader = Callable[..., DocumentsDownloadResult]


def get_documents_downloader() -> Downloader:
    """Funzione che scarica gli allegati; sostituibile nei test (nessuna rete)."""
    return download_tender_documents


@router.post(
    "/tenders/{id}/documents/download",
    operation_id="downloadTenderDocuments",
    summary="Scarica gli allegati della gara",
    response_model=DocumentsDownload,
    responses=error_responses(404, 422),
)
def download_documents(
    id: PositiveId,
    session: Annotated[Session, Depends(get_session)],
    downloader: Annotated[Downloader, Depends(get_documents_downloader)],
) -> DocumentsDownload:
    tender = repository.get_tender(session, id)
    if tender is None:
        raise tender_not_found(id)
    result = downloader(session, tender)
    session.commit()
    return DocumentsDownload(
        tender_id=tender.id,
        outcome=result.outcome.value,
        message=result.message,
        downloaded_count=result.downloaded_count,
        items=[_document_from_model(d) for d in sorted(tender.documents, key=lambda d: d.id)],
    )


@router.get(
    "/tenders/{id}/documents/{document_id}/file",
    operation_id="getTenderDocumentFile",
    summary="File di un allegato scaricato",
    response_class=FileResponse,
    responses={
        200: {
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            }
        },
        **error_responses(404, 409, 422),
    },
)
def get_document_file(
    id: PositiveId,
    document_id: Annotated[int, Path(ge=1), at_most(INT32_MAX)],
    session: Annotated[Session, Depends(get_session)],
) -> FileResponse:
    tender = repository.get_tender(session, id)
    if tender is None:
        raise tender_not_found(id)
    document = next((d for d in tender.documents if d.id == document_id), None)
    if document is None:
        raise ApiError(
            404,
            "document_not_found",
            f"Il documento {document_id} non appartiene alla gara {id}.",
        )
    path = document_file(document)
    if path is None:
        raise ApiError(
            409,
            "document_not_downloaded",
            f'Il documento "{document.name}" non è ancora stato scaricato: richiedi prima il '
            f"download con POST /tenders/{id}/documents/download.",
        )
    return FileResponse(path, filename=document.name)
