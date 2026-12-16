# Modulo api – note di dettaglio

Dettagli che non entrano nel limite di 30 righe di [CLAUDE.md](CLAUDE.md). Contratto: [../../docs/API_CONTRACT.yaml](../../docs/API_CONTRACT.yaml).

## Struttura e convenzioni
- `main.py` (app, middleware, ciclo di vita), `deps.py` (sessione, orologio, dipendenze del job), `errors.py` (handler), `schemas.py` (risposte e controlli), `convert.py`, un router per gruppo: `tenders.py`, `reports.py`, `stats.py` (`/deadlines`, `/stats`), `runs.py`.
- Gli schemi di risposta seguono esattamente il contratto. `tests/test_api_skeleton.py` confronta `/openapi.json` con il contratto (percorsi, parametri, corpi, risposte 2xx); l'unica differenza nota è l'`if/then` di `FieldReview` (imposto dal modello del dominio). Le risposte sono validate contro gli schemi del contratto (marker `contract`).
- I corpi di `POST` report e `PATCH` campo sono i modelli stretti di `backend/domain/reports.py`, senza conversioni; validazione e regole di business restano al dominio, l'API fa solo il commit.
- Il parametro `from` di `/deadlines` è `from_` in Python con `alias="from"`.

## Errori
- Formato unico `{ "error": "codice", "message": "descrizione" }`. Per un errore applicativo solleva `ApiError(status, codice, messaggio)`, mai `HTTPException`.
- `errors.py` gestisce `ApiError`, `RequestValidationError` (422 `validation_error`), gli errori di `backend/domain/reports.py` (404/409/422), gli errori HTTP di Starlette (404, 405) e ogni altra eccezione (500 `internal_error`, senza dettagli). Il repository solleva `InvalidQueryError` (422); un altro `ValueError` è un bug (500).
- Messaggi di validazione, 404 e 405 in italiano, con il prefisso del parametro (`page_size: ...`).

