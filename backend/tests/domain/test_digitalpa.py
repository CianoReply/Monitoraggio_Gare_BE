"""Test del connettore DigitalPA (T7.1): riconoscimento del link, lettura della pagina, download.

Nessuna rete: la pagina è la fixture `digitalpa_tender_183.html` (estratto della gara CRUI 183) e
le risposte HTTP arrivano da `httpx.MockTransport`.
"""

import base64
import socket
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from backend.domain import documents as documents_module
from backend.domain.config import DocumentsConfig, load_documents_config
from backend.domain.digitalpa import (
    PlatformDocument,
    is_digitalpa_tender_url,
    parse_tender_documents,
)
from backend.domain.documents import (
    PLATFORM_DOCUMENT_NAME,
    DocumentDownloadError,
    DocumentTooLargeError,
    DownloadOutcome,
    document_file,
    download_tender_documents,
    fetch_page,
    process_tender_documents,
)
from backend.domain.models import DocumentStatus, Tender
from backend.domain.repository import upsert_tender
from backend.domain.schemas import TenderEvaluation
from backend.tests.domain.conftest import make_tender

FIXTURE = Path(__file__).parents[1] / "fixtures" / "digitalpa_tender_183.html"
PAGE_URL = "https://crui.acquistitelematici.it/tender/183"
HOST = "https://crui.acquistitelematici.it"
PDF_BYTES = b"%PDF-1.7 contenuto di prova"

EXPECTED = [
    PlatformDocument(
        "Disciplinare gara IBM.pdf",
        f"{HOST}/tender/documenti/870/Disciplinare%20gara%20IBM.pdf?dmsDoc=true",
    ),
    PlatformDocument(
        "Capitolato_Tecnico_CRUI_IBM.pdf",
        f"{HOST}/tender/documenti/867/Capitolato_Tecnico_CRUI_IBM.pdf?dmsDoc=true",
    ),
    PlatformDocument(
        "BANDO CRUI IBM.pdf", f"{HOST}/tender/documenti/864/BANDO%20CRUI%20IBM.pdf?dmsDoc=true"
    ),
    PlatformDocument(
        "20261203165102-edgue-request-183.xml",
        f"{HOST}/tender/moduli/2341/20261203165102-edgue-request-183.xml",
    ),
    PlatformDocument(
        "20261203165202-Allegato-2-Schema-di-offerta-economica.docx",
        f"{HOST}/tender/moduli/2348/20261203165202-Allegato-2-Schema-di-offerta-economica.docx",
    ),
]


def fake_getaddrinfo(host: str, port: int, *args: object, **kwargs: object) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(documents_module.socket, "getaddrinfo", fake_getaddrinfo)
    yield


@pytest.fixture
def config() -> DocumentsConfig:
    return load_documents_config()


@pytest.fixture
def page_html() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def platform_handler(page_html: str, calls: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/tender/183":
            return httpx.Response(200, text=page_html, headers={"content-type": "text/html"})
        return httpx.Response(
            200, content=PDF_BYTES, headers={"content-type": "application/octet-stream"}
        )

    return handler


def add_tender(session: Session, url: str = PAGE_URL) -> Tender:
    tender, _ = upsert_tender(
        session,
        make_tender(publication_number="849767-2026", documents_url=url),
        TenderEvaluation(4, True),
    )
    return tender


# --- Riconoscimento del link ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://crui.acquistitelematici.it/tender/183", True),
        ("https://ambientespa.acquistitelematici.it/tender/1429/", True),
        ("http://acquistitelematici.it/tender/864", True),
        ("https://cittalia.acquistitelematici.it", False),
        ("https://cnpadc.acquistitelematici.it/list/tender/esiti", False),
        ("https://crui.acquistitelematici.it/tender/183/details/print-pdf", False),
        ("https://acquistitelematici.it.example.invalid/tender/1", False),
        ("https://fakeacquistitelematici.it/tender/1", False),
        ("ftp://crui.acquistitelematici.it/tender/183", False),
        (None, False),
        ("", False),
    ],
)
def test_is_digitalpa_tender_url(url: str | None, expected: bool) -> None:
    assert is_digitalpa_tender_url(url) is expected


# --- Lettura della pagina ---


def test_parse_tender_documents_from_fixture(page_html: str) -> None:
    # documenti di gara dall'attributo `docs` (quello vuoto escluso), poi i moduli senza duplicati
    assert parse_tender_documents(page_html, PAGE_URL) == EXPECTED


