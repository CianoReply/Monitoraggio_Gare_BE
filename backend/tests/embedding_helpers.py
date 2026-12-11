"""Embedding finto e deterministico per i test (ADR-017): nessuna rete, nessun modello.

Ogni parola nota appartiene a un "concetto"; il vettore conta le parole di ciascun concetto.
Così "cybersecurity" è vicina a "SOC" e a "protezione dei dati" come con un modello vero, e i
risultati dei test sono sempre gli stessi.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

CONCEPTS: tuple[tuple[str, ...], ...] = (
    ("cybersecurity", "sicurezza", "soc", "protezione", "dati", "vulnerabilità", "minacce"),
    ("cloud", "migrazione", "datacenter", "hosting", "infrastruttura"),
    ("software", "sviluppo", "applicazioni", "gestionale", "manutenzione", "evolutiva"),
    ("pulizia", "mensa", "arredi", "edilizia"),
)
DIMENSIONS = len(CONCEPTS) + 1  # l'ultimo valore è un piccolo termine costante


class FakeEmbedder:
    """Stessa interfaccia di `HttpEmbedder`; registra le chiamate; può simulare un guasto."""

    def __init__(self, model: str = "fake-model", *, fail: bool = False) -> None:
        self._model = model
        self.fail = fail
        self.document_calls: list[list[str]] = []
        self.query_calls: list[str] = []

    @property
    def model(self) -> str:
        return self._model

    @property
    def dimensions(self) -> int:
        return DIMENSIONS

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        from backend.domain.embeddings import EmbeddingError

        if self.fail:
            raise EmbeddingError("servizio di embedding non raggiungibile (finto)")
        self.document_calls.append(list(texts))
        return [vector_for(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        from backend.domain.embeddings import EmbeddingError

        if self.fail:
            raise EmbeddingError("servizio di embedding non raggiungibile (finto)")
        self.query_calls.append(text)
        return vector_for(text)


def vector_for(text: str) -> list[float]:
    """Vettore del testo: parole di ogni concetto contate, più un termine costante 0.1."""
    words = re.findall(r"\w+", text.lower())
    vector = [float(sum(word in concept for word in words)) for concept in CONCEPTS]
    return [*vector, 0.1]
