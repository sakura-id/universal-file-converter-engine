# ForgeBase Integration

ForgeBase is the companion data layer for the converter. The engine
(job queue + workers) runs on the PaaS; ForgeBase stores job metadata,
result files, auth, and realtime status for the separate converter UI.

## Project

- Organization: **SB Media** (`sb-media`, Free)
- Project: **universal-file-converter** (Free)
- Dashboard: https://forge.sbmedia.my.id/project/universal-file-converter/overview
- Project URL: https://forgebase.sbmedia.my.id
- REST: https://forgebase.sbmedia.my.id/rest/v1
- Auth: https://forgebase.sbmedia.my.id/auth/v1
- Storage: https://forgebase.sbmedia.my.id/storage/v1
- Realtime: wss://forgebase.sbmedia.my.id/realtime/v1
- Functions: https://forgebase.sbmedia.my.id/functions/v1
- API keys: Project Settings > API Keys
  (https://forge.sbmedia.my.id/project/universal-file-converter/settings/api)
  - `anon public` — browser/UI client, protected by RLS
  - `service_role` — server only (engine on PaaS), bypasses RLS,
    never ship it in the UI

## Foundation already created

- Table `conversion_jobs` (project schema `p_universal-file-converter`):
  `id uuid PK`, `status`, `source_name`, `source_ext`, `target_ext`,
  `engine`, `worker`, `queue_position int`, `error`, `result jsonb`,
  `created_at`, `started_at`, `finished_at`.
  Known quirk: the table was created via SQL Editor and exists in
  Postgres (verified via information_schema), but Table Editor /
  Realtime Inspector still show "No tables yet" — SQL-created tables
  may not be registered in dashboard/Data API metadata. If REST/Realtime
  access to the table is needed, recreate it through the Table Editor
  UI, or have the engine write via the direct Postgres connection
  (Project Settings > Database) using the project schema.
- Private storage bucket `conversion_files` (underscores only in bucket
  names), 50 MiB per-file limit (form default — raise it if conversions
  can exceed that), no MIME restriction, no policies yet
  (service_role / signed URL access only). Supports S3-compatible
  access, signed URLs, and resumable uploads above 1 MiB.

## Intended flow

1. UI (separate web app) submits a conversion to the engine API on the
   PaaS, or inserts a `conversion_jobs` row and uploads the source file
   to `conversion_files`.
2. Engine workers process the job (6 engines x 5 workers x 20 jobs),
   update `conversion_jobs` status/engine/worker/result with the
   `service_role` key, and upload the result to `conversion_files`.
3. UI reads status via REST/Realtime with the `anon` key and downloads
   the result through a signed URL.
4. Enable RLS policies before go-live; consider Database Webhooks /
   Edge Functions to trigger workers on new job rows.

## Cautions

- ForgeBase is version 0.1.0; OAuth login failed with "Failed to fetch"
  before the 2026-12-12 fix. Keep the engine able to run standalone
  (local job storage on the PaaS) so ForgeBase is an enhancement,
  not a single point of failure.
- Free plan projects may pause after inactivity.