@pytest.mark.parametrize(
    "page",
    [
        "<html><body>nessun elenco</body></html>",
        "<dms-tender-fe-list docs='non-base64!'></dms-tender-fe-list>",
        f"<dms-tender-fe-list docs='{base64.b64encode(b'{"a": 1}').decode()}'>",
        f"<dms-tender-fe-list docs='{base64.b64encode(b'non json').decode()}'>",
    ],
)
def test_parse_tender_documents_unknown_format_gives_empty_list(page: str) -> None:
    assert parse_tender_documents(page, PAGE_URL) == []


# --- Lettura HTTP della pagina ---


def test_fetch_page_returns_text(page_html: str) -> None:
    client = make_client(platform_handler(page_html, []))
    assert "dms-tender-fe-list" in fetch_page(client, PAGE_URL)


@pytest.mark.parametrize(("status", "temporary"), [(404, False), (503, True), (429, True)])
def test_fetch_page_http_errors(status: int, temporary: bool) -> None:
    client = make_client(lambda request: httpx.Response(status))
    with pytest.raises(DocumentDownloadError) as info:
        fetch_page(client, PAGE_URL)
    assert info.value.temporary is temporary


def test_fetch_page_rejects_oversize_page() -> None:
    client = make_client(lambda request: httpx.Response(200, content=b"x" * 2048))
    with pytest.raises(DocumentTooLargeError):
        fetch_page(client, PAGE_URL, max_bytes=1024)


# --- Integrazione con process_tender_documents ---


def test_digitalpa_page_documents_are_registered_and_downloaded(
    session: Session, tmp_path: Path, config: DocumentsConfig, page_html: str
) -> None:
    calls: list[str] = []
    tender = add_tender(session)
    docs = process_tender_documents(
        session,
        tender,
        make_client(platform_handler(page_html, calls)),
        config=config,
        documents_dir=tmp_path,
    )
    platform, *files = docs
    assert (platform.name, platform.url, platform.status) == (
        PLATFORM_DOCUMENT_NAME,
        PAGE_URL,
        DocumentStatus.NOT_ACCESSIBLE,
    )
    assert [(d.name, d.url) for d in files] == [(e.name, e.url) for e in EXPECTED]
    assert all(d.status is DocumentStatus.DOWNLOADED for d in files)
    assert all(Path(d.local_path or "").read_bytes() == PDF_BYTES for d in files)
    assert calls[0] == PAGE_URL and len(calls) == 1 + len(EXPECTED)


def test_digitalpa_second_run_does_not_duplicate_or_redownload(
    session: Session, tmp_path: Path, config: DocumentsConfig, page_html: str
) -> None:
    calls: list[str] = []
    tender = add_tender(session)
    client = make_client(platform_handler(page_html, calls))
    first = process_tender_documents(session, tender, client, config=config, documents_dir=tmp_path)
    calls.clear()
    second = process_tender_documents(
        session, tender, client, config=config, documents_dir=tmp_path
    )
    assert [d.id for d in second] == [d.id for d in first]
    assert calls == [PAGE_URL]  # rilegge solo la pagina, nessun nuovo download


def test_digitalpa_unreadable_page_keeps_platform_link(
    session: Session, tmp_path: Path, config: DocumentsConfig
) -> None:
    tender = add_tender(session)
    docs = process_tender_documents(
        session,
        tender,
        make_client(lambda request: httpx.Response(503)),
        config=config,
        documents_dir=tmp_path,
    )
    assert [(d.name, d.url, d.status) for d in docs] == [
        (PLATFORM_DOCUMENT_NAME, PAGE_URL, DocumentStatus.NOT_ACCESSIBLE)
    ]


def test_digitalpa_failed_file_is_pending(
    session: Session, tmp_path: Path, config: DocumentsConfig, page_html: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tender/183":
            return httpx.Response(200, text=page_html)
        return httpx.Response(503)

    tender = add_tender(session)
    _, *files = process_tender_documents(
        session, tender, make_client(handler), config=config, documents_dir=tmp_path
    )
    assert files and all(d.status is DocumentStatus.PENDING for d in files)


# --- Job senza download e download su richiesta (T7.2) ---


def test_job_mode_registers_only_the_link_without_network(
    session: Session, tmp_path: Path, config: DocumentsConfig
) -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"nessuna richiesta attesa, ricevuta {request.url}")

    tender = add_tender(session)
    docs = process_tender_documents(
        session,
        tender,
        make_client(forbidden),
        config=config,
        documents_dir=tmp_path,
        download=False,
    )
    assert [(d.name, d.status) for d in docs] == [
        (PLATFORM_DOCUMENT_NAME, DocumentStatus.NOT_ACCESSIBLE)
    ]