## Variabili d'ambiente
`DATABASE_URL`, `CORS_ORIGINS` (predefinite `http://localhost:3000,http://localhost:5173`; l'indirizzo reale del frontend è DA VERIFICARE; `*` vietato), `ALLOWED_HOSTS` (predefiniti `localhost,127.0.0.1,testserver`), `DOCS_ENABLED` (`false` spegne `/docs`, `/redoc`, `/openapi.json`), `ENABLE_SCHEDULER`, `INGESTION_SCHEDULE`. Elenco commentato in `.env.example`.

## POST /runs (`runs.py`)
- Avvia in un thread il recupero dei giorni mancanti (`pipeline.run_pending_days`); senza giorni da recuperare rielabora ieri (idempotente, così risponde sempre con l'id di una nuova esecuzione).
- `202` con l'id della prima nuova esecuzione; `409 run_in_progress` se c'è una riga `running` recente, un thread già attivo, il lock del job o un'altra richiesta che sta avviando (nessuna attesa); `500 internal_error` se il job non crea la riga entro 15 s o fallisce prima di crearla.
- Limite: l'id è dedotto dal database (prima riga con id maggiore di quelli presenti all'avvio), quindi vale con un solo worker e senza altre esecuzioni (es. lo scheduler) che partano nello stesso istante. Una callback `on_run_started` nel job lo renderebbe esatto: da chiedere a DEV-1 se serve.
- La sessione del job viene dalla factory in cache di `deps.session_factory()`.

## Ciclo di vita (`main.make_lifespan`)
Configura il log JSON; all'avvio chiude `failed` le esecuzioni rimaste `running` ("Esecuzione interrotta da un riavvio"); avvia lo scheduler solo con `ENABLE_SCHEDULER=true` e lo ferma con `shutdown(wait=False)`; alla chiusura attende il job manuale al massimo `SHUTDOWN_WAIT_SECONDS`. Un solo worker (`--workers 1` nel compose): i lock valgono solo nel processo.

## Sicurezza e limiti noti
- **Nessuna autenticazione** (decisione dell'utente, da pianificare prima del rilascio al management): esporre solo su `127.0.0.1` o su una rete fidata; il compose pubblica le porte solo su `127.0.0.1`.
- `reviewer` è un testo libero scritto dal client, **non un'identità verificata**.
- Difese: host ammessi (400 `invalid_host`), CORS con origini e intestazioni espliciti, documentazione disattivabile.
- Valori estremi danno `422`, mai 500: id oltre 2147483647, `page` oltre 1.000.000, anni fuori da 1900-2999, importi oltre 10^16, NUL nei testi e nei corpi, intervallo di `/deadlines` oltre 366 giorni. Sono controlli nel codice (`schemas.py`: `at_most`, `YEAR_RANGE`, `NO_NUL`), non nel contratto, per non rompere la parità `/docs`-contratto.
- Le risposte 500 e i rifiuti per host non passano dal CORS: un browser le vede come errore di rete.
- `/deadlines` ragiona per giorno di calendario (Europe/Rome): le scadenze di oggi già passate nell'orario restano incluse, con `days_left` 0.

## Test
- `backend/tests/api_db.py`: `make_seeded_engine` (SQLite con `seed.py`; `file_backed=True` per i test con thread) e `make_app` (sostituisce `get_session`, `get_now`, `get_pipeline_deps`: TED finto, mai la rete).
- Marker `contract` (conformità al contratto) ed `e2e` (4 scenari TED finto → job → database → API), registrati in `backend/tests/conftest.py`; la CI li esegue esplicitamente.
- Con `with TestClient(app)` si prova il ciclo di vita; i test normali non lo avviano.

## API per il frontend (`/api`, ADR-016)
- `backend/api/frontend.py` implementa il §6 di `Monitoraggio_Gare_FE/HANDOFF.md`: `GET /api/monitoring/status`, `GET /api/tenders?published=today|watch=active|decided=true|open=true`, `GET /api/tenders/{id}`, `GET /api/search?q=`, `PUT /api/tenders/{id}/watch`, `POST /api/tenders/{id}/decision`, `PATCH /api/tenders/{id}/report/fields/{fieldId}`. `open=true` (T8.1) restituisce tutte le gare non scartate con scadenza non passata, per il tab "Tutte".
- Fuori da `/docs` e da `docs/API_CONTRACT.yaml` (il test di parità resta valido). Logica nel dominio (`workflow.py`, `reports.review_field`).
- Utente: intestazione `X-User-Name` (il frontend la invia), altrimenti `FRONTEND_DEFAULT_USER`. Test in `backend/tests/test_api_frontend.py`.

## Ricerca per significato (ADR-017, T6.3)
- `GET /tenders`: `mode=text` (predefinito, come prima), `semantic`, `hybrid`; `min_similarity` e `sort=similarity` solo con `semantic`/`hybrid` (altrimenti `422`); `q` obbligatorio con `semantic`/`hybrid`. Logica nel dominio (`repository.search_tenders`).
- `similarity` e `match` sugli item e `not_embedded` sulla lista compaiono solo con `semantic`/`hybrid` (`response_model_exclude_unset`); `GET /tenders/{id}` non li ha.
- `deps.get_query_embedder`: client da `EMBEDDING_*`, con cache LRU (256 frasi) dei vettori delle query. Non configurato o servizio giù: `503` `semantic_search_unavailable`; nei log solo il tipo di errore, mai la query.
- Test: `backend/tests/test_api_semantic.py` (embedding finto `backend/tests/embedding_helpers.py`, override di `get_query_embedder`).

## Allegati su richiesta (T7.2)
- `POST /tenders/{id}/documents/download` (agente e altri client): scarica ora gli allegati con `documents.download_tender_documents` e risponde sempre `200` con `outcome`, `message` (italiano, da restituire così com'è all'agente), `downloaded_count` e `items`. `404` solo se la gara non esiste. La richiesta è sincrona: può durare decine di secondi su gare con molti file.
- `GET /tenders/{id}/documents/{document_id}/file`: il file con il nome originale; `404 document_not_found`, `409 document_not_downloaded` (messaggio che indica di chiamare prima il download).
- Frontend: `POST /api/tenders/{id}/documents/download` (tasto "Scarica allegati") restituisce esito, messaggio e la gara aggiornata; nei documenti `downloaded` c'è `file_url` (`/api/tenders/{id}/documents/{document_id}/file`).
- Il downloader è la dipendenza `tenders.get_documents_downloader`, sostituita nei test (nessuna rete).
