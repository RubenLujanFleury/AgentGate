-- Migration 0001: the request ledger, one row per chat request (FR-37).
-- ponytail: IF NOT EXISTS runs on every start and no version table tracks state.
-- Add a schema_migrations table when a migration cannot be rerun safely.

CREATE TABLE IF NOT EXISTS ledger (
    id                      bigserial PRIMARY KEY,
    request_id              text NOT NULL,
    key_id                  text,
    ingress_format          text NOT NULL,
    requested_model         text NOT NULL,
    served_model            text,
    backend                 text,
    status                  integer NOT NULL,
    input_tokens            integer,
    output_tokens           integer,
    cost                    numeric(14, 6),
    total_latency_ms        double precision NOT NULL,
    time_to_first_token_ms  double precision,
    fallback_used           boolean NOT NULL,
    partial                 boolean NOT NULL,
    created_at              timestamptz NOT NULL DEFAULT now()
);
