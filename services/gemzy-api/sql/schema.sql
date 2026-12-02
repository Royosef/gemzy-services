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

-- ---------------------------------------------------------------------------
-- From 058_create_organizations.sql
-- ---------------------------------------------------------------------------
-- Gemzy Business, Phase 1: organizations, brands, memberships, invitations,
-- audit log and the org credit ledger.
--
-- Additive only. Every existing user gets a personal organization (kind
-- 'personal') with a default brand and an owner membership. Consumer features
-- keep using profiles.* credits and user_id scoping; nothing existing changes.
-- All tables are backend-only (RLS on, no client policies).

CREATE TABLE IF NOT EXISTS public.organizations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  kind TEXT NOT NULL CHECK (kind IN ('personal', 'business')),
  name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
  -- SET NULL, not CASCADE: deleting the owner's account must not wipe a team's
  -- business org. Personal orgs are removed with their user (trigger below).
  owner_user_id UUID REFERENCES public.profiles(id) ON DELETE SET NULL,
  business_enabled BOOLEAN NOT NULL DEFAULT FALSE,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
  -- Business limits (plan: 1,000 slots per run, 4 concurrent jobs per org).
  max_slots_per_run INTEGER NOT NULL DEFAULT 1000 CHECK (max_slots_per_run > 0),
  max_concurrent_jobs INTEGER NOT NULL DEFAULT 4 CHECK (max_concurrent_jobs > 0),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS organizations_one_personal_per_user
  ON public.organizations (owner_user_id) WHERE kind = 'personal';

CREATE TABLE IF NOT EXISTS public.brands (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
  settings JSONB NOT NULL DEFAULT '{}'::jsonb,
  archived_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (org_id, id)
);

CREATE INDEX IF NOT EXISTS brands_org_idx ON public.brands (org_id);

CREATE TABLE IF NOT EXISTS public.memberships (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  user_id UUID NOT NULL REFERENCES public.profiles(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'reviewer')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
  joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (org_id, user_id)
);

CREATE INDEX IF NOT EXISTS memberships_user_idx ON public.memberships (user_id);

CREATE TABLE IF NOT EXISTS public.invitations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  email_normalized TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin', 'member', 'reviewer')),
  token_hash TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'revoked')),
  invited_by UUID REFERENCES public.profiles(id) ON DELETE SET NULL,
  accepted_by UUID REFERENCES public.profiles(id) ON DELETE SET NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS invitations_org_idx ON public.invitations (org_id, status);

CREATE TABLE IF NOT EXISTS public.audit_events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  brand_id UUID,
  actor_user_id UUID,
  actor_type TEXT NOT NULL DEFAULT 'user' CHECK (actor_type IN ('user', 'admin', 'system')),
  action TEXT NOT NULL,
  resource_type TEXT NOT NULL,
  resource_id TEXT,
  request_id TEXT,
  change_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS audit_events_org_created_idx
  ON public.audit_events (org_id, created_at DESC);

-- Append-only: block UPDATE/DELETE even for the service role.
CREATE OR REPLACE FUNCTION public.audit_events_append_only()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_events is append-only';
END;
$$;

DROP TRIGGER IF EXISTS audit_events_no_update ON public.audit_events;
CREATE TRIGGER audit_events_no_update
  BEFORE UPDATE ON public.audit_events
  FOR EACH ROW EXECUTE FUNCTION public.audit_events_append_only();

