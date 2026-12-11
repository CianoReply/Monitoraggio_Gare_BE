"""vettori per la ricerca per significato (ADR-017)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11

Su PostgreSQL crea l'estensione pgvector, la tabella `tender_embeddings` e l'indice HNSW (coseno)
del modello predefinito; su SQLite (test) solo la tabella, con il vettore in JSON.
Un altro modello non richiede una migrazione: il comando `python -m backend.ingestion.embeddings`
crea il suo indice prima di calcolare i vettori.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from backend.domain.embeddings import DEFAULT_DIMENSIONS, DEFAULT_MODEL
from backend.domain.models import EmbeddingVector, vector_index_ddl, vector_index_name

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if _is_postgres():
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "tender_embeddings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tender_id", sa.Integer(), nullable=False),
        sa.Column(
            "source",
            sa.Enum(
                "tender",
                "document_chunk",
                name="embedding_source",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            server_default="tender",
            nullable=False,
        ),
        sa.Column("document_id", sa.Integer(), nullable=True),
        sa.Column("chunk_index", sa.Integer(), server_default="0", nullable=False),
        sa.Column("model", sa.String(length=200), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("embedding", EmbeddingVector(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("dimensions > 0", name=op.f("ck_tender_embeddings_dimensions_positive")),
        sa.CheckConstraint(
            "chunk_index >= 0", name=op.f("ck_tender_embeddings_chunk_index_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["tender_id"],
            ["tenders.id"],
            name=op.f("fk_tender_embeddings_tender_id_tenders"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            name=op.f("fk_tender_embeddings_document_id_documents"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tender_embeddings")),
        sa.UniqueConstraint(
            "tender_id",
            "source",
            "chunk_index",
            "model",
            name=op.f("uq_tender_embeddings_tender_id_source_chunk_index_model"),
        ),
    )
    op.create_index(
        op.f("ix_tender_embeddings_tender_id"), "tender_embeddings", ["tender_id"], unique=False
    )
    if _is_postgres():
        op.execute(vector_index_ddl(DEFAULT_MODEL, DEFAULT_DIMENSIONS))


def downgrade() -> None:
    if _is_postgres():
        op.execute(f"DROP INDEX IF EXISTS {vector_index_name(DEFAULT_MODEL, DEFAULT_DIMENSIONS)}")
    op.drop_index(op.f("ix_tender_embeddings_tender_id"), table_name="tender_embeddings")
    op.drop_table("tender_embeddings")
    if _is_postgres():
        op.execute("DROP EXTENSION IF EXISTS vector")
