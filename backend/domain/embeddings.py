"""Vettori per la ricerca per significato (ADR-017): testo della gara, configurazione e client HTTP.

Il servizio di embedding è esterno al backend e si raggiunge solo all'indirizzo configurato
(`EMBEDDING_URL`), mai da un valore arrivato con una richiesta. Il protocollo è quello
OpenAI-compatibile (`POST <EMBEDDING_URL>/embeddings`), parlato da Ollama, Text Embeddings
Inference, vLLM e dai servizi a pagamento: cambiare servizio è solo configurazione.

I messaggi d'errore e i log non contengono mai i testi (titoli, descrizioni, query).
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from backend.domain.config import DEFAULT_CONFIG_PATH, ConfigError, load_raw_config

DEFAULT_MODEL = "qwen3-embedding:0.6b"
DEFAULT_DIMENSIONS = 1024
DEFAULT_TIMEOUT_SECONDS = 10.0
# Limite HNSW di pgvector per il tipo `vector` (indici oltre non si possono creare).
MAX_INDEXED_DIMENSIONS = 2000
_MODEL_NAME = re.compile(r"^[A-Za-z0-9._:/@-]{1,200}$")


class EmbeddingError(RuntimeError):
    """Il servizio di embedding non è raggiungibile o ha risposto in modo non valido."""


@dataclass(frozen=True)
class EmbeddingSettings:
    """Configurazione completa: variabili d'ambiente (servizio) + `config.toml` (testi, soglie)."""

    url: str
    model: str
    dimensions: int
    timeout_seconds: float
    api_key: str | None
    max_chars: int
    batch_size: int
    query_instruction: str
    min_similarity: float