-- Org credit ledger (business orgs only; personal orgs keep profiles credits).
-- amount is the signed effect on the available balance:
--   grant +n, reserve -n, release +n, settle 0 (records consumption: units=n),
--   adjust +/-n. op_key makes every operation idempotent.
CREATE TABLE IF NOT EXISTS public.org_credit_ledger (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  op_key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK (kind IN ('grant', 'reserve', 'release', 'settle', 'adjust')),
  amount INTEGER NOT NULL,
  units INTEGER NOT NULL DEFAULT 0 CHECK (units >= 0),
  category TEXT,
  run_id UUID,
  actor_user_id UUID,
  note TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS org_credit_ledger_org_idx
  ON public.org_credit_ledger (org_id, created_at DESC);

DROP TRIGGER IF EXISTS org_credit_ledger_no_update ON public.org_credit_ledger;
CREATE TRIGGER org_credit_ledger_no_update
  BEFORE UPDATE ON public.org_credit_ledger
  FOR EACH ROW EXECUTE FUNCTION public.audit_events_append_only();

ALTER TABLE public.organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.brands ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.invitations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.audit_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.org_credit_ledger ENABLE ROW LEVEL SECURITY;

-- ---------------------------------------------------------------------------
-- Ledger operation: idempotent by op_key, serialized per org, and refusing a
-- debit that would take the available balance below zero.
-- Returns applied=false (and the balance) when op_key was already applied.
-- Raises 'insufficient_org_credits' (P0001) when funds are missing.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.org_ledger_apply(
  p_org_id UUID,
  p_op_key TEXT,
  p_kind TEXT,
  p_amount INTEGER,
  p_units INTEGER DEFAULT 0,
  p_category TEXT DEFAULT NULL,
  p_run_id UUID DEFAULT NULL,
  p_actor_user_id UUID DEFAULT NULL,
  p_note TEXT DEFAULT NULL
)
RETURNS TABLE (applied BOOLEAN, balance INTEGER)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  current_balance INTEGER;
BEGIN
  PERFORM 1 FROM public.organizations WHERE id = p_org_id FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'organization_not_found';
  END IF;

  SELECT COALESCE(SUM(l.amount), 0) INTO current_balance
  FROM public.org_credit_ledger l WHERE l.org_id = p_org_id;

  IF EXISTS (SELECT 1 FROM public.org_credit_ledger WHERE op_key = p_op_key) THEN
    RETURN QUERY SELECT FALSE, current_balance;
    RETURN;
  END IF;

  IF p_amount < 0 AND current_balance + p_amount < 0 THEN
    RAISE EXCEPTION 'insufficient_org_credits';
  END IF;

  INSERT INTO public.org_credit_ledger (
    org_id, op_key, kind, amount, units, category, run_id, actor_user_id, note
  ) VALUES (
    p_org_id, p_op_key, p_kind, p_amount, GREATEST(0, COALESCE(p_units, 0)),
    p_category, p_run_id, p_actor_user_id, p_note
  );

  RETURN QUERY SELECT TRUE, current_balance + p_amount;
END;
$$;

CREATE OR REPLACE FUNCTION public.org_credit_balance(p_org_id UUID)
RETURNS INTEGER
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
  SELECT COALESCE(SUM(amount), 0)::INTEGER
  FROM public.org_credit_ledger WHERE org_id = p_org_id;
$$;

-- ---------------------------------------------------------------------------
-- Personal organization for every user (idempotent).
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.ensure_personal_org(p_user_id UUID)
RETURNS UUID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  existing UUID;
  created UUID;
  display_name TEXT;
BEGIN
  SELECT id INTO existing FROM public.organizations
  WHERE owner_user_id = p_user_id AND kind = 'personal';
  IF existing IS NOT NULL THEN
    RETURN existing;
  END IF;

  SELECT COALESCE(NULLIF(trim(name), ''), 'Personal') INTO display_name
  FROM public.profiles WHERE id = p_user_id;
  IF NOT FOUND THEN
    RETURN NULL;
  END IF;

  INSERT INTO public.organizations (kind, name, owner_user_id)
  VALUES ('personal', left(display_name, 120), p_user_id)
  ON CONFLICT (owner_user_id) WHERE kind = 'personal' DO NOTHING
  RETURNING id INTO created;

  IF created IS NULL THEN
    SELECT id INTO created FROM public.organizations
    WHERE owner_user_id = p_user_id AND kind = 'personal';
    RETURN created;
  END IF;

  INSERT INTO public.brands (org_id, name) VALUES (created, left(display_name, 120));
  INSERT INTO public.memberships (org_id, user_id, role)
  VALUES (created, p_user_id, 'owner')
  ON CONFLICT (org_id, user_id) DO NOTHING;

  RETURN created;
END;
$$;

CREATE OR REPLACE FUNCTION public.handle_profile_personal_org()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  PERFORM public.ensure_personal_org(NEW.id);
  RETURN NEW;
EXCEPTION WHEN OTHERS THEN
  -- Never block sign-up; the API re-runs ensure_personal_org on demand.
  RAISE WARNING 'ensure_personal_org failed for %: %', NEW.id, SQLERRM;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS on_profile_created_personal_org ON public.profiles;
CREATE TRIGGER on_profile_created_personal_org
  AFTER INSERT ON public.profiles
  FOR EACH ROW EXECUTE FUNCTION public.handle_profile_personal_org();

CREATE OR REPLACE FUNCTION public.handle_profile_deleted_personal_org()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
BEGIN
  DELETE FROM public.organizations
  WHERE owner_user_id = OLD.id AND kind = 'personal';
  RETURN OLD;
END;
$$;

DROP TRIGGER IF EXISTS on_profile_deleted_personal_org ON public.profiles;
CREATE TRIGGER on_profile_deleted_personal_org
  BEFORE DELETE ON public.profiles
  FOR EACH ROW EXECUTE FUNCTION public.handle_profile_deleted_personal_org();

-- Backfill existing users.
DO $$
DECLARE
  r RECORD;
BEGIN
  FOR r IN SELECT p.id FROM public.profiles p
           WHERE NOT EXISTS (
             SELECT 1 FROM public.organizations o
             WHERE o.owner_user_id = p.id AND o.kind = 'personal'
           )
  LOOP
    PERFORM public.ensure_personal_org(r.id);
  END LOOP;
END$$;

REVOKE ALL ON FUNCTION public.org_ledger_apply(UUID, TEXT, TEXT, INTEGER, INTEGER, TEXT, UUID, UUID, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.org_ledger_apply(UUID, TEXT, TEXT, INTEGER, INTEGER, TEXT, UUID, UUID, TEXT) TO service_role;
REVOKE ALL ON FUNCTION public.org_credit_balance(UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.org_credit_balance(UUID) TO service_role;
REVOKE ALL ON FUNCTION public.ensure_personal_org(UUID) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.ensure_personal_org(UUID) TO service_role;

-- generation_jobs groundwork for business work (nullable, no backfill needed).
ALTER TABLE public.generation_jobs ADD COLUMN IF NOT EXISTS org_id UUID;

-- ---------------------------------------------------------------------------
-- From 059_create_business_catalog_and_batches.sql
-- ---------------------------------------------------------------------------
-- Gemzy Business, Phase 2: catalog, imports, worksets ("Collections" in the
-- UI; the consumer gallery already owns `collections`), batch runs, slots and
-- generated assets. Additive only; backend-only tables (RLS on, no policies).

CREATE TABLE IF NOT EXISTS public.products (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  brand_id UUID NOT NULL,
  title TEXT NOT NULL CHECK (char_length(title) BETWEEN 1 AND 300),
  category TEXT NOT NULL DEFAULT 'other',
  external_id TEXT,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
  metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  -- Brand must belong to the same org.
  FOREIGN KEY (org_id, brand_id) REFERENCES public.brands (org_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS products_org_brand_idx ON public.products (org_id, brand_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS products_brand_external_id
  ON public.products (brand_id, external_id) WHERE external_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.variants (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  product_id UUID NOT NULL REFERENCES public.products(id) ON DELETE CASCADE,
  variant_key TEXT NOT NULL,
  sku TEXT,
  options_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  physical_attributes_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (product_id, variant_key)
);

CREATE INDEX IF NOT EXISTS variants_org_sku_idx ON public.variants (org_id, sku);

CREATE TABLE IF NOT EXISTS public.source_assets (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  storage_key TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  mime TEXT NOT NULL,
  width INTEGER,
  height INTEGER,
  original_filename TEXT,
  origin TEXT NOT NULL DEFAULT 'upload',
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (org_id, sha256)
);

CREATE TABLE IF NOT EXISTS public.source_asset_links (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  product_id UUID NOT NULL REFERENCES public.products(id) ON DELETE CASCADE,
  variant_id UUID REFERENCES public.variants(id) ON DELETE CASCADE,
  source_asset_id UUID NOT NULL REFERENCES public.source_assets(id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'primary',
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS source_asset_links_unique
  ON public.source_asset_links (
    product_id,
    COALESCE(variant_id, '00000000-0000-0000-0000-000000000000'::uuid),
    source_asset_id
  );

CREATE TABLE IF NOT EXISTS public.imports (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  brand_id UUID NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('csv', 'images', 'zip')),
  state TEXT NOT NULL DEFAULT 'awaiting_upload'
    CHECK (state IN ('awaiting_upload', 'processing', 'completed', 'failed')),
  csv_text TEXT,
  default_category TEXT,
  files_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  report_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_by UUID,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  FOREIGN KEY (org_id, brand_id) REFERENCES public.brands (org_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS imports_org_idx ON public.imports (org_id, created_at DESC);

CREATE TABLE IF NOT EXISTS public.worksets (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  brand_id UUID NOT NULL,
  name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
  archived_at TIMESTAMPTZ,
  created_by UUID,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  FOREIGN KEY (org_id, brand_id) REFERENCES public.brands (org_id, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.workset_items (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  workset_id UUID NOT NULL REFERENCES public.worksets(id) ON DELETE CASCADE,
  product_id UUID NOT NULL REFERENCES public.products(id) ON DELETE CASCADE,
  variant_id UUID REFERENCES public.variants(id) ON DELETE CASCADE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS workset_items_unique
  ON public.workset_items (
    workset_id,
    product_id,
    COALESCE(variant_id, '00000000-0000-0000-0000-000000000000'::uuid)
  );

CREATE TABLE IF NOT EXISTS public.batch_runs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  brand_id UUID NOT NULL,
  workset_id UUID REFERENCES public.worksets(id) ON DELETE SET NULL,
  preset_version_id UUID,
  name TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN (
    'queued', 'running', 'paused', 'cancelling', 'cancelled',
    'completed', 'completed_with_errors', 'failed'
  )),
  config_snapshot JSONB NOT NULL,
  quote_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  qc_enabled BOOLEAN NOT NULL DEFAULT TRUE,
  reserved_credits INTEGER NOT NULL DEFAULT 0,
  requested_by UUID,
  idempotency_key TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  completed_at TIMESTAMPTZ,
  UNIQUE (org_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS batch_runs_org_state_idx ON public.batch_runs (org_id, state, created_at DESC);

CREATE TABLE IF NOT EXISTS public.batch_slots (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  run_id UUID NOT NULL REFERENCES public.batch_runs(id) ON DELETE CASCADE,
  product_id UUID NOT NULL,
  variant_id UUID,
  slot_key TEXT NOT NULL,
  output_index INTEGER NOT NULL DEFAULT 0,
  position INTEGER NOT NULL DEFAULT 0,
  resolved_config JSONB NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
    'pending', 'dispatching', 'generating', 'qc_pending', 'ready', 'failed', 'cancelled'
  )),
  review_state TEXT NOT NULL DEFAULT 'pending'
    CHECK (review_state IN ('pending', 'approved', 'rejected')),
  attempts INTEGER NOT NULL DEFAULT 0,
  current_job_id TEXT,
  current_asset_id UUID,
  charged BOOLEAN NOT NULL DEFAULT FALSE,
  regenerate_notes TEXT,
  error_code TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS batch_slots_unique
  ON public.batch_slots (
    run_id,
    product_id,
    COALESCE(variant_id, '00000000-0000-0000-0000-000000000000'::uuid),
    slot_key,
    output_index
  );
CREATE INDEX IF NOT EXISTS batch_slots_run_state_idx ON public.batch_slots (run_id, state, position);
CREATE INDEX IF NOT EXISTS batch_slots_org_state_idx ON public.batch_slots (org_id, state);

CREATE TABLE IF NOT EXISTS public.generated_assets (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  run_id UUID NOT NULL REFERENCES public.batch_runs(id) ON DELETE CASCADE,
  slot_id UUID NOT NULL REFERENCES public.batch_slots(id) ON DELETE CASCADE,
  job_id TEXT NOT NULL,
  attempt_no INTEGER NOT NULL DEFAULT 1,
  storage_key TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  width INTEGER,
  height INTEGER,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS generated_assets_slot_idx ON public.generated_assets (slot_id, created_at);

CREATE TABLE IF NOT EXISTS public.exports (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  run_id UUID NOT NULL REFERENCES public.batch_runs(id) ON DELETE CASCADE,
  state TEXT NOT NULL DEFAULT 'processing' CHECK (state IN ('processing', 'completed', 'failed')),
  storage_key TEXT,
  item_count INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  requested_by UUID,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Batch attempts are generation_jobs rows linked to their slot.
ALTER TABLE public.generation_jobs ADD COLUMN IF NOT EXISTS batch_slot_id UUID;

ALTER TABLE public.products ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.variants ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.source_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.source_asset_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.imports ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.worksets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.workset_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.batch_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.batch_slots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.generated_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.exports ENABLE ROW LEVEL SECURITY;

-- ---------------------------------------------------------------------------
-- From 060_create_business_review.sql
-- ---------------------------------------------------------------------------
-- Gemzy Business, Phase 3: advisory quality checks and human review.
-- QC findings are warnings only; approval is always a human decision tied to
-- the exact generated asset. Additive; backend-only tables.

CREATE TABLE IF NOT EXISTS public.qc_evaluations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  slot_id UUID NOT NULL REFERENCES public.batch_slots(id) ON DELETE CASCADE,
  asset_id UUID NOT NULL REFERENCES public.generated_assets(id) ON DELETE CASCADE,
  evaluator_version TEXT NOT NULL,
  -- 'pass' | 'warnings' | 'unavailable'
  decision TEXT NOT NULL CHECK (decision IN ('pass', 'warnings', 'unavailable')),
  findings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  summary TEXT,
  latency_ms INTEGER,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (asset_id)
);

CREATE TABLE IF NOT EXISTS public.reviews (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  slot_id UUID NOT NULL REFERENCES public.batch_slots(id) ON DELETE CASCADE,
  asset_id UUID REFERENCES public.generated_assets(id) ON DELETE SET NULL,
  reviewer_id UUID,
  decision TEXT NOT NULL CHECK (decision IN ('approve', 'reject', 'regenerate')),
  notes TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS reviews_slot_idx ON public.reviews (slot_id, created_at DESC);

ALTER TABLE public.qc_evaluations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.reviews ENABLE ROW LEVEL SECURITY;

-- ---------------------------------------------------------------------------
-- From 061_create_brand_presets.sql
-- ---------------------------------------------------------------------------
-- Gemzy Business, Phase 4: private, versioned brand presets.
-- Published versions are immutable; runs reference the exact version (and
-- also freeze a compiled snapshot into each slot). Additive; backend-only.

CREATE TABLE IF NOT EXISTS public.brand_presets (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  brand_id UUID NOT NULL,
  name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 120),
  description TEXT,
  base_public_preset_id UUID,
  current_version_id UUID,
  archived_at TIMESTAMPTZ,
  created_by UUID,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  FOREIGN KEY (org_id, brand_id) REFERENCES public.brands (org_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS brand_presets_org_brand_idx ON public.brand_presets (org_id, brand_id);

CREATE TABLE IF NOT EXISTS public.brand_preset_versions (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id UUID NOT NULL REFERENCES public.organizations(id) ON DELETE CASCADE,
  preset_id UUID NOT NULL REFERENCES public.brand_presets(id) ON DELETE CASCADE,
  version INTEGER NOT NULL CHECK (version >= 1),
  state TEXT NOT NULL DEFAULT 'draft' CHECK (state IN ('draft', 'published')),
  recipe_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  revision INTEGER NOT NULL DEFAULT 1,
  created_by UUID,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  published_at TIMESTAMPTZ,
  UNIQUE (preset_id, version)
);

-- At most one draft per preset.
CREATE UNIQUE INDEX IF NOT EXISTS brand_preset_versions_one_draft
  ON public.brand_preset_versions (preset_id) WHERE state = 'draft';

-- Published versions can't change.
CREATE OR REPLACE FUNCTION public.brand_preset_versions_immutable()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.state = 'published' THEN
    RAISE EXCEPTION 'published preset versions are immutable';
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS brand_preset_versions_no_edit ON public.brand_preset_versions;
CREATE TRIGGER brand_preset_versions_no_edit
  BEFORE UPDATE ON public.brand_preset_versions
  FOR EACH ROW EXECUTE FUNCTION public.brand_preset_versions_immutable();

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'batch_runs_preset_version_fk'
  ) THEN
    ALTER TABLE public.batch_runs
      ADD CONSTRAINT batch_runs_preset_version_fk
      FOREIGN KEY (preset_version_id) REFERENCES public.brand_preset_versions(id) ON DELETE SET NULL
      NOT VALID;
  END IF;
END$$;

ALTER TABLE public.brand_presets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.brand_preset_versions ENABLE ROW LEVEL SECURITY;

-- From 062_business_preset_references.sql
-- Gemzy Business: preset mood boards and faster activity filtering.
-- Additive only.

-- Mood-board reference images for a brand preset: [{id, key, width, height, createdAt}].
-- Preset-level (not versioned); published recipe versions stay immutable.
ALTER TABLE public.brand_presets
  ADD COLUMN IF NOT EXISTS references_json JSONB NOT NULL DEFAULT '[]'::jsonb;

-- Activity filters (who / what / when).
CREATE INDEX IF NOT EXISTS audit_events_org_actor_idx
  ON public.audit_events (org_id, actor_user_id, created_at DESC);
