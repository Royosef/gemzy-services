-- Durable generation job state.
--
-- Until now job state lived only in the API process (generation_state._JOBS), so
-- a restart or deploy lost every running job. The API now writes each job's
-- state here (write-through) and reloads it on demand, and a sweeper re-dispatches
-- jobs whose worker went silent. Additive only: nothing existing changes.

CREATE TABLE IF NOT EXISTS public.generation_jobs (
  id TEXT PRIMARY KEY,
  -- TEXT, not a profiles FK: guest jobs use "guest:<job id>" user ids.
  user_id TEXT NOT NULL,
  job_type TEXT NOT NULL DEFAULT 'generation',
  status TEXT NOT NULL,
  -- Compare-and-swap key for re-dispatch, and the attempt number embedded in
  -- the worker callback URL so events from a superseded attempt are ignored.
  dispatch_attempt INTEGER NOT NULL DEFAULT 1 CHECK (dispatch_attempt >= 1),
  -- Full serialized GenerationJob (minus large inline images).
  snapshot JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS generation_jobs_user_created_idx
  ON public.generation_jobs (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS generation_jobs_active_updated_idx
  ON public.generation_jobs (updated_at)
  WHERE status IN ('queued', 'in_progress');

-- Backend-only table: RLS on with no policies, so only the service role reads
-- or writes it.
ALTER TABLE public.generation_jobs ENABLE ROW LEVEL SECURITY;
