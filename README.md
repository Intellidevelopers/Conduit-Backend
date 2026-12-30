# Conduit Backend

Django API and background worker for Conduit. Use the same database and environment for both processes. The Next.js server proxies /api to Django. Browser sessions, workspaces, invitations, files, runs, usage and contact submissions live in the database.

## Local Windows setup

The current checkout already has a virtual environment, private .env and migrated database. For a fresh checkout run these commands once from this directory.

```powershell
py -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
if (!(Test-Path .env)) {
    $secret = .venv/Scripts/python -c "import secrets;print(secrets.token_urlsafe(64))"
    (Get-Content .env.example).Replace('CONDUIT_SECRET=', "CONDUIT_SECRET=$secret") | Set-Content .env -Encoding ascii
}
.venv/Scripts/python install_runtime.py
.venv/Scripts/python manage.py migrate
```

Start the following in separate terminals. Keep the worker running for queued requests.

```powershell
.venv/Scripts/python manage.py runserver 127.0.0.1:8010
.venv/Scripts/python manage.py worker
```

Run `npm run dev -- --port 8443` in the frontend directory. Visit http://localhost:8443/signup and name the first project. Under Project files, save a JSON file. Open a task with Local tools, choose Format JSON and review the diff. Approve it to update the workspace copy. Check Python and JSON syntax only parses files. Use the + menu to open the Python terminal. It runs Python inside a WASI guest.

## Configuration and limits

