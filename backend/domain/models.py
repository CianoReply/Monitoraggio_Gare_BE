"""Modelli SQLAlchemy delle tabelle (docs/ARCHITECTURE.md, sezione 4; aggiunte di ADR-016 e 017).

I tipi sono portabili tra PostgreSQL e SQLite: JSON generico, enum come stringhe
con vincolo CHECK (``native_enum=False``). Unica eccezione: il vettore di `tender_embeddings`
(ADR-017) è il tipo `vector` di pgvector su PostgreSQL e JSON su SQLite (`EmbeddingVector`).
"""

from __future__ import annotations

import enum
import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    DDL,
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    cast,
    event,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy import false as sa_false
from sqlalchemy.dialects.postgresql.base import ischema_names as pg_ischema_names
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import DateTime, TypeDecorator, TypeEngine, UserDefinedType

from backend.domain.timeutil import utcnow

# Convenzione di denominazione: vincoli e indici hanno nomi stabili (serve ad Alembic).
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class UtcDateTime(TypeDecorator[datetime]):
    """Data e ora con fuso: scrive sempre in UTC e rilegge sempre con fuso UTC.

    SQLite non conserva il fuso (rilegge datetime senza fuso); PostgreSQL sì. Con questo tipo
    il codice vede lo stesso valore su entrambi. Non cambia lo schema (`TIMESTAMP WITH TIME
    ZONE`): nessuna migrazione. Un datetime senza fuso si considera già UTC.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:  # come faceva SQLite: un valore senza fuso si considera UTC
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class PgVector(UserDefinedType[list[float]]):
    """Tipo `vector` di pgvector, con dimensione (`vector(1024)`) o senza (`vector`)."""

    cache_ok = True

    def __init__(self, dimensions: int | None = None) -> None:
        self.dimensions = dimensions

    def get_col_spec(self, **kw: Any) -> str:
        return "VECTOR" if self.dimensions is None else f"VECTOR({int(self.dimensions)})"

    def bind_expression(self, bindvalue: Any) -> ColumnElement[Any]:
        # Il valore arriva come testo "[1.0,2.0,...]": il cast lo rende un vettore.
        return cast(bindvalue, self)


# Riflessione dello schema (Alembic): PostgreSQL riconosce il tipo `vector` senza avvisi.
pg_ischema_names["vector"] = PgVector


def vector_literal(values: list[float]) -> str:
    """Formato testuale di pgvector: `[1.0,2.0,3.0]`."""
    return "[" + ",".join(repr(float(v)) for v in values) + "]"


class EmbeddingVector(TypeDecorator[list[float]]):
    """Vettore portabile: `vector` (pgvector) su PostgreSQL, lista JSON su SQLite (ADR-017).

    SQLite non ha pgvector (ADR-007): lì la somiglianza si calcola in Python.
    """

    impl = JSON
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> TypeEngine[Any]:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PgVector())
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value: list[float] | None, dialect: Any) -> Any:
        if value is None:
            return None
        if dialect.name == "postgresql":
            return vector_literal(value)
        return [float(v) for v in value]

    def process_result_value(self, value: Any, dialect: Any) -> list[float] | None:
        if value is None:
            return None
        if isinstance(value, str):
            return [float(v) for v in json.loads(value)]
        return [float(v) for v in value]


class Base(DeclarativeBase):
    """Base dichiarativa condivisa da tutti i modelli."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class DocumentStatus(enum.StrEnum):
    DOWNLOADED = "downloaded"
    NOT_ACCESSIBLE = "not_accessible"
    PENDING = "pending"


class ReportStatus(enum.StrEnum):
    TO_REVIEW = "to_review"
    VERIFIED = "verified"


class VerificationStatus(enum.StrEnum):
    TO_VERIFY = "to_verify"
    VERIFIED = "verified"


class WatchStatus(enum.StrEnum):
    """Stato della gara nella lista "In osservazione" del frontend (migrazione 0002)."""

    NONE = "none"
    WATCHING = "watching"
    TO_DEEPEN = "to_deepen"
    CANDIDATE = "candidate"
    DISCARDED = "discarded"


class DecisionStatus(enum.StrEnum):
    """Decisione presa sulla gara dal frontend (migrazione 0002)."""

    DISCARDED = "discarded"
    MONITORED = "monitored"
    DEEPENED = "deepened"
    CANDIDATE = "candidate"


