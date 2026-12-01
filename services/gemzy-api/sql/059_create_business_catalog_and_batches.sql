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
