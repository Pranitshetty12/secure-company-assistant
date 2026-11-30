CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS users (
  id text PRIMARY KEY, name text NOT NULL, role text NOT NULL, pw_hash text NOT NULL,
  approve_limit_minor bigint NOT NULL DEFAULT 0, active boolean NOT NULL DEFAULT true);
CREATE TABLE IF NOT EXISTS sessions (
  id text PRIMARY KEY, user_id text NOT NULL REFERENCES users, expires_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS customers (id text PRIMARY KEY, name text NOT NULL, recipient_ref text NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
  id text PRIMARY KEY, kind text NOT NULL, customer_id text REFERENCES customers, title text NOT NULL,
  body text NOT NULL, version int NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS chunks (
  id text PRIMARY KEY, doc_id text NOT NULL REFERENCES documents ON DELETE CASCADE, ord int NOT NULL,
  body text NOT NULL, embedding vector(384) NOT NULL,
  tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', body)) STORED);
CREATE INDEX IF NOT EXISTS chunks_tsv ON chunks USING gin (tsv);
CREATE TABLE IF NOT EXISTS invoices (
  id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, currency text NOT NULL,
  version int NOT NULL DEFAULT 1, paid_minor bigint NOT NULL CHECK (paid_minor >= 0),
  doc_id text NOT NULL REFERENCES documents);
CREATE TABLE IF NOT EXISTS invoice_lines (
  id text PRIMARY KEY, invoice_id text NOT NULL REFERENCES invoices, sku text NOT NULL,
  description text NOT NULL, qty int NOT NULL, unit_minor bigint NOT NULL, delivered_qty int NOT NULL);
CREATE TABLE IF NOT EXISTS contract_terms (
  customer_id text NOT NULL REFERENCES customers, sku text NOT NULL, unit_minor bigint NOT NULL,
  doc_id text NOT NULL REFERENCES documents, PRIMARY KEY (customer_id, sku));
CREATE TABLE IF NOT EXISTS audit_log (
  seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(),
  actor text NOT NULL, action text NOT NULL, detail jsonb NOT NULL, prev_hash text NOT NULL, hash text NOT NULL);
CREATE TABLE IF NOT EXISTS audit_head (
  one boolean PRIMARY KEY DEFAULT true CHECK (one), count bigint NOT NULL, hash text NOT NULL, mac text NOT NULL);
CREATE TABLE IF NOT EXISTS login_attempts (who text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE INDEX IF NOT EXISTS login_attempts_who ON login_attempts (who, at);
CREATE TABLE IF NOT EXISTS permission_intents (
  id text PRIMARY KEY, actor text NOT NULL, change jsonb NOT NULL,
  at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE TABLE IF NOT EXISTS permission_epoch (one boolean PRIMARY KEY DEFAULT true CHECK (one), epoch bigint NOT NULL);
INSERT INTO permission_epoch VALUES (true, 0) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS permission_changes (
  epoch bigint PRIMARY KEY, actor text NOT NULL, change jsonb NOT NULL, zedtoken text NOT NULL,
  at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS proposals (
  id text PRIMARY KEY, version int NOT NULL DEFAULT 1, invoice_id text NOT NULL REFERENCES invoices,
  invoice_version int NOT NULL, line_id text NOT NULL REFERENCES invoice_lines, error_type text NOT NULL,
  recipient_ref text NOT NULL, amount_minor bigint NOT NULL CHECK (amount_minor > 0), currency text NOT NULL,
  requester text NOT NULL REFERENCES users, reason text NOT NULL, state text NOT NULL,
  hash text NOT NULL, approver text REFERENCES users, approved_hash text, approved_at timestamptz,
  expires_at timestamptz NOT NULL, idempotency_key text UNIQUE NOT NULL, provider_ref text,
  first_sent_at timestamptz, attempts int NOT NULL DEFAULT 0, note text,
  lease_owner text, lease_until timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
  CHECK (state IN ('PROPOSED','APPROVED','EXECUTING','SUCCEEDED','FAILED','UNKNOWN','REJECTED','EXPIRED','INVALIDATED')),
  CHECK (approver IS NULL OR approver <> requester));
CREATE UNIQUE INDEX IF NOT EXISTS one_open_proposal ON proposals (invoice_id)
  WHERE state IN ('PROPOSED','APPROVED','EXECUTING','UNKNOWN');
CREATE TABLE IF NOT EXISTS lineage (
  kind text NOT NULL, object_id text NOT NULL, doc_id text NOT NULL, doc_version int NOT NULL,
  PRIMARY KEY (kind, object_id, doc_id));
