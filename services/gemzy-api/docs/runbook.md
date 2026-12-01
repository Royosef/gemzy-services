# Gemzy Operations Runbook 📚

## Deployment

1. **Build & Push**: Run the deployment script to build the Docker image and push it to the registry.
   ```bash
   ./scripts/deploy.sh
   ```
2. **Rollout**: The script handles image tagging. Ensure your orchestration service (e.g., DigitalOcean App Platform, Kubernetes, or Portainer) is configured to pull the `latest` tag or listen for webhooks.

## Rollback

If a deployment fails, revert to the previous stable version:

1. **Execute Rollback**:
   ```bash
   ./scripts/rollback.sh
   ```
   *Note: This script requires specific configuration based on your hosting provider.*

## Durable generation jobs

Generation and image-edit job state is written to `public.generation_jobs` when
`GENERATION_JOB_PERSISTENCE=true`, so an API restart or deploy no longer loses
running jobs. Motion jobs are persisted too, but they run inside the API process,
so they are failed and refunded on staleness instead of re-sent.

**Enable (per environment):**
1. Apply `sql/057_create_generation_jobs.sql`.
2. Make sure `GCS_COLLECTIONS_APP_BUCKET` (or `GCS_GENERATION_REQUESTS_BUCKET`)
   is a **private** bucket, and add a lifecycle rule deleting
   `generation-requests/` objects after 3 days. They hold copies of user uploads.
3. Set `GENERATION_JOB_PERSISTENCE=true` and redeploy.

**Recovery behaviour:**
- A job with no worker event for `GENERATION_STALE_TIMEOUT_SECONDS` (default
  600) that has delivered nothing yet is re-sent once
  (`GENERATION_MAX_DISPATCH_ATTEMPTS=2`). The callback URL then carries
  `?attempt=2`, and events from the superseded attempt are ignored.
- A job with partial results, or with no attempts left, is failed, and its
  unfinished looks are refunded through the idempotent
  `refund_generation_credits`.
- A background sweeper runs every `GENERATION_SWEEP_INTERVAL_SECONDS`, and
  polling `GET /generations/{id}` triggers the same check.
- Logs to watch: `Re-dispatched silent generation job`, `Failed to persist
  generation job`.

**Disable / rollback:** set `GENERATION_JOB_PERSISTENCE=false`. Behaviour returns
to memory-only, and the table can stay in place.

## Gemzy Business

Web-only B2B features (organizations, catalog import, batch runs, review, brand
presets) live under `/business/v1` and are **off** unless
`BUSINESS_API_ENABLED=true`. Consumer endpoints and profile credits are
unaffected either way.

**Enable (per environment):**
1. Turn on durable jobs first (see above). Batch attempts are generation jobs.
2. Apply `sql/058`–`061` in order. 058 backfills a personal organization for
   every existing user, and a trigger creates one for each new profile.
3. Make sure the business bucket (`GCS_BUSINESS_BUCKET`, falling back to
   `GCS_COLLECTIONS_APP_BUCKET`) is **private**. Keys are `orgs/{org_id}/...`.
   Add a lifecycle rule deleting `orgs/*/uploads/` after 2 days (raw import
   uploads are deleted after processing; this catches abandoned ones).
4. Set `BUSINESS_API_ENABLED=true` and redeploy gemzy-api. Deploy
   generation-server too: it adds `/qc/evaluate` and serves interactive jobs
   ahead of `priority: "batch"` jobs (older payloads are treated as interactive).

**Onboarding a pilot brand (staff with `profiles.is_admin`):**
- `POST /business/v1/admin/orgs {name, ownerUserId}` creates the business org
  with the owner and a default brand.
- `POST /business/v1/admin/orgs/{id}/credits {amount, note, idempotencyKey}`
  grants pilot credits (a negative amount adjusts down and never goes below 0).
- `PATCH /business/v1/admin/orgs/{id}` changes the limits (`maxSlotsPerRun`,
  default 1,000; `maxConcurrentJobs`, default 4), or suspends the org.

**Engine:** every `BUSINESS_ENGINE_INTERVAL_SECONDS` it recovers stuck slots,
dispatches pending slots (per-org cap, global cap `BUSINESS_GLOBAL_MAX_INFLIGHT`,
round-robin across orgs) and runs quality checks. A technical failure is retried
up to `BUSINESS_SLOT_MAX_ATTEMPTS` at no charge. A run reserves its full quote up
front, settles per delivered image (and per completed check), and returns the
rest when it finishes or is cancelled. The ledger is `org_credit_ledger`, which
is append-only and idempotent by `op_key`.

**Logs to watch:** `Business engine tick failed`, `Dispatch failed for slot`,
`QC evaluator returned`, `Failed to record audit event`.

## Monitoring & Observability

- **Health Check**:
  - Endpoint: `GET /`
  - Response: `{"status": "ok", "database": "ok"}`
  - Use this for load balancer health probes.

- **Logs**:
  - Logs are output to `stdout`.
  - Set `LOG_FORMAT=json` environment variable for structured JSON logs (recommended for production).

- **Error Tracking**:
  - Errors are reported to **Sentry**. Ensure `SENTRY_DSN` is set.

## load Testing

To test system performance under load:

1. **Install k6**: [Installation Guide](https://k6.io/docs/get-started/installation/)
2. **Run Test**:
   ```bash
   k6 run scripts/load-test.js
   ```
   *Default target: 20 VUs for 1 minute.*
