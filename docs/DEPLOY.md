# Deploy & Portability

The whole engine lives in this one folder. Moving to another VM or PaaS
never requires rebuilding from scratch: copy the folder (or the tarball
produced by `scripts/package.sh`), set the environment variables, and run
Docker Compose or `python app.py`.

## Topology

- 6 engines × 5 workers per engine × **20 jobs per worker**
- = 100 jobs per engine, **600 concurrent jobs**, overflow queues FIFO
- Heavyweight processes are bounded separately
  (`LIBREOFFICE_CONCURRENCY=8`, `PANDOC_CONCURRENCY=16`) so a burst of
  office documents cannot exhaust RAM while light conversions still run
  at full concurrency.

## Option A — Docker (recommended, PaaS or any VM)

```bash
docker compose up --build -d
curl http://localhost:8080/health
```

The image contains Python, LibreOffice, Pandoc, poppler, librsvg, p7zip,
ghostscript, and fonts. Job files live in the `converter-data` volume
(mounted at `/app/data`); on a PaaS, attach persistent storage there.

## Option B — Plain Python

```bash
pip install -r requirements.txt
cp .env.example .env   # adjust values
python app.py
```

The core needs only the Python standard library; LibreOffice/Pandoc are
used automatically when installed.

## PaaS checklist (paas.sbmedia.my.id)

- Source: this folder / Dockerfile
- Port: `8080` (or set `PORT` to the platform-assigned port)
- Persistent storage: mount at `/app/data` (job inputs/outputs)
- Environment: see `.env.example` — at minimum `ENGINE_COUNT=6`,
  `WORKERS_PER_ENGINE=5`, `JOBS_PER_WORKER=20`, plus `API_KEY` and
  `CORS_ALLOW_ORIGIN` for the separate converter UI
- Healthcheck: `GET /health`
- Replicas: 1 large instance is preferred (the queue is in-process);
  scale vertically (CPU/RAM/storage) before adding replicas

## Moving to another VM

```bash
./scripts/package.sh            # creates ../universal-file-converter-engine.tar.gz
# copy the tarball to the new machine, then:
tar -xzf universal-file-converter-engine.tar.gz
cd universal-file-converter-engine
docker compose up --build -d
```

Nothing outside this folder is required: code, Dockerfile, compose file,
tests, docs, and configuration template are all inside. Runtime state is
only the `data/` directory (job files, auto-cleaned after `JOB_TTL_HOURS`).

## API contract for the separate converter UI

The UI web app is built separately (GitHub) and talks to this engine
only through the HTTP API:

| Endpoint | Purpose |
|---|---|
| `GET /health` | topology + live load summary |
| `GET /stats` | all 6 engines / 30 workers, active & queued jobs |
| `GET /formats` | known formats (not an allow-list; any pair works) |
| `POST /convert` | multipart `file` + `to`, returns converted file |
| `POST /jobs` | async submit, returns job id + queue position |
| `GET /jobs/{id}` | status, engine, worker, result/error |
| `GET /jobs/{id}/download` | converted file |

CORS is enabled (`CORS_ALLOW_ORIGIN`), and `API_KEY` (header
`X-API-Key`) protects submissions when set.
