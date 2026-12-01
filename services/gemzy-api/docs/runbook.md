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
