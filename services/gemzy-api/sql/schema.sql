-- Gemzy content storage schema
-- Run against a PostgreSQL database (e.g. Supabase) to provision
-- the tables used by the mobile application and FastAPI backend.

-- Enable UUID generation helpers if they are not already available.
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- Enumerated plan tiers that match the PlanTier union in the app.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'plan_tier') THEN
    CREATE TYPE plan_tier AS ENUM ('Free', 'Pro', 'Designer');
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'prompt_engine_status') THEN
    CREATE TYPE prompt_engine_status AS ENUM ('draft', 'published', 'archived');
  END IF;
END$$;

CREATE TABLE IF NOT EXISTS profiles (
  id UUID PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
  name TEXT,
  plan plan_tier NOT NULL DEFAULT 'Free',
  credits INTEGER NOT NULL DEFAULT 0 CHECK (credits >= 0),
  trial_credits INTEGER NOT NULL DEFAULT 0 CHECK (trial_credits >= 0),
  purchased_credits INTEGER NOT NULL DEFAULT 0 CHECK (purchased_credits >= 0),
  subscription_period_type TEXT,
  subscription_expires_at TIMESTAMPTZ,
  edit_mode_trial_edits_remaining INTEGER NOT NULL DEFAULT 2 CHECK (
    edit_mode_trial_edits_remaining >= 0
    AND edit_mode_trial_edits_remaining <= 2
  ),
  avatar_url TEXT,
  notification_preferences JSONB NOT NULL DEFAULT jsonb_build_object(
    'gemzyUpdates', TRUE,
    'personalUpdates', TRUE,
    'email', TRUE
  ),
  is_admin BOOLEAN NOT NULL DEFAULT FALSE,
  deactivated_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS plan_settings (
  plan plan_tier PRIMARY KEY,
  initial_credits INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO plan_settings (plan, initial_credits) VALUES
  ('Free', 100),
  ('Pro', 500),
  ('Designer', 1000)
ON CONFLICT (plan) DO UPDATE SET initial_credits = excluded.initial_credits;

CREATE TABLE IF NOT EXISTS collections (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  cover_url TEXT,
  curated_by TEXT,
  description TEXT,
  tags TEXT[] NOT NULL DEFAULT '{}',
  liked BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS collections_user_created_idx
  ON collections (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS collection_items (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  collection_id UUID NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
  user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  external_id TEXT NOT NULL,
  image_url TEXT NOT NULL,
  category TEXT,
  model_id TEXT,
  model_name TEXT,
  is_new BOOLEAN NOT NULL DEFAULT FALSE,
  is_favorite BOOLEAN NOT NULL DEFAULT FALSE,
  metadata JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS collection_items_external_idx
  ON collection_items (collection_id, external_id);

CREATE INDEX IF NOT EXISTS collection_items_collection_idx
  ON collection_items (collection_id, created_at DESC);

CREATE INDEX IF NOT EXISTS collection_items_user_created_idx
  ON collection_items (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS models (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  plan plan_tier NOT NULL DEFAULT 'Free',
  gender TEXT NOT NULL DEFAULT 'female' CHECK (gender IN ('female', 'male')),
  highlight TEXT,
  description TEXT,
  image_url TEXT NOT NULL,
  tags TEXT[] NOT NULL DEFAULT '{}',
  spotlight_tag TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS model_likes (
  user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  model_id UUID NOT NULL REFERENCES models(id) ON DELETE CASCADE,
  liked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (user_id, model_id)
);

CREATE TABLE IF NOT EXISTS model_gallery (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  model_id UUID NOT NULL REFERENCES models(id) ON DELETE CASCADE,
  image_url TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS model_gallery_model_idx
  ON model_gallery (model_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_deletion_queue (
  user_id UUID PRIMARY KEY REFERENCES profiles(id) ON DELETE CASCADE,
  requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  scheduled_for TIMESTAMPTZ NOT NULL,
  grace_period_days INTEGER NOT NULL DEFAULT 30,
  status TEXT NOT NULL DEFAULT 'scheduled',
  error TEXT,
  deleted_at TIMESTAMPTZ,
  cancelled_at TIMESTAMPTZ,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS user_deletion_queue_schedule_idx
  ON user_deletion_queue (scheduled_for)
  WHERE status = 'scheduled';

CREATE TABLE IF NOT EXISTS app_notifications (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_key TEXT NOT NULL UNIQUE,
  category TEXT NOT NULL CHECK (category IN ('general', 'personal')),
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  action_pathname TEXT,
  action_params JSONB,
  action_url TEXT,
  target_user_id UUID REFERENCES profiles(id) ON DELETE CASCADE,
  published_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  expires_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS app_notifications_created_at_idx
  ON app_notifications (created_at DESC);

CREATE INDEX IF NOT EXISTS app_notifications_target_user_id_idx
  ON app_notifications (target_user_id);

CREATE INDEX IF NOT EXISTS app_notifications_is_active_idx
  ON app_notifications (is_active);

CREATE TABLE IF NOT EXISTS image_edit_feedback (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  edit_job_id TEXT NOT NULL,
  source_key TEXT,
  rating TEXT NOT NULL CHECK (rating IN ('awesome', 'good', 'okay', 'bad', 'very_bad')),
  comment TEXT,
  edit_option_ids TEXT[] NOT NULL DEFAULT '{}',
  edit_labels TEXT[] NOT NULL DEFAULT '{}',
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS image_edit_feedback_user_created_idx
  ON image_edit_feedback (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS image_edit_feedback_edit_job_idx
  ON image_edit_feedback (edit_job_id);

CREATE INDEX IF NOT EXISTS image_edit_feedback_rating_idx
  ON image_edit_feedback (rating);

CREATE TABLE IF NOT EXISTS prompt_tasks (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  key TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  description TEXT,
  surface TEXT,
  parent_task_id UUID REFERENCES prompt_tasks(id) ON DELETE SET NULL,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  display_defaults JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  updated_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS prompt_tasks_surface_idx
  ON prompt_tasks (surface, is_active);

CREATE TABLE IF NOT EXISTS prompt_engines (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  description TEXT,
  task_type TEXT NOT NULL,
  task_id UUID REFERENCES prompt_tasks(id) ON DELETE SET NULL,
  renderer_key TEXT NOT NULL,
  public_engine_key TEXT,
  is_user_selectable BOOLEAN NOT NULL DEFAULT FALSE,
  sort_order INTEGER NOT NULL DEFAULT 100,
  selector_pill_label TEXT,
  selector_title TEXT,
  selector_description TEXT,
  selector_badge TEXT,
  selector_image_key TEXT,
  selector_badge_image_key TEXT,
  input_schema JSONB NOT NULL DEFAULT '{}'::jsonb,
  output_schema JSONB NOT NULL DEFAULT '{}'::jsonb,
  labels JSONB NOT NULL DEFAULT '{}'::jsonb,
  published_version_id UUID,
  active_version_id UUID,
  created_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  updated_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS prompt_engines_task_type_idx
  ON prompt_engines (task_type);

CREATE INDEX IF NOT EXISTS prompt_engines_task_id_idx
  ON prompt_engines (task_id, is_user_selectable, sort_order);

CREATE INDEX IF NOT EXISTS prompt_engines_public_engine_key_idx
  ON prompt_engines (public_engine_key);

CREATE INDEX IF NOT EXISTS prompt_engines_active_version_id_idx
  ON prompt_engines (active_version_id);

CREATE TABLE IF NOT EXISTS prompt_engine_versions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  engine_id UUID NOT NULL REFERENCES prompt_engines(id) ON DELETE CASCADE,
  version_number INTEGER NOT NULL CHECK (version_number > 0),
  status prompt_engine_status NOT NULL DEFAULT 'draft',
  version_name TEXT,
  public_version_key TEXT NOT NULL,
  change_note TEXT,
  definition JSONB NOT NULL DEFAULT '{}'::jsonb,
  sample_input JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (engine_id, version_number)
);

CREATE INDEX IF NOT EXISTS prompt_engine_versions_engine_idx
  ON prompt_engine_versions (engine_id, version_number DESC);

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
    FROM pg_constraint
    WHERE conname = 'prompt_engines_published_version_id_fkey'
  ) THEN
    ALTER TABLE prompt_engines
      ADD CONSTRAINT prompt_engines_published_version_id_fkey
      FOREIGN KEY (published_version_id)
      REFERENCES prompt_engine_versions(id)
      ON DELETE SET NULL;
  END IF;

  IF NOT EXISTS (
    SELECT 1
    FROM pg_constraint
    WHERE conname = 'prompt_engines_active_version_id_fkey'
  ) THEN
    ALTER TABLE prompt_engines
      ADD CONSTRAINT prompt_engines_active_version_id_fkey
      FOREIGN KEY (active_version_id)
      REFERENCES prompt_engine_versions(id)
      ON DELETE SET NULL;
  END IF;
END$$;

CREATE TABLE IF NOT EXISTS prompt_task_routes (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  task_type TEXT NOT NULL,
  task_id UUID REFERENCES prompt_tasks(id) ON DELETE SET NULL,
  priority INTEGER NOT NULL DEFAULT 100,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  match_rules JSONB NOT NULL DEFAULT '{}'::jsonb,
  engine_id UUID NOT NULL REFERENCES prompt_engines(id) ON DELETE CASCADE,
  pinned_version_id UUID REFERENCES prompt_engine_versions(id) ON DELETE SET NULL,
  notes TEXT,
  created_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  updated_by UUID REFERENCES profiles(id) ON DELETE SET NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS prompt_task_routes_task_idx
  ON prompt_task_routes (task_type, is_active, priority);

CREATE INDEX IF NOT EXISTS prompt_task_routes_task_id_idx
  ON prompt_task_routes (task_id, is_active, priority);

CREATE TABLE IF NOT EXISTS push_tokens (
  token TEXT PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  platform TEXT NOT NULL CHECK (platform IN ('ios', 'android')),
  app_version TEXT,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  last_registered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS push_tokens_user_id_idx
  ON push_tokens (user_id);

CREATE INDEX IF NOT EXISTS push_tokens_is_active_idx
  ON push_tokens (is_active);

CREATE TABLE IF NOT EXISTS saved_looks (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  surface TEXT NOT NULL DEFAULT 'on-model',
  engine_id TEXT,
  style JSONB NOT NULL DEFAULT '{}'::jsonb,
  preview_url TEXT,
  preview_storage_path TEXT,
  required_plan plan_tier DEFAULT 'Pro',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS saved_looks_user_surface_updated_idx
  ON saved_looks (user_id, surface, updated_at DESC);

CREATE TABLE IF NOT EXISTS creation_look_presets (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  task_key TEXT NOT NULL REFERENCES prompt_tasks(key) ON DELETE CASCADE,
  engine_id TEXT NOT NULL,
  name TEXT NOT NULL,
  style JSONB NOT NULL DEFAULT '{}'::jsonb,
  preview_url TEXT,
  preview_storage_path TEXT,
  required_plan plan_tier DEFAULT 'Free',
  sort_order INTEGER NOT NULL DEFAULT 100,
  is_active BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS creation_look_presets_task_engine_idx
  ON creation_look_presets (task_key, engine_id, is_active, sort_order);

CREATE UNIQUE INDEX IF NOT EXISTS creation_look_presets_task_engine_name_idx
  ON creation_look_presets (task_key, engine_id, lower(name));

CREATE TABLE IF NOT EXISTS generation_credit_refunds (
  job_id TEXT PRIMARY KEY,
  user_id UUID NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
  refunded_credits INTEGER NOT NULL DEFAULT 0 CHECK (refunded_credits >= 0),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE generation_credit_refunds ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS generation_jobs (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  job_type TEXT NOT NULL DEFAULT 'generation',
  status TEXT NOT NULL,
  dispatch_attempt INTEGER NOT NULL DEFAULT 1 CHECK (dispatch_attempt >= 1),
  snapshot JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS generation_jobs_user_created_idx
  ON generation_jobs (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS generation_jobs_active_updated_idx
  ON generation_jobs (updated_at)
  WHERE status IN ('queued', 'in_progress');

ALTER TABLE generation_jobs ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS push_notification_logs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  notification_id UUID REFERENCES app_notifications(id) ON DELETE SET NULL,
  user_id UUID REFERENCES profiles(id) ON DELETE SET NULL,
  push_token TEXT,
  provider TEXT NOT NULL DEFAULT 'expo',
  status TEXT NOT NULL CHECK (status IN ('accepted', 'failed')),
  ticket_id TEXT,
  error_code TEXT,
  error_message TEXT,
  payload JSONB,
  ticket JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS push_notification_logs_notification_id_idx
  ON push_notification_logs (notification_id);

CREATE INDEX IF NOT EXISTS push_notification_logs_user_id_idx
  ON push_notification_logs (user_id);

CREATE INDEX IF NOT EXISTS push_notification_logs_status_idx
  ON push_notification_logs (status);

CREATE INDEX IF NOT EXISTS push_notification_logs_ticket_id_idx
  ON push_notification_logs (ticket_id);

-- Utility trigger to keep updated_at columns fresh.
CREATE OR REPLACE FUNCTION set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
  NEW.updated_at = NOW();
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION public.refund_generation_credits(
  p_job_id TEXT,
  p_user_id UUID,
  p_target_refunded_credits INTEGER
)
RETURNS TABLE (
  remaining_credits INTEGER,
  refunded_credits INTEGER
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  existing_user_id UUID;
  current_refunded INTEGER;
  refund_delta INTEGER;
BEGIN
  IF p_job_id IS NULL OR btrim(p_job_id) = '' THEN
    RAISE EXCEPTION 'job id is required';
  END IF;
  IF p_target_refunded_credits < 0 THEN
    RAISE EXCEPTION 'target refunded credits cannot be negative';
  END IF;

  INSERT INTO public.generation_credit_refunds (
    job_id,
    user_id,
    refunded_credits
  )
  VALUES (
    p_job_id,
    p_user_id,
    0
  )
  ON CONFLICT (job_id) DO NOTHING;

  SELECT refunds.user_id, refunds.refunded_credits
  INTO existing_user_id, current_refunded
  FROM public.generation_credit_refunds refunds
  WHERE refunds.job_id = p_job_id
  FOR UPDATE;

  IF existing_user_id IS DISTINCT FROM p_user_id THEN
    RAISE EXCEPTION 'generation refund owner mismatch';
  END IF;

  refund_delta := GREATEST(0, p_target_refunded_credits - current_refunded);
  IF refund_delta > 0 THEN
    UPDATE public.profiles
    SET trial_credits = CASE
          WHEN subscription_period_type = 'TRIAL'
            AND subscription_expires_at > NOW()
          THEN LEAST(100, trial_credits + refund_delta)
          ELSE trial_credits
        END,
        credits = credits + CASE
          WHEN subscription_period_type = 'TRIAL'
            AND subscription_expires_at > NOW()
          THEN GREATEST(0, refund_delta - (100 - trial_credits))
          ELSE refund_delta
        END
    WHERE id = p_user_id;

    IF NOT FOUND THEN
      RAISE EXCEPTION 'generation refund profile not found';
    END IF;

    current_refunded := current_refunded + refund_delta;
    UPDATE public.generation_credit_refunds
    SET refunded_credits = current_refunded,
        updated_at = NOW()
    WHERE job_id = p_job_id;
  END IF;

  RETURN QUERY
  SELECT
    profiles.trial_credits + profiles.credits + profiles.purchased_credits,
    current_refunded
  FROM public.profiles
  WHERE profiles.id = p_user_id;
END;
$$;

REVOKE ALL ON FUNCTION public.refund_generation_credits(TEXT, UUID, INTEGER)
  FROM PUBLIC;
REVOKE ALL ON FUNCTION public.refund_generation_credits(TEXT, UUID, INTEGER)
  FROM anon, authenticated;
GRANT EXECUTE ON FUNCTION public.refund_generation_credits(TEXT, UUID, INTEGER)
  TO service_role;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'collections_set_updated_at'
  ) THEN
    CREATE TRIGGER collections_set_updated_at
      BEFORE UPDATE ON collections
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'profiles_set_updated_at'
  ) THEN
    CREATE TRIGGER profiles_set_updated_at
      BEFORE UPDATE ON profiles
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'creation_look_presets_set_updated_at'
  ) THEN
    CREATE TRIGGER creation_look_presets_set_updated_at
      BEFORE UPDATE ON creation_look_presets
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'saved_looks_set_updated_at'
  ) THEN
    CREATE TRIGGER saved_looks_set_updated_at
      BEFORE UPDATE ON saved_looks
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'plan_settings_set_updated_at'
  ) THEN
    CREATE TRIGGER plan_settings_set_updated_at
      BEFORE UPDATE ON plan_settings
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'models_set_updated_at'
  ) THEN
    CREATE TRIGGER models_set_updated_at
      BEFORE UPDATE ON models
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'user_deletion_queue_set_updated_at'
  ) THEN
    CREATE TRIGGER user_deletion_queue_set_updated_at
      BEFORE UPDATE ON user_deletion_queue
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'app_notifications_set_updated_at'
  ) THEN
    CREATE TRIGGER app_notifications_set_updated_at
      BEFORE UPDATE ON app_notifications
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'image_edit_feedback_set_updated_at'
  ) THEN
    CREATE TRIGGER image_edit_feedback_set_updated_at
      BEFORE UPDATE ON image_edit_feedback
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'prompt_tasks_set_updated_at'
  ) THEN
    CREATE TRIGGER prompt_tasks_set_updated_at
      BEFORE UPDATE ON prompt_tasks
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'prompt_engines_set_updated_at'
  ) THEN
    CREATE TRIGGER prompt_engines_set_updated_at
      BEFORE UPDATE ON prompt_engines
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'prompt_task_routes_set_updated_at'
  ) THEN
    CREATE TRIGGER prompt_task_routes_set_updated_at
      BEFORE UPDATE ON prompt_task_routes
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'push_tokens_set_updated_at'
  ) THEN
    CREATE TRIGGER push_tokens_set_updated_at
      BEFORE UPDATE ON push_tokens
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'push_notification_logs_set_updated_at'
  ) THEN
    CREATE TRIGGER push_notification_logs_set_updated_at
      BEFORE UPDATE ON push_notification_logs
      FOR EACH ROW
      EXECUTE FUNCTION set_updated_at();
  END IF;
END$$;

CREATE OR REPLACE FUNCTION public.handle_auth_user_profile()
RETURNS TRIGGER AS $$
DECLARE
  default_name TEXT;
  default_avatar_url TEXT;
  free_credits INTEGER;
BEGIN
  default_name := NULLIF(BTRIM(COALESCE(
    NEW.raw_user_meta_data ->> 'name',
    NEW.raw_user_meta_data ->> 'full_name'
  )), '');
  default_avatar_url := NULLIF(BTRIM(COALESCE(
    NEW.raw_user_meta_data ->> 'avatar_url',
    NEW.raw_user_meta_data ->> 'avatarUrl',
    NEW.raw_user_meta_data ->> 'picture'
  )), '');

  SELECT initial_credits
  INTO free_credits
  FROM public.plan_settings
  WHERE plan::text = 'Free'
  LIMIT 1;

  INSERT INTO public.profiles (
    id,
    name,
    plan,
    credits,
    avatar_url
  )
  VALUES (
    NEW.id,
    default_name,
    'Free',
    COALESCE(free_credits, 0),
    default_avatar_url
  )
  ON CONFLICT (id) DO NOTHING;

  RETURN NEW;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger WHERE tgname = 'on_auth_user_created'
  ) THEN
    CREATE TRIGGER on_auth_user_created
      AFTER INSERT ON auth.users
      FOR EACH ROW
      EXECUTE FUNCTION public.handle_auth_user_profile();
  END IF;
END$$;
