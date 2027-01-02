# DeepEx PN API v1 + write candidate (non deployed)
Base: feature/pn-service-api-v1 @ 2545798. Existing GET routes unchanged.
New GET /api/v1/lookups: categories, types, supplier id/name only.
POST /api/v1/parts and POST /api/v1/parts/{pn}/revisions:
Authorization Bearer distinct DEEPEX_PN_WRITE_TOKEN; same or empty read/write token disables writes.
Idempotency-Key required, 8–128 chars; reuse same key for same request; changed payload returns 409. Every new record is BOZZA. No release/delete/BOM editing exposed. Revision copies existing metadata only as explicitly supplied, optional copy_bom false by default; new_val may change hardware suffix without changing family. Example (synthetic only):
POST /api/v1/parts
{"cat_abbr":"EL","tipo_abbr":"CBR","rev":"1","val":"a","descrizione":"Synthetic board","supplier_id":1,"supplier_pn":"SYN-001"}
POST /api/v1/parts/EL-CBR-0031-2-b/revisions
{"new_rev":"3","new_val":"c","metadata":{"descrizione":"Synthetic revision","supplier_id":1},"copy_bom":false}
Response {pn,stato,replayed}; duplicate exact case-insensitive description or same supplier+code within CAT/TIPO => 409 candidate list. Semantic duplicates still require search and human judgment.
Sequence max(existing progressivo, sequence)+1 under PostgreSQL transaction advisory lock; shared by UI create/revision and legacy import. Legacy import now requires authenticated UI session. Import still supports updating records per existing UI behavior; not exposed via MCP. Idempotency mapping table created additively by existing startup create_all. No secrets in repo.
## MCP
python -m pip install -r requirements-mcp.txt in a dedicated venv; configure Codex MCP server command absolute path to venv python, args absolute pn_mcp.py. Default tools lookup/search_parts/get_part. Set DEEPEX_PN_BASE_URL and DEEPEX_PN_API_TOKEN via environment (do not put literal tokens in tracked config). HTTPS recommended; local HTTP requires explicit DEEPEX_PN_ALLOW_INSECURE_HTTP=1 because bearer token is cleartext. Only if owner wants approved writes, set DEEPEX_PN_ENABLE_WRITES=1 and DEEPEX_PN_WRITE_TOKEN distinct from read. Write tools require confirm_write true; this is a caller check, not a platform approval mechanism. Owner must grant each new creation in Codex; never use tools to bypass approvals. Exact idempotency key reused for retries.
## Test and deployment gates
Local test: python -m pytest -q. Isolated PostgreSQL qualification (separate compose project/network, tmpfs DB, no published DB or production volumes): docker compose -p pn-api-write-qual -f compose.api-qualification.yml run --rm tests; docker compose -p pn-api-write-qual -f compose.api-qualification.yml down. These commands do not target the existing production compose stack. Verify also API response from deployed app in staging. Production deployment HOLD until PostgreSQL qualification, review, explicit owner approval, backup and rollback test. Never test write API on real PN merely to check availability.
1. Record currently running image/source and environment variable names (not values); obtain verified backup pg_dump from production via administrator, restore to separate staging instance and validate.
2. Review migration additive pn_write_requests table and DB privilege; do not remove/alter existing rows. Start isolated staging with restored snapshot; perform test mutations only there. Test existing browser login, search, revisions, import auth and previously qualified read operations.
3. With owner approval, maintenance window, preserve existing DB/volume and environment. Deploy pinned reviewed commit/image from branch. Ensure read/write tokens independent securely configured, begin with write token blank and check GET health, UI and read routes. Enable write token only after approved staging qualification. Minimise HTTP trusted LAN exposure, preferably TLS. Confirm exact version before first real user-authorized operation.
4. Rollback: disable write token first; revert app image/config only while retaining DB volume. New pn_write_requests table is additive; leave intact and preserve idempotency/audit. Do not restore an old DB snapshot over newer PN records without owner-approved reconciliation. If restore necessary rehearse and verify first.

