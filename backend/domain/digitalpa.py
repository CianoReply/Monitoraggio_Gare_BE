"""Documenti di gara dalle piattaforme DigitalPA (`<ente>.acquistitelematici.it`), T7.1.

La pagina pubblica di una gara (`/tender/<id>`) contiene già l'elenco dei documenti: il componente
`dms-tender-fe-list` riceve nell'attributo `docs` un JSON codificato in base64, con titolo, nome
del file, dimensione e impronta SHA-512 di ogni documento. I file si scaricano senza login da
`/tender/documenti/<id documento>/<nome file>?dmsDoc=true` (lo stesso indirizzo usato dal pulsante
"Scarica" della pagina). Ci sono poi i moduli da compilare (DGUE, fac-simile), collegati
direttamente come `/tender/moduli/<id>/<nome file>`.

Il robots.txt delle istanze osservate vieta solo `/registrazione`: pagina della gara e documenti
sono consentiti. Verificato il 2026-12-16 sulle gare CRUI 183 e Ambiente SpA 1429; il formato è
interno alla piattaforma e può cambiare (in quel caso la pagina non dà documenti e resta il link).

Questo modulo fa solo il riconoscimento del link e la lettura della pagina, senza rete: il
download e i controlli di sicurezza restano in `documents.py`.
"""

from __future__ import annotations

import base64
import binascii
import html
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse

logger = logging.getLogger(__name__)

DIGITALPA_DOMAIN = "acquistitelematici.it"
_TENDER_PATH = re.compile(r"^/tender/(\d+)/?$")
_DOCS_ATTRIBUTE = re.compile(r"""\bdocs=(['"])([A-Za-z0-9+/=\s]+)\1""")
_MODULE_LINK = re.compile(r"""href=(['"])(/tender/moduli/\d+/[^'"]+)\1""")


@dataclass(frozen=True)
class PlatformDocument:
    """Un documento elencato dalla piattaforma: nome del file e link per scaricarlo."""

    name: str
    url: str


def is_digitalpa_tender_url(url: str | None) -> bool:
    """Indica se `url` è la pagina di una gara DigitalPA (`https://<ente>.acquistitelematici.it/tender/<id>`)."""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if host != DIGITALPA_DOMAIN and not host.endswith("." + DIGITALPA_DOMAIN):
        return False
    return _TENDER_PATH.match(parsed.path) is not None


def _decode_docs(encoded: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(base64.b64decode("".join(encoded.split()), validate=True))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        logger.warning("Elenco dei documenti DigitalPA non leggibile: %s", exc)
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _is_empty(item: dict[str, Any]) -> bool:
    for index in item.get("indexes") or []:
        if (
            isinstance(index, dict)
            and index.get("key") == "docIsEmpty"
            and index.get("value") == "1"
        ):
            return True
    return False


def _file_of(item: dict[str, Any]) -> dict[str, Any] | None:
    file = item.get("file")
    if not isinstance(file, dict):
        revision = item.get("workingRevision")
        file = revision.get("file") if isinstance(revision, dict) else None
    return file if isinstance(file, dict) else None


def parse_tender_documents(page_html: str, page_url: str) -> list[PlatformDocument]:
    """Estrae dalla pagina di una gara DigitalPA i documenti scaricabili, senza duplicati.

    Comprende i documenti di gara (bando, disciplinare, capitolato, ...) dell'attributo `docs` e i
    moduli da compilare collegati in `/tender/moduli/`. I link sono assoluti (host della pagina).
    Una pagina senza elenco (o con un formato diverso) dà una lista vuota.
    """
    found: list[PlatformDocument] = []
    seen: set[str] = set()

    def add(name: str, url: str) -> None:
        if url not in seen:
            seen.add(url)
            found.append(PlatformDocument(name=name, url=url))

    for match in _DOCS_ATTRIBUTE.finditer(page_html):
        for item in _decode_docs(html.unescape(match.group(2))):
            file = _file_of(item)
            doc_id = item.get("id")
            filename = str((file or {}).get("filename") or "").strip()
            if _is_empty(item) or not isinstance(doc_id, int) or not filename:
                continue
            path = f"/tender/documenti/{doc_id}/{quote(filename)}?dmsDoc=true"
            add(filename, urljoin(page_url, path))

    for match in _MODULE_LINK.finditer(page_html):
        path = html.unescape(match.group(2))
        add(unquote(path.rsplit("/", 1)[-1]), urljoin(page_url, path))

    return found
