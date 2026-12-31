-- Tarnfield submission triage. Every submission is its own row and is never deleted.
CREATE SEQUENCE IF NOT EXISTS submission_number START 2050;
CREATE SEQUENCE IF NOT EXISTS business_number START 411;
CREATE SEQUENCE IF NOT EXISTS policy_record_number START 7001;

CREATE TABLE IF NOT EXISTS business (
    id text PRIMARY KEY DEFAULT 'B-' || lpad(nextval('business_number')::text, 4, '0'),
    name text NOT NULL, tax_id text, address text, created_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS submission (
    id text PRIMARY KEY DEFAULT 'S-' || nextval('submission_number'),
    business_id text REFERENCES business, business_name text, business_kind text,
    broker_company text, broker_contact text, broker_email text,
    subject text, received_at timestamptz NOT NULL,
    start_date date, insured_value numeric,
    settled_value numeric, settled_buildings jsonb,          -- set only by a person
    waived jsonb NOT NULL DEFAULT '[]',                      -- missing items a person chose to go on without
    linked_to text REFERENCES submission,                    -- another open submission for the same business
    broker_settled boolean NOT NULL DEFAULT false,           -- true once a person has dealt with that
    version int NOT NULL DEFAULT 1,
    revision int NOT NULL DEFAULT 0,                         -- goes up with every answer or correction, so advice on old facts is dropped
    status text NOT NULL DEFAULT 'working',                  -- working, stopped, waiting, ready, referred, decided, closed, failed
    step text NOT NULL DEFAULT 'intake',                     -- the next agent to run
    stop text,                                               -- why it is stopped: broker, duplicate, value, missing
    level int,                                               -- who should decide: 1 underwriter, 2 senior, 3 chief
    error text, lease timestamptz, created_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS file (
    id serial PRIMARY KEY, submission_id text NOT NULL REFERENCES submission, version int NOT NULL,
    name text NOT NULL, kind text, inside text, data bytea,
    message_id text UNIQUE,                                  -- emails only: the same email twice is stored once
    set_aside text,                                          -- the reason, if a person must look at it
    read_at timestamptz);

CREATE TABLE IF NOT EXISTS page (
    id serial PRIMARY KEY, file_id int NOT NULL REFERENCES file, number int NOT NULL, title text NOT NULL,
    form text NOT NULL,                                      -- image, table or text
    label text, why text, image bytea, width int, height int, content jsonb NOT NULL DEFAULT '{}');

CREATE TABLE IF NOT EXISTS fact (
    id serial PRIMARY KEY, submission_id text NOT NULL REFERENCES submission, version int NOT NULL,
    field text NOT NULL, building text NOT NULL DEFAULT '', value text NOT NULL,
    page_id int REFERENCES page, place text, quote text, box jsonb,
    confidence text, matched text,                           -- matched: text, image or missing
    data jsonb, entered_by text, note text,
    replaced_by text, created_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS finding (
    id serial PRIMARY KEY, submission_id text NOT NULL REFERENCES submission, version int NOT NULL,
    kind text NOT NULL, title text NOT NULL, detail text NOT NULL DEFAULT '', explanation text,
    blocks boolean NOT NULL DEFAULT false, rule text, item text, fact_ids jsonb NOT NULL DEFAULT '[]', found_by text NOT NULL);

CREATE TABLE IF NOT EXISTS advice (
    id serial PRIMARY KEY, submission_id text NOT NULL REFERENCES submission, version int NOT NULL,
    outcome text NOT NULL, level int NOT NULL, value_level int NOT NULL, insured_value numeric,
    headline text, reasons jsonb NOT NULL, doubts jsonb NOT NULL, rules jsonb NOT NULL, model text,
    created_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS message (
    id serial PRIMARY KEY, submission_id text NOT NULL REFERENCES submission, version int NOT NULL,
    subject text NOT NULL, body text NOT NULL, status text NOT NULL DEFAULT 'draft',
    approved_by text, approved_at timestamptz);

CREATE TABLE IF NOT EXISTS decision (
    id serial PRIMARY KEY, submission_id text NOT NULL REFERENCES submission, advice_id int REFERENCES advice,
    person text NOT NULL, role text NOT NULL, action text NOT NULL, reason text NOT NULL,
    recommended text NOT NULL, insured_value numeric, at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS event (
    id serial PRIMARY KEY, submission_id text NOT NULL REFERENCES submission, at timestamptz NOT NULL DEFAULT now(),
    who text NOT NULL,                                       -- Agent, Code or Person
    actor text NOT NULL, received text NOT NULL DEFAULT '', did text NOT NULL, passed_on text NOT NULL DEFAULT '',
    data jsonb NOT NULL DEFAULT '{}');

-- The stand-in for Tarnfield's policy system. The app reaches it only through policy_system.py.
CREATE TABLE IF NOT EXISTS policy_record (
    id text PRIMARY KEY DEFAULT 'P-' || nextval('policy_record_number'),
    business_name text NOT NULL, tax_id text, address text, broker text, start_date date,
    status text NOT NULL, decision text, note text, decided_by text, submission_ref text,
    created_at timestamptz NOT NULL DEFAULT now());

CREATE INDEX IF NOT EXISTS fact_submission ON fact (submission_id);
CREATE INDEX IF NOT EXISTS event_submission ON event (submission_id);
CREATE INDEX IF NOT EXISTS page_file ON page (file_id);

-- The audit trail can be added to, never changed.
CREATE OR REPLACE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS
$$ BEGIN RAISE EXCEPTION 'The % table is a permanent record and cannot be changed', TG_TABLE_NAME; END $$;
CREATE OR REPLACE TRIGGER decision_is_permanent BEFORE UPDATE OR DELETE ON decision FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE OR REPLACE TRIGGER event_is_permanent BEFORE UPDATE OR DELETE ON event FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- Supabase also offers a public web API over these tables. This closes it: only this app can read them.
DO $$ DECLARE t text; BEGIN
  FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tableowner = current_user LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
  END LOOP; END $$;