## SSH stdio transport
Where HTTPS or SSH port forwarding is not available, `pn_mcp_ssh.py` can call the service over an existing authenticated SSH connection. Configure `DEEPEX_PN_SSH_HOST` (SSH alias or user@hostname), `DEEPEX_PN_SSH_KEYFILE` (absolute path to an existing authorized private key), `DEEPEX_PN_SSH_CONTAINER` (default deepex_pn_app), and `DEEPEX_PN_SSH_DOCKER` (default docker; absolute path on hosts requiring a vendor-specific Docker client). The SSH host key must already be verified. No bearer token is passed to the workstation. The adapter runs a fixed remote Docker exec command and sends request parameters as JSON via stdin. The remote code restricts accepted API routes and makes a loopback request within the selected service container. This transport assumes trusted administrative SSH access and is not a constrained server-side account. Do not share that key; prefer HTTPS with service-scoped bearer credentials where available. Default MCP mode remains read-only. Configure a separate scoped invocation with DEEPEX_PN_ENABLE_WRITES=1 only for explicitly approved writes. No change to SSH daemon configuration is required.

## Qualification evidence (2026-12-30)
- Workstation Python 3.13: 14 passed, 2 skipped (PostgreSQL-only concurrency); GET, validation, duplicate handling, fail-closed auth, protected imports, MCP handshake and loopback roundtrip with synthetic database.
- PostgreSQL 16 isolated ephemeral fixture: 14 passed (HTTP API suite), including concurrent create, allocation and replay. No production tests were executed in this fixture.
- Deployment previously authorized: production backup verified, restore into isolated staging, UI/read/write tests on staging, rollback with prior image on updated staging, app-only cutover, unchanged PN/history/user counts. No production test writes. Verified production health, login and authorized GET; staging discarded. Production-specific host, backup locations, credentials, configuration and image identifiers are deliberately kept only in the operator's private deployment record. This repository does not include them. Subsequent owner-approved document records were created via the API, not as qualification fixtures.
- This publication does not deploy or restart the service. SSH adapter configuration is generic here; the existing deployment-specific local adapter remains in use until a separate reviewed migration. No production credentials, database or logs belong in Git.

## Cost precision and currency upgrade
On first start the application widens `part_numbers.costo_standard` from NUMERIC(12,2) to NUMERIC(18,6), adds the physical property columns and creates `exchange_rates`. The change is idempotent and preserves every stored value. ALTER TYPE rewrites the table and takes a short exclusive lock.
1. Take and verify a pg_dump backup; rehearse on a staging instance restored from it, as in the deployment gates above.
2. Deploy, then open /admin/checks. Costs already rounded to 0.00 cannot be recovered from the database and must be re-entered from the original price.
3. Open /admin/rates and enter a rate for each currency listed as missing; until then BOM totals in that currency are shown as incomplete.
4. Rollback: restore the previous image only. Its code works with the wider column and ignores the new table and columns; it does not need the database restored. Avoid editing costs while rolled back: that version does not know the wider precision or the exchange rates.

The same start-up migration adds `abbreviations.is_document`. When the column is first created, TIPO `SCH` and `SPCB` are marked as documents and are excluded from cost and mass totals; later starts never override the owner's choice made in /admin/abbreviations. An earlier image ignores the column.

## Continuous integration
`.github/workflows/pn-api-qualification.yml` runs two independent jobs for pull requests and pushes to main. SQLite and MCP tests run on Python 3.13 with synthetic data (including loopback MCP and mocked SSH). PostgreSQL 16 tests use the separate `pn-api-write-qual` Compose fixture and enable the transactional concurrency/idempotency tests. The database is ephemeral, with no published database port or production credentials. Cleanup runs even when tests fail. To reproduce locally:

```sh
python -m pip install -r app/requirements.txt -r requirements-mcp.txt pytest httpx
python -m pytest -q
docker compose -p pn-api-write-qual -f compose.api-qualification.yml run --rm tests
docker compose -p pn-api-write-qual -f compose.api-qualification.yml down
```

The fixture's test-only authentication strings must never be used for a real deployment; the CI jobs do not contact production services. The PostgreSQL-specific tests are intentionally skipped by the SQLite job and exercised by the PostgreSQL job; the MCP SDK tests are exercised by the SQLite/MCP job.
