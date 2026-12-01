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
