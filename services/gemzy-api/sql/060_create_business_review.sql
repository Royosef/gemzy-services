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
