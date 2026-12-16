"""Test di `POST /tenders/{id}/documents/download`, del file di un allegato e degli equivalenti
`/api` per il frontend (T7.2). SQLite in memoria e seed; nessuna rete (httpx.MockTransport)."""

import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from openapi_schema_validator import OAS31Validator, oas31_format_checker
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from backend.api.tenders import get_documents_downloader
from backend.domain import documents as documents_module
from backend.domain.database import create_session_factory
from backend.domain.documents import DocumentsDownloadResult, download_tender_documents
from backend.domain.models import Tender
from backend.tests.api_db import make_app, make_seeded_engine
from backend.tests.contract_utils import resolve

FIXTURE = Path(__file__).parent / "fixtures" / "digitalpa_tender_183.html"
PAGE_URL = "https://crui.acquistitelematici.it/tender/183"
RAI_URL = "https://piattaformaacquisti.rai.it/PortaleAppalti/it/procedure/codice/G50457"
PDF_BYTES = b"%PDF-1.7 contenuto di prova"


def fake_getaddrinfo(host: str, port: int, *args: object, **kwargs: object) -> list[tuple]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/tender/183":
        return httpx.Response(200, text=FIXTURE.read_text(encoding="utf-8"))
    if request.url.host == "crui.acquistitelematici.it":
        return httpx.Response(200, content=PDF_BYTES)
    raise AssertionError(f"richiesta inattesa: {request.url}")


@pytest.fixture
def engine() -> Engine:
    return make_seeded_engine()


@pytest.fixture
def tender_id(engine: Engine) -> int:
    with create_session_factory(engine)() as session:
        tender = session.scalars(
            select(Tender).where(Tender.is_relevant.is_(True)).order_by(Tender.id)
        ).first()
        assert tender is not None
        for document in list(tender.documents):
            session.delete(document)
        tender.documents_url = PAGE_URL
        session.commit()
        return tender.id


@pytest.fixture
def client(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(documents_module.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setenv("DOCUMENTS_DIR", str(tmp_path))
    app = make_app(engine)

    def downloader(session: Session, tender: Tender) -> DocumentsDownloadResult:
        http = httpx.Client(transport=httpx.MockTransport(handler))
        return download_tender_documents(session, tender, http, documents_dir=tmp_path)

    app.dependency_overrides[get_documents_downloader] = lambda: downloader
    yield TestClient(app)


def _validate(spec: dict, path: str, method: str, code: str, body: Any) -> list[str]:
    media = spec["paths"][path][method]["responses"][code]
    schema = resolve(spec, media)["content"]["application/json"]["schema"]
    validator = OAS31Validator(schema, format_checker=oas31_format_checker)
    return [e.message for e in validator.iter_errors(body)]


@pytest.mark.contract
def test_download_then_read_file(client: TestClient, tender_id: int, spec: dict) -> None:
    response = client.post(f"/tenders/{tender_id}/documents/download")
    assert response.status_code == 200
    body = response.json()
    assert _validate(spec, "/tenders/{id}/documents/download", "post", "200", body) == []
    assert body["outcome"] == "downloaded" and body["downloaded_count"] == 5
    assert body["message"].startswith("Scaricati 5 allegati del bando di gara")
    downloaded = [d for d in body["items"] if d["status"] == "downloaded"]
    assert len(downloaded) == 5

    first = downloaded[0]
    file = client.get(f"/tenders/{tender_id}/documents/{first['id']}/file")
    assert file.status_code == 200
    assert file.content == PDF_BYTES
    assert "Disciplinare" in file.headers["content-disposition"]

    # la lista dei documenti mostra lo stato aggiornato
    listed = client.get(f"/tenders/{tender_id}/documents").json()["items"]
    assert [d["status"] for d in listed].count("downloaded") == 5


def test_unsupported_platform_gives_clear_message(
    client: TestClient, engine: Engine, tender_id: int
) -> None:
    with create_session_factory(engine)() as session:
        session.get(Tender, tender_id).documents_url = RAI_URL  # type: ignore[union-attr]
        session.commit()
    body = client.post(f"/tenders/{tender_id}/documents/download").json()
    assert body["outcome"] == "not_available" and body["downloaded_count"] == 0
    assert "non consente il download automatico degli allegati" in body["message"]
    assert RAI_URL in body["message"]


def test_file_not_yet_downloaded_is_409(client: TestClient, engine: Engine, tender_id: int) -> None:
    with create_session_factory(engine)() as session:
        session.get(Tender, tender_id).documents_url = RAI_URL  # type: ignore[union-attr]
        session.commit()
    items = client.post(f"/tenders/{tender_id}/documents/download").json()["items"]
    response = client.get(f"/tenders/{tender_id}/documents/{items[0]['id']}/file")
    assert response.status_code == 409
    assert response.json()["error"] == "document_not_downloaded"
    assert "POST /tenders/" in response.json()["message"]


def test_unknown_tender_and_document(client: TestClient, tender_id: int) -> None:
    assert client.post("/tenders/99999/documents/download").status_code == 404
    response = client.get(f"/tenders/{tender_id}/documents/99999/file")
    assert response.status_code == 404
    assert response.json()["error"] == "document_not_found"
    assert client.get("/tenders/0/documents/1/file").status_code == 422


def test_frontend_button_downloads_and_links_files(client: TestClient, tender_id: int) -> None:
    response = client.post(f"/api/tenders/{tender_id}/documents/download")
    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "downloaded" and body["downloaded_count"] == 5
    files = [d for d in body["tender"]["documents"] if d["status"] == "downloaded"]
    assert len(files) == 5 and all(d["file_url"] for d in files)
    file = client.get(files[0]["file_url"])
    assert file.status_code == 200 and file.content == PDF_BYTES
    assert client.get(f"/api/tenders/{tender_id}/documents/abc/file").status_code == 404
