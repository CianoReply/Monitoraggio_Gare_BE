"""Dipendenze condivise dei router: sessione del database, orologio, dipendenze del job."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import lru_cache

from sqlalchemy.orm import Session, sessionmaker

from backend.domain.config import ConfigError
from backend.domain.database import create_db_engine, create_session_factory
from backend.domain.embeddings import (
    Embedder,
    EmbeddingSettings,
    HttpEmbedder,
    load_embedding_settings,
)
from backend.ingestion.pipeline import PipelineDeps

logger = logging.getLogger(__name__)


@lru_cache
def _session_factory() -> sessionmaker[Session]:
    """Factory di sessioni creata alla prima richiesta, con `DATABASE_URL` dall'ambiente."""
    return create_session_factory(create_db_engine())


def session_factory() -> sessionmaker[Session]:
    """Factory di sessioni in cache, condivisa dalle richieste e dal job avviato da `POST /runs`."""
    return _session_factory()


def get_session() -> Iterator[Session]:
    """Una sessione per richiesta, chiusa al termine. Nei test si sostituisce con un override."""
    with _session_factory()() as session:
        yield session


def get_now() -> datetime:
    """Istante attuale (UTC). Nei test si sostituisce per avere date fisse."""
    return datetime.now(UTC)


def get_pipeline_deps() -> PipelineDeps | None:
    """Dipendenze del job di ingestion: `None` = quelle reali (database, TED). Override nei test."""
    return None


class QueryEmbedder:
    """Vettori delle query per la ricerca per significato, con cache delle ultime frasi.

    La cache evita di richiamare il servizio a ogni pagina della stessa ricerca e limita il
    carico sul servizio (l'API non ha autenticazione, ADR-015).
    """

    def __init__(self, embedder: Embedder, settings: EmbeddingSettings, cache_size: int = 256):
        self.embedder = embedder
        self.settings = settings
        self._cached = lru_cache(maxsize=cache_size)(self._embed)

    def _embed(self, query: str) -> tuple[float, ...]:
        return tuple(self.embedder.embed_query(query))

    def embed_query(self, query: str) -> list[float]:
        """Vettore di `query` (spazi normalizzati); `EmbeddingError` se il servizio non risponde."""
        return list(self._cached(" ".join(query.split())))


@lru_cache
def _query_embedder() -> QueryEmbedder | None:
    try:
        settings = load_embedding_settings()
    except ConfigError:
        logger.exception("Configurazione dei vettori non valida: ricerca per significato spenta")
        return None
    if settings is None:
        return None
    return QueryEmbedder(HttpEmbedder(settings), settings)


def get_query_embedder() -> QueryEmbedder | None:
    """Servizio di embedding da `EMBEDDING_*`; `None` se non configurato. Override nei test."""
    return _query_embedder()