- Use a private .env based on .env.example. Restart both processes after configuration or worker code changes. Keep secrets out of the frontend.
- Configure only the desired included models in the private server environment using [.env.example](.env.example). Restrict signup and set spending limits before enabling paid requests. A key, model ID and a positive daily limit enable a choice. The availability indicator reflects configuration. The first request checks credentials with the service.
- Instant uses [Cohere Chat v2](https://docs.cohere.com/v2/reference/chat) via `CONDUIT_COHERE_KEY`, `CONDUIT_COHERE_MODEL` and `CONDUIT_COHERE_DAILY_LIMIT` (30 by default). Choose a model supporting [document citations](https://docs.cohere.com/docs/rag-with-cohere) for research. Private Chat needs workspace membership and no project. Instant receives up to twelve recent exchanges from the same private chat, the current prompt, Chat writing preferences and attached text. It has no access to project files or execution tools.
- Explicit research uses [Brave Web Search](https://api-dashboard.search.brave.com/app/documentation/web-search/get-started) with `CONDUIT_BRAVE_KEY`. It sends up to 50 words or 400 characters of the current prompt to search. Cohere gets up to five result snippets. Only citations mapping back to retrieved results are linked. Missing search configuration, failed retrieval or an answer without valid citations reports a failure.
- Gemini uses [Google generateContent](https://ai.google.dev/api/generate-content) via `CONDUIT_GEMINI_KEY`, `CONDUIT_GEMINI_MODEL` and `CONDUIT_GEMINI_DAILY_LIMIT` (20). OpenAI uses [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) via `CONDUIT_OPENAI_KEY`, `CONDUIT_OPENAI_MODEL` and `CONDUIT_OPENAI_DAILY_LIMIT` (20). Choose exact model IDs supporting JSON output and image input. Older configurations fall back to the first ID in CONDUIT_OPENAI_MODELS if the singular variable is absent.
- Each accepted submission reserves one request per user and choice across all workspaces at enqueue time. Daily counters start fresh at 00:00 UTC. Invalid, unconfigured and rejected requests consume nothing. Failed requests, cancellations and deleted tasks keep their reservations. One automatic repair is covered. Network retries must reuse the UUID and payload. A deliberate new request uses a fresh UUID. HTTP 429 includes `resetAt`, `remaining` and any available same-mode alternatives on model exhaustion. Local utilities and terminal commands consume no model allowance.
- Coding models receive up to four prior exchanges, the requested task, coding preferences, attachments and project context. Keep secrets out of files and prompts. The context permits up to 50 text files of 60,000 characters each and 140,000 serialized text characters in total, with at most eight changed files. Attach up to eight files, 60,000 text characters or 1,500,000 encoded characters total. PNG, JPEG and WebP are supported by the two included coding choices. The single-file GitHub importer accepts files up to 60 KB.
- Plan mode discards file edits. Review mode requires an explicit decision. Auto-apply writes to the stored copy. Version conflicts reject the entire batch. Cancellation prevents saving results but may not interrupt an already dispatched external request or its costs.
- SQLite is local development storage. Mail is written into the private mail directory by default. Invitation and recovery links are sensitive. For SMTP set CONDUIT_SMTP_HOST, PORT, USER and PASSWORD with the same prefix, and CONDUIT_FROM. The server uses STARTTLS. Contact submissions appear in Django admin. Create an operator with ` .venv/Scripts/python manage.py createsuperuser` and open http://127.0.0.1:8010/admin/ locally.

## Model and repository setup

Included choices require no user-supplied keys. Existing personal connections remain separate. Saved connection secrets are encrypted in the database with an account-specific key derived from CONDUIT_SECRET. Preserve that secret during deployment. Rotating it requires reconnecting accounts. Use a trusted server, HTTPS and private backups. Disconnecting deletes the saved secret. Revoke the token with the provider if needed.

For GitHub, create a fine-grained personal access token restricted to the repositories you choose. Allow Contents read for import. For draft pull requests grant Contents and Pull requests read and write. Connect it under More → Integrations. A workspace manager can link an existing project from Project files. You can also enter owner/repository when creating a project. Browse the repository, select a file and click Import from GitHub. Imported content is shared with workspace members. The first authorized import or repository link pins the default branch revision. Use a fresh project after upstream changes.

Choose + → Open draft PR after apply for a single task. The worker creates a separate branch and draft PR for the changes from that run only. In review mode the author must approve the changes first. In automatic mode the job proceeds after applicable checks pass. The task title becomes the commit message and PR title. Review the request for sensitive details before submitting. GitHub Actions may run on new branches. No merges or default branch pushes occur. Delivery failures appear in the thread. Retry checks for an existing PR before creating one.

## Execution and verification

The installer downloads a pinned CPython WASI archive and checks its SHA-256 digest. Keep the runtime directory private and read-only to the service in production. Each command gets a fresh Wasmtime instance with read-only access to the project snapshot and Python standard library. No host shell, network, package installation or persistent terminal session. Commands include ls, cat path, python main.py, python -c "print(42)" and python -m unittest discover. Output is capped at 16 KB, guest memory at 128 MiB and execution at five billion fuel units. Run the worker under a dedicated low-privilege account and apply resource limits.

Generated Python and JSON files receive syntax checks. Python changes trigger unittest discovery when matching test files exist. A failed check can send diagnostics and the first proposal to the selected model for one repair attempt. A second failure blocks application. Projects without compatible checks still need human review. No CI results are implied.

## Operations

Run `.venv/Scripts/python manage.py test` against an isolated test database. Run `.venv/Scripts/python manage.py makemigrations --check --dry-run` to check for missing migrations. The public GET /api/health checks SQL connectivity and reports worker availability separately. Monitor both fields. A 15-second heartbeat is considered stale after three minutes. Queued jobs survive restarts. A running job left behind for five minutes is marked failed on the next worker pass. Inspect before resubmitting to avoid duplicate charges.

For production set CONDUIT_DEBUG=0, a new random secret, HTTPS CONDUIT_ORIGIN, CONDUIT_HOSTS including the internal proxy host, SMTP and all PostgreSQL variables. Configure PostgreSQL TLS and backups. Run migrations, collectstatic and `manage.py check --deploy`. Supervise `.venv/Scripts/waitress-serve --listen=127.0.0.1:8010 config.wsgi:application` and one or more worker processes. Terminate HTTPS at a trusted proxy, enforce HTTPS redirects and HSTS there, restrict admin access, serve collected static assets, rate limit signup and authentication by client address, and keep the backend port private. Schedule clearsessions and review data retention. Test restore, SMTP and provider connectivity before deploying.

