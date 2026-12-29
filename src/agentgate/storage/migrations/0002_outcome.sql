-- Migration 0002: outcome, the reason a request ended, when the status alone does not say.
-- Nullable, so rows written before this migration stay valid. "error" marks an agent
-- timeout: the client stalled and the gateway cut the stream (ADR 0006). IF NOT EXISTS keeps
-- a rerun on every start safe.

ALTER TABLE ledger ADD COLUMN IF NOT EXISTS outcome text;
