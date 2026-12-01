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