def test_job_mode_leaves_direct_file_pending(
    session: Session, tmp_path: Path, config: DocumentsConfig
) -> None:
    tender = add_tender(session, url="https://ente.example.invalid/Disciplinare.pdf")
    docs = process_tender_documents(
        session,
        tender,
        make_client(lambda r: httpx.Response(500)),
        config=config,
        documents_dir=tmp_path,
        download=False,
    )
    assert [d.status for d in docs] == [DocumentStatus.PENDING]
    assert not any(tmp_path.iterdir())


def test_download_on_request_digitalpa(
    session: Session, tmp_path: Path, config: DocumentsConfig, page_html: str
) -> None:
    tender = add_tender(session)
    result = download_tender_documents(
        session,
        tender,
        make_client(platform_handler(page_html, [])),
        config=config,
        documents_dir=tmp_path,
    )
    assert result.outcome is DownloadOutcome.DOWNLOADED
    assert result.downloaded_count == len(EXPECTED)
    assert result.message == f"Scaricati {len(EXPECTED)} allegati del bando di gara 849767-2026."
    for document in result.documents[1:]:
        assert document_file(document, tmp_path) is not None


def test_download_on_request_unsupported_platform_has_clear_message(
    session: Session, tmp_path: Path, config: DocumentsConfig
) -> None:
    url = "https://piattaformaacquisti.rai.it/PortaleAppalti/it/procedure/codice/G50457"
    tender = add_tender(session, url=url)
    result = download_tender_documents(
        session,
        tender,
        make_client(lambda r: httpx.Response(500)),
        config=config,
        documents_dir=tmp_path,
    )
    assert result.outcome is DownloadOutcome.NOT_AVAILABLE
    assert result.downloaded_count == 0
    assert result.message.startswith(
        "Il bando di gara selezionato (849767-2026) non consente il download automatico"
    )
    assert "piattaformaacquisti.rai.it" in result.message and url in result.message


def test_download_on_request_without_link(
    session: Session, tmp_path: Path, config: DocumentsConfig
) -> None:
    tender = add_tender(session, url="")
    result = download_tender_documents(
        session,
        tender,
        make_client(lambda r: httpx.Response(500)),
        config=config,
        documents_dir=tmp_path,
    )
    assert result.outcome is DownloadOutcome.NOT_AVAILABLE
    assert "non indica dove sono pubblicati" in result.message
    assert tender.ted_url in result.message


def test_download_on_request_site_down_is_retry_later(
    session: Session, tmp_path: Path, config: DocumentsConfig
) -> None:
    tender = add_tender(session)
    result = download_tender_documents(
        session,
        tender,
        make_client(lambda r: httpx.Response(503)),
        config=config,
        documents_dir=tmp_path,
    )
    assert result.outcome is DownloadOutcome.RETRY_LATER
    assert "riprova più tardi" in result.message


def test_download_on_request_partial(
    session: Session, tmp_path: Path, config: DocumentsConfig, page_html: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tender/183":
            return httpx.Response(200, text=page_html)
        if "Capitolato" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=PDF_BYTES)

    tender = add_tender(session)
    result = download_tender_documents(
        session, tender, make_client(handler), config=config, documents_dir=tmp_path
    )
    assert result.outcome is DownloadOutcome.PARTIAL
    assert result.downloaded_count == len(EXPECTED) - 1
    assert result.message.startswith(f"Scaricati {len(EXPECTED) - 1} allegati su {len(EXPECTED)}")


def test_download_on_request_not_relevant(session: Session, config: DocumentsConfig) -> None:
    tender, _ = upsert_tender(
        session,
        make_tender(publication_number="000009-2026", documents_url=PAGE_URL),
        TenderEvaluation(1, False),
    )
    result = download_tender_documents(session, tender, config=config)
    assert result.outcome is DownloadOutcome.NOT_RELEVANT
    assert result.documents == [] and "non è tra le gare pertinenti" in result.message


def test_document_file_refuses_paths_outside_documents_dir(
    session: Session, tmp_path: Path, config: DocumentsConfig
) -> None:
    outside = tmp_path / "fuori.pdf"
    outside.write_bytes(PDF_BYTES)
    tender = add_tender(session)
    document = process_tender_documents(session, tender, config=config, download=False)[0]
    document.status = DocumentStatus.DOWNLOADED
    document.local_path = str(outside)
    assert document_file(document, tmp_path / "documenti") is None
    assert document_file(document, tmp_path) == outside.resolve()