class FieldGroup(enum.StrEnum):
    """Gruppo di un campo del report: informazioni chiave o requisiti (migrazione 0002)."""

    KEY_INFO = "key_info"
    REQUIREMENTS = "requirements"


class EmbeddingSource(enum.StrEnum):
    """Origine del testo di un vettore: la gara; in futuro le parti dei documenti (ADR-017)."""

    TENDER = "tender"
    DOCUMENT_CHUNK = "document_chunk"


class RunStatus(enum.StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"


def _enum(enum_cls: type[enum.StrEnum], name: str) -> SAEnum:
    """Enum portabile: salvato come stringa, con vincolo CHECK, valori in minuscolo."""
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=20,
        values_callable=lambda e: [m.value for m in e],
    )


class Tender(Base):
    """Una riga per gara (sezione 4.1)."""

    __tablename__ = "tenders"
    __table_args__ = (
        CheckConstraint(
            "relevance_score BETWEEN 1 AND 5",
            name="relevance_score_range",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    publication_number: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    buyer_name: Mapped[str] = mapped_column(String(500))
    buyer_city: Mapped[str | None] = mapped_column(String(200))
    cpv_codes: Mapped[list[str]] = mapped_column(JSON, default=list)
    notice_type: Mapped[str] = mapped_column(String(100))
    estimated_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    currency: Mapped[str | None] = mapped_column(String(3))
    publication_date: Mapped[date] = mapped_column(Date, index=True)
    submission_deadline: Mapped[datetime | None] = mapped_column(UtcDateTime(), index=True)
    ted_url: Mapped[str] = mapped_column(String(1000))
    documents_url: Mapped[str | None] = mapped_column(String(1000))
    # Calcolati da filtri (T2.2) e punteggio (T2.3): la gara si salva solo già valutata.
    relevance_score: Mapped[int] = mapped_column(Integer, index=True)
    is_relevant: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    discard_reason: Mapped[str | None] = mapped_column(String(500))
    parent_publication_number: Mapped[str | None] = mapped_column(String(50))
    raw_data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow, onupdate=utcnow)
    # Lavoro dell'utente sul frontend (migrazione 0002): osservazione e decisione.
    watch_status: Mapped[WatchStatus] = mapped_column(
        _enum(WatchStatus, "watch_status"), default=WatchStatus.NONE, server_default="none"
    )
    watched_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    decision_status: Mapped[DecisionStatus | None] = mapped_column(
        _enum(DecisionStatus, "decision_status")
    )
    decision_reason: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    decided_by: Mapped[str | None] = mapped_column(String(200))

    documents: Mapped[list[Document]] = relationship(
        back_populates="tender", cascade="all, delete-orphan", order_by="Document.id"
    )
    report: Mapped[Report | None] = relationship(
        back_populates="tender", cascade="all, delete-orphan", uselist=False
    )
    embeddings: Mapped[list[TenderEmbedding]] = relationship(
        back_populates="tender", cascade="all, delete-orphan"
    )


class Document(Base):
    """Documento di gara (sezione 4.2)."""

    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    tender_id: Mapped[int] = mapped_column(ForeignKey("tenders.id"), index=True)
    name: Mapped[str] = mapped_column(String(500))
    url: Mapped[str | None] = mapped_column(String(1000))
    status: Mapped[DocumentStatus] = mapped_column(
        _enum(DocumentStatus, "document_status"), default=DocumentStatus.PENDING
    )
    local_path: Mapped[str | None] = mapped_column(String(1000))
    downloaded_at: Mapped[datetime | None] = mapped_column(UtcDateTime())

    tender: Mapped[Tender] = relationship(back_populates="documents")


class Report(Base):
    """Report generato con la Skill; al massimo uno per gara (sezione 4.3, ADR-008)."""

    __tablename__ = "reports"
    __table_args__ = (UniqueConstraint("tender_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tender_id: Mapped[int] = mapped_column(ForeignKey("tenders.id"))
    summary: Mapped[str] = mapped_column(Text)
    status: Mapped[ReportStatus] = mapped_column(
        _enum(ReportStatus, "report_status"), default=ReportStatus.TO_REVIEW
    )
    generated_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
    ai_label: Mapped[str] = mapped_column(String(500))

    tender: Mapped[Tender] = relationship(back_populates="report")
    fields: Mapped[list[ReportField]] = relationship(
        back_populates="report", cascade="all, delete-orphan", order_by="ReportField.id"
    )


class ReportField(Base):
    """Singolo campo di un report (sezione 4.4)."""

    __tablename__ = "report_fields"

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id"), index=True)
    label: Mapped[str] = mapped_column(String(200))
    value: Mapped[str] = mapped_column(Text)
    original_value: Mapped[str | None] = mapped_column(Text)
    source_doc: Mapped[str] = mapped_column(String(500))
    source_page: Mapped[int | None] = mapped_column(Integer)
    is_critical: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    group: Mapped[FieldGroup] = mapped_column(
        _enum(FieldGroup, "field_group"), default=FieldGroup.KEY_INFO, server_default="key_info"
    )
    verification_status: Mapped[VerificationStatus] = mapped_column(
        _enum(VerificationStatus, "verification_status"), default=VerificationStatus.TO_VERIFY
    )
    reviewer: Mapped[str | None] = mapped_column(String(200))
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime())

    report: Mapped[Report] = relationship(back_populates="fields")


class IngestionRun(Base):
    """Storico delle esecuzioni del job giornaliero (sezione 4.5, ADR-009)."""

    __tablename__ = "ingestion_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_date: Mapped[date] = mapped_column(Date, index=True)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    status: Mapped[RunStatus] = mapped_column(
        _enum(RunStatus, "run_status"), default=RunStatus.RUNNING
    )
    fetched_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    new_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    relevant_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error_message: Mapped[str | None] = mapped_column(Text)


class TenderEmbedding(Base):
    """Vettore di una gara per la ricerca per significato (sezione 4.6, ADR-017).

    Un vettore per gara, origine, parte e modello. `source = document_chunk` con `document_id` e
    `chunk_index` è previsto per i documenti divisi in parti, non ancora implementato.
    L'indice HNSW (coseno) è parziale per modello e si crea con `vector_index_ddl`, non qui.
    """

    __tablename__ = "tender_embeddings"
    __table_args__ = (
        UniqueConstraint("tender_id", "source", "chunk_index", "model"),
        CheckConstraint("dimensions > 0", name="dimensions_positive"),
        CheckConstraint("chunk_index >= 0", name="chunk_index_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tender_id: Mapped[int] = mapped_column(ForeignKey("tenders.id", ondelete="CASCADE"), index=True)
    source: Mapped[EmbeddingSource] = mapped_column(
        _enum(EmbeddingSource, "embedding_source"),
        default=EmbeddingSource.TENDER,
        server_default="tender",
    )
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    chunk_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    model: Mapped[str] = mapped_column(String(200))
    dimensions: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    embedding: Mapped[list[float]] = mapped_column(EmbeddingVector())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=utcnow)

    tender: Mapped[Tender] = relationship(back_populates="embeddings")


# La colonna `vector` richiede l'estensione: anche `create_all` (test PostgreSQL) la crea prima.
event.listen(
    TenderEmbedding.__table__,
    "before_create",
    DDL("CREATE EXTENSION IF NOT EXISTS vector").execute_if(dialect="postgresql"),
)


def vector_index_name(model: str, dimensions: int) -> str:
    """Nome stabile dell'indice HNSW del modello (sotto i 63 caratteri di PostgreSQL)."""
    digest = hashlib.sha256(model.encode("utf-8")).hexdigest()[:12]
    return f"ix_tender_embeddings_hnsw_{digest}_{int(dimensions)}"


def vector_index_ddl(model: str, dimensions: int) -> str:
    """`CREATE INDEX` HNSW (coseno), parziale per modello e con cast alla sua dimensione.

    È la forma raccomandata da pgvector per una colonna `vector` senza dimensione fissa: ogni
    modello ha il suo indice e la ricerca usa lo stesso cast. Il nome del modello deve essere
    già validato (`embeddings.validate_model_name`): finisce nel testo SQL.
    """
    if "'" in model:
        raise ValueError("nome del modello non valido")
    dims = int(dimensions)
    return (
        f"CREATE INDEX IF NOT EXISTS {vector_index_name(model, dims)} ON tender_embeddings "
        f"USING hnsw ((embedding::vector({dims})) vector_cosine_ops) "
        f"WHERE model = '{model}' AND dimensions = {dims}"
    )


def include_object(
    obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    """Filtro di Alembic: gli indici HNSW per modello non sono nei modelli (`vector_index_ddl`).

    Si usa in `migrations/env.py` e nei test che confrontano schema e modelli.
    """
    return not (type_ == "index" and (name or "").startswith("ix_tender_embeddings_hnsw_"))
