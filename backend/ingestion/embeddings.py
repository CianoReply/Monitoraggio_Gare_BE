"""Calcolo dei vettori delle gare per la ricerca per significato (ADR-017, T6.2).

Il job giornaliero chiama `embed_missing` dopo il salvataggio delle gare. Se il servizio di
embedding non risponde, il ciclo si ferma con un warning e la raccolta NON fallisce: le gare
rimaste senza vettore (o con un testo cambiato, per esempio dopo una rettifica) sono riprese al
giro successivo, perché si cercano sempre tutte, non solo quelle del giorno.

A mano, per le gare già presenti o dopo un cambio di modello:

    python -m backend.ingestion.embeddings [--rebuild] [--limit N] [--delete-other-models]

I log contengono solo id e conteggi, mai titoli, descrizioni o testi inviati al servizio.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from backend.domain import repository
from backend.domain.embeddings import (
    Embedder,
    EmbeddingError,
    EmbeddingSettings,
    HttpEmbedder,
    content_hash,
    load_embedding_settings,
    tender_text,
)

logger = logging.getLogger(__name__)

SCAN_PAGE_SIZE = 500  # gare lette per volta dal database per cercare i vettori mancanti


@dataclass
class EmbeddingSummary:
    """Esito di un giro di calcolo dei vettori."""

    computed: int = 0
    skipped_up_to_date: int = 0
    remaining: int = 0
    stopped_by_error: bool = False
    error_message: str | None = None


def embed_missing(
    session_factory: sessionmaker[Session],
    embedder: Embedder,
    *,
    max_chars: int,
    batch_size: int,
    limit: int | None = None,
    rebuild: bool = False,
) -> EmbeddingSummary:
    """Calcola i vettori mancanti o non aggiornati del modello di `embedder`.

    Un vettore va (ri)calcolato se manca, se il testo della gara è cambiato (impronta diversa) o,
    con `rebuild=True`, sempre. Si salva un lotto alla volta (commit per lotto): un errore del
    servizio ferma il ciclo senza perdere i lotti già salvati e senza sollevare eccezioni.
    `limit` limita il numero di vettori calcolati in questo giro.
    """
    if batch_size < 1 or max_chars < 1:
        raise ValueError("batch_size e max_chars devono essere >= 1")
    summary = EmbeddingSummary()
    model, dimensions = embedder.model, embedder.dimensions
    with session_factory() as session:
        after_id = 0
        batch: list[tuple[int, str, str]] = []  # (id, testo, impronta)
        while True:
            candidates = repository.list_embedding_candidates(
                session, model, dimensions, after_id=after_id, limit=SCAN_PAGE_SIZE
            )
            if not candidates:
                break
            after_id = candidates[-1].tender_id
            for candidate in candidates:
                text = tender_text(candidate.title, candidate.description, max_chars)
                digest = content_hash(text)
                if not rebuild and candidate.stored_hash == digest:
                    summary.skipped_up_to_date += 1
                    continue
                if limit is not None and summary.computed + len(batch) >= limit:
                    break
                batch.append((candidate.tender_id, text, digest))
                if len(batch) >= batch_size and not _save_batch(session, embedder, batch, summary):
                    return _finish(session, embedder, summary)
            if limit is not None and summary.computed + len(batch) >= limit:
                break
        if batch:
            _save_batch(session, embedder, batch, summary)
        return _finish(session, embedder, summary)


def _save_batch(
    session: Session,
    embedder: Embedder,
    batch: list[tuple[int, str, str]],
    summary: EmbeddingSummary,
) -> bool:
    """Calcola e salva un lotto; `False` (e lotto scartato) se il servizio non risponde."""
    try:
        vectors = embedder.embed_documents([text for _, text, _ in batch])
    except EmbeddingError as exc:
        summary.stopped_by_error = True
        summary.error_message = str(exc)
        logger.warning(
            "Vettori non calcolati per %d gare (prima id %d): %s. Ripresi al prossimo giro.",
            len(batch),
            batch[0][0],
            exc,
        )
        batch.clear()
        return False
    for (tender_id, _, digest), vector in zip(batch, vectors, strict=True):
        repository.save_tender_embedding(
            session,
            tender_id,
            model=embedder.model,
            dimensions=embedder.dimensions,
            content_hash=digest,
            vector=vector,
        )
    session.commit()
    summary.computed += len(batch)
    batch.clear()
    return True


def _finish(session: Session, embedder: Embedder, summary: EmbeddingSummary) -> EmbeddingSummary:
    summary.remaining = repository.count_tenders_without_embedding(
        session, embedder.model, embedder.dimensions
    )
    logger.info(
        "Vettori %s: calcolati %d, già aggiornati %d, gare ancora senza vettore %d%s",
        embedder.model,
        summary.computed,
        summary.skipped_up_to_date,
        summary.remaining,
        " (interrotto: servizio non disponibile)" if summary.stopped_by_error else "",
    )
    return summary


def embed_after_ingestion(
    session_factory: sessionmaker[Session],
    settings: EmbeddingSettings | None,
    embedder: Embedder | None = None,
) -> EmbeddingSummary | None:
    """Passo del job giornaliero: non solleva mai eccezioni (la raccolta non deve fallire).

    Senza configurazione (`EMBEDDING_URL` vuota) il passo è saltato e restituisce `None`.
    """
    if settings is None:
        logger.info(
            "Ricerca per significato non configurata (EMBEDDING_URL vuota): vettori saltati"
        )
        return None
    own_client = embedder is None
    client = embedder or HttpEmbedder(settings)
    try:
        return embed_missing(
            session_factory,
            client,
            max_chars=settings.max_chars,
            batch_size=settings.batch_size,
        )
    except Exception:
        logger.exception("Calcolo dei vettori non riuscito: sarà ripreso al prossimo giro")
        return None
    finally:
        if own_client and isinstance(client, HttpEmbedder):
            client.close()


def main(argv: list[str] | None = None) -> int:
    """Comando a mano: 0 se tutto è calcolato, 1 se restano gare, 2 se non configurato."""
    import argparse

    from backend.domain.config import ConfigError
    from backend.domain.database import create_db_engine, create_session_factory
    from backend.ingestion.logging_config import configure_logging

    parser = argparse.ArgumentParser(
        description="Calcola i vettori delle gare per la ricerca per significato (ADR-017)"
    )
    parser.add_argument(
        "--rebuild", action="store_true", help="ricalcola anche i vettori già aggiornati"
    )
    parser.add_argument("--limit", type=int, help="numero massimo di vettori da calcolare")
    parser.add_argument(
        "--delete-other-models",
        action="store_true",
        help="cancella i vettori dei modelli diversi da EMBEDDING_MODEL (cambio di modello)",
    )
    args = parser.parse_args(argv)
    configure_logging()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit deve essere >= 1")
    try:
        settings = load_embedding_settings()
    except ConfigError as exc:
        logger.error("Configurazione dei vettori non valida: %s", exc)
        return 2
    if settings is None:
        logger.error("EMBEDDING_URL non impostata: nessun servizio di embedding da usare")
        return 2
    factory = create_session_factory(create_db_engine())
    with factory() as session:
        if repository.ensure_vector_index(session, settings.model, settings.dimensions):
            logger.info("Indice HNSW del modello %s presente", settings.model)
        if args.delete_other_models:
            deleted = repository.delete_embeddings_of_other_models(session, settings.model)
            logger.info("Cancellati %d vettori di altri modelli", deleted)
        session.commit()
    embedder = HttpEmbedder(settings)
    try:
        summary = embed_missing(
            factory,
            embedder,
            max_chars=settings.max_chars,
            batch_size=settings.batch_size,
            limit=args.limit,
            rebuild=args.rebuild,
        )
    finally:
        embedder.close()
    return 0 if summary.remaining == 0 and not summary.stopped_by_error else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