class Embedder(Protocol):
    """Ciò che serve a pipeline e API: il client vero o uno finto nei test."""

    @property
    def model(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def validate_model_name(model: str) -> str:
    """Nome del modello ammesso (lettere, cifre e `._:/@-`): finisce in SQL e nei nomi indice."""
    if not _MODEL_NAME.fullmatch(model):
        raise ConfigError(f"Nome del modello di embedding non valido: {model!r}")
    return model


def tender_text(title: str, description: str | None, max_chars: int) -> str:
    """Testo trasformato in vettore: titolo e descrizione, spazi compattati, al massimo `max_chars`.

    Ente e CPV restano filtri esatti e non entrano nel testo (ADR-017).
    """
    parts = [" ".join(title.split())]
    if description and description.strip():
        parts.append(" ".join(description.split()))
    return "\n\n".join(parts)[:max_chars]


def content_hash(text: str) -> str:
    """SHA-256 del testo inviato: se cambia (es. rettifica) il vettore va ricalcolato."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def query_text(query: str, instruction: str, max_chars: int) -> str:
    """Testo della query: con l'istruzione del modello se prevista (`Instruct: ...\\nQuery:...`)."""
    cleaned = " ".join(query.split())[:max_chars]
    return f"Instruct: {instruction}\nQuery:{cleaned}" if instruction else cleaned


def _env(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def _model_section(raw: dict[str, Any], model: str, path: Path) -> dict[str, Any]:
    models = raw.get("models", {})
    if not isinstance(models, dict):
        raise ConfigError(f"{path}: embeddings.models deve essere una tabella")
    section = models.get(model, {})
    if not isinstance(section, dict):
        raise ConfigError(f"{path}: embeddings.models.{model!r} deve essere una tabella")
    return section


def load_embedding_settings(
    env: Mapping[str, str] | None = None, path: Path | None = None
) -> EmbeddingSettings | None:
    """Legge la configurazione; `None` se `EMBEDDING_URL` è vuota (ricerca per significato spenta).

    Ambiente: `EMBEDDING_URL` (es. `http://localhost:11434/v1`), `EMBEDDING_MODEL`,
    `EMBEDDING_DIMENSIONS`, `EMBEDDING_TIMEOUT`, `EMBEDDING_API_KEY` (solo servizi a pagamento).
    `config.toml`, sezione `[embeddings]`: lunghezza massima dei testi, lotti, istruzione e soglia
    per modello. Valori non validi sollevano `ConfigError`.
    """
    env = os.environ if env is None else env
    url = _env(env, "EMBEDDING_URL").rstrip("/")
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError("EMBEDDING_URL deve essere un indirizzo http:// o https://")
    model = validate_model_name(_env(env, "EMBEDDING_MODEL") or DEFAULT_MODEL)
    try:
        dimensions = int(_env(env, "EMBEDDING_DIMENSIONS") or DEFAULT_DIMENSIONS)
        timeout = float(_env(env, "EMBEDDING_TIMEOUT") or DEFAULT_TIMEOUT_SECONDS)
    except ValueError as exc:
        raise ConfigError("EMBEDDING_DIMENSIONS e EMBEDDING_TIMEOUT devono essere numeri") from exc
    if not 1 <= dimensions <= MAX_INDEXED_DIMENSIONS:
        raise ConfigError(f"EMBEDDING_DIMENSIONS deve essere tra 1 e {MAX_INDEXED_DIMENSIONS}")
    if not 0 < timeout <= 300:
        raise ConfigError("EMBEDDING_TIMEOUT deve essere tra 0 e 300 secondi")

    path = path or DEFAULT_CONFIG_PATH
    raw = load_raw_config(path).get("embeddings")
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: manca la sezione [embeddings]")
    max_chars = raw.get("max_chars")
    batch_size = raw.get("batch_size")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1:
        raise ConfigError(f"{path}: embeddings.max_chars deve essere un intero >= 1")
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or batch_size < 1:
        raise ConfigError(f"{path}: embeddings.batch_size deve essere un intero >= 1")
    model_cfg = _model_section(raw, model, path)
    instruction = model_cfg.get("query_instruction", "")
    threshold = model_cfg.get("min_similarity", raw.get("default_min_similarity"))
    if not isinstance(instruction, str):
        raise ConfigError(f"{path}: query_instruction deve essere un testo")
    if isinstance(threshold, bool) or not isinstance(threshold, int | float):
        raise ConfigError(f"{path}: manca min_similarity per il modello {model!r}")
    if not -1 <= threshold <= 1:
        raise ConfigError(f"{path}: min_similarity deve essere tra -1 e 1")
    return EmbeddingSettings(
        url=url,
        model=model,
        dimensions=dimensions,
        timeout_seconds=timeout,
        api_key=_env(env, "EMBEDDING_API_KEY") or None,
        max_chars=max_chars,
        batch_size=batch_size,
        query_instruction=instruction.strip(),
        min_similarity=float(threshold),
    )


class HttpEmbedder:
    """Client del servizio di embedding (protocollo OpenAI-compatibile, `POST /embeddings`)."""

    def __init__(self, settings: EmbeddingSettings, client: httpx.Client | None = None) -> None:
        self.settings = settings
        headers = {"Authorization": f"Bearer {settings.api_key}"} if settings.api_key else {}
        # Nessun redirect: l'indirizzo è solo quello configurato.
        self._client = client or httpx.Client(
            timeout=settings.timeout_seconds, follow_redirects=False, headers=headers
        )

    @property
    def model(self) -> str:
        return self.settings.model

    @property
    def dimensions(self) -> int:
        return self.settings.dimensions

    def close(self) -> None:
        self._client.close()

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Vettori dei testi delle gare, nello stesso ordine. Testi accorciati a `max_chars`."""
        if not texts:
            return []
        return self._embed([t[: self.settings.max_chars] for t in texts])

    def embed_query(self, text: str) -> list[float]:
        """Vettore della frase cercata, con l'istruzione del modello se configurata."""
        prepared = query_text(text, self.settings.query_instruction, self.settings.max_chars)
        return self._embed([prepared])[0]

    def _embed(self, inputs: list[str]) -> list[list[float]]:
        try:
            response = self._client.post(
                f"{self.settings.url}/embeddings",
                json={"model": self.settings.model, "input": inputs},
            )
        except httpx.TimeoutException as exc:
            raise EmbeddingError("servizio di embedding: tempo scaduto") from exc
        except httpx.HTTPError as exc:
            raise EmbeddingError(
                f"servizio di embedding non raggiungibile ({exc.__class__.__name__})"
            ) from exc
        if response.status_code != 200:
            raise EmbeddingError(f"servizio di embedding: risposta HTTP {response.status_code}")
        try:
            data = response.json()["data"]
            ordered = sorted(data, key=lambda item: item["index"])
            vectors = [[float(v) for v in item["embedding"]] for item in ordered]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError("servizio di embedding: risposta non valida") from exc
        return check_vectors(vectors, len(inputs), self.settings.dimensions)


def check_vectors(vectors: list[list[float]], expected: int, dimensions: int) -> list[list[float]]:
    """Controlla numero, dimensione e valori finiti dei vettori ricevuti (`EmbeddingError`)."""
    if len(vectors) != expected:
        raise EmbeddingError(
            f"servizio di embedding: {len(vectors)} vettori ricevuti, {expected} attesi"
        )
    for vector in vectors:
        if len(vector) != dimensions:
            raise EmbeddingError(
                f"servizio di embedding: vettore di {len(vector)} valori, {dimensions} attesi"
            )
        if not all(math.isfinite(v) for v in vector):
            raise EmbeddingError("servizio di embedding: vettore con valori non finiti")
    return vectors


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Somiglianza del coseno (da -1 a 1); 0 se uno dei vettori è nullo. Usata su SQLite."""
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0
