-- Gemzy Business: preset mood boards and faster activity filtering.
-- Additive only.

-- Mood-board reference images for a brand preset: [{id, key, width, height, createdAt}].
-- Preset-level (not versioned); published recipe versions stay immutable.
ALTER TABLE public.brand_presets
  ADD COLUMN IF NOT EXISTS references_json JSONB NOT NULL DEFAULT '[]'::jsonb;

-- Activity filters (who / what / when).
CREATE INDEX IF NOT EXISTS audit_events_org_actor_idx
  ON public.audit_events (org_id, actor_user_id, created_at DESC);
