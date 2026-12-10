# Changelog

All notable changes to SmartDataTest are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) ·
Versions: [Semantic Versioning](https://semver.org/), marked by git tags.

Each version is a tag and a page under
[Releases](https://github.com/Icar0S/SmartDataTest/releases). Both are created
by the CD pipeline when a pull request reaches `main`; a section written here
beforehand becomes the notes of that release. See
[docs/VERSIONAMENTO.md](docs/VERSIONAMENTO.md).

## [2.1.1]

Fixes from a security audit of the platform (14 common flaws, plus the server).
Nothing changes for someone using the interface as intended.

### Security
- Uploads, results and generated datasets belong to the account that created
  them. Accuracy, gold, metrics, synthetic data and checklist runs check the
  owner on every read, change and download; another account gets 404
- A `sessionId` is only accepted in the form the server issues (uuid4) and can
  no longer point outside the feature's directory (path traversal in accuracy,
  gold and metrics)
- Adding documents to the shared RAG knowledge base (`POST /api/rag/upload`)
  requires an operator. Any approved account could add text that was quoted to,
  and put in the prompt of, every other user
- Retrieved documents and the question are delimited in the LLM prompt and
  marked as data, not instructions
- Generated PySpark refuses column names and values that would break out of
  their string literals and run code in the user's notebook
- Exported CSV and XLSX files neutralize cells that would run as spreadsheet
  formulas (function calls and DDE links); ordinary values are kept as they are
- Errors return a generic message and a reference instead of exception text or a
  traceback; `/api/synth/health` no longer reveals provider, model or limits
- Chat answers open links in a new tab without referrer and never load images
- Ceilings on what one request may cost: synthetic rows x columns and a time
  budget for LLM calls, accuracy tolerance and column lists, gold chunk size,
  chat message length, checklist marks and report contents, and the
  uncompressed size of Parquet and XLSX files before pandas loads them
- Session directories untouched for 24 hours are removed
  (`STORAGE_RETENTION_HOURS`)
- Backups are created readable by their owner only; the development compose file
  publishes ports on 127.0.0.1; `pip` no longer skips TLS verification for PyPI;
  `.env.*` files are ignored by Git

### Removed
- `GET /api/rag/chat`, which carried the question in the URL and therefore into
  access logs. Nothing used it: the frontend sends `POST /api/rag/chat-stream`

### Changed
- Sessions and checklist runs created before this version have no recorded owner
  and can no longer be opened

## [2.0.0]

Sign-in with Google. The old login was a list of users and passwords compared in
the browser, in a bundle anyone could read: it decided what the interface
showed, and protected nothing.

### Added
- Google sign-in (OpenID Connect, Authorization Code with PKCE), with sessions
  kept and revocable on the server
- Access granted by the operator: accounts start pending, unless their e-mail
  was invited. Operator panel at `/admin`, and `python -m auth.cli` on the server
- `GET /api/version`, and the running version in the interface
- Tags and GitHub Releases created automatically for every change to `main`
- Content-Security-Policy and related headers on the frontend

### Changed
- **Breaking:** every business route requires an approved person's session. The
  API token is now for scripts only and is no longer part of the frontend build
- Checklist runs belong to whoever is logged in, not to a name sent by the client
- The frontend is published by the CD pipeline only, after the CI passes and when
  the production backend can log people in. Vercel's Git integration used to
  publish `main` about a minute after each merge, whatever the CI said

### Removed
- **Breaking:** `POST /api/auth/validate`, `AUTH_USERS` and `AUTH_USERS_FILE`
- **Breaking:** the demo accounts, and `REACT_APP_API_TOKEN`

## [1.5.0] - 2026-11-23

### Added
- Checklist question for columns calculated from other columns, such as
  `Total_Spent = Price per Item * Quantity`
- Type checks, date detection and detection of numeric columns with stray text

### Fixed
- Half of the checklist answers were silently discarded, because questions were
  matched by their exact wording
- Generated PySpark that crashed (`|` without parentheses) and checks that could
  never fail (unanchored regular expressions, ranges taken from the file itself,
  text in numeric columns vanishing as NULL)

## [1.4.1] - 2026-11-19

### Fixed
- Chat answers that took longer than the tunnel's limit failed with error 524
- Chat errors now say what happened, in the user's language

## [1.4.0] - 2026-10-23

### Added
- The SmartDataTest LLM API as an LLM provider
- Recorded end-to-end tour of the platform (Playwright)

### Changed
- The deploy pipeline publishes the frontend only; the backend is self-hosted

### Fixed
- Synthetic generation returning the CSV header as a row, or falling back to
  mock rows without saying so
- Encoding of Latin-1 files in the metrics and accuracy modules

## [1.3.0] - 2026-07-27

### Added
- Self-hosting behind a Cloudflare Tunnel (`compose.prod.yaml`), with a local LLM
- Bearer token on every business route, and a separate one for destructive operations
- Backup routine for stored data

### Fixed
- Global rate limit that was configured under a key nobody reads
- Encoding detection corrupting Portuguese text

## [1.2.0] - 2026-04-21

### Added
- Login page, profiles, and Portuguese/English interface
- Platform statistics on the login page

### Changed
- The project was renamed from DataForgeTest to SmartDataTest

## [1.1.1] - 2026-03-12

### Fixed
- 502 errors and out-of-memory kills when uploading to the metrics module
- CORS for the Vercel frontend and for checklist updates
- Session loss between workers, and synthetic batches of 200 rows or more
- Encoding detection for ISO-8859 variants

## [1.1.0] - 2026-03-04

### Fixed
- **Accuracy comparison**: key column values now preserved in original case (not normalized to lowercase)
  - Integer key columns (e.g. `ano`, `mes`) remain as integers instead of being cast to strings
  - String key columns (e.g. `uf = "RJ"`) retain original casing instead of being lowercased
- **CSV download button**: fixed using Blob API with explicit MIME types for cross-browser compatibility
- **Anthropic lazy import**: fixed Windows `OSError: [Errno 22]` on `entry_points.txt` by moving import to point-of-use with error handling
- **Startup scripts**: replaced fixed `timeout` delays with health-check polling (backend readiness verified via HTTP before starting frontend)

### Added
- Security test suite with OWASP A01–A07 coverage
- Performance benchmarks with SLA gates
- Load tests with Locust
- Frontend coverage reporting (Istanbul/Jest)
- CI/CD pipeline with GitHub Actions
- Non-root Docker user for security hardening
- HTTP security headers (CSP, HSTS, X-Frame-Options, etc.)
- Flask-Limiter rate limiting
- Docker multi-stage build optimization

## [1.0.0] - 2025-12-23

### Added
- Initial release of DataForgeTest
- AI-Powered Synthetic Data Generation using LLMs
- Data Accuracy Validation with GOLD reference standards
- Intelligent RAG Support System
- PySpark Code Generation
- React frontend with dark theme
- Flask backend with RESTful API
- Docker support
