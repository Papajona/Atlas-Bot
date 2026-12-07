-- Bootstrap the isolated customer-paper schema before the additive migrations below.
-- The role remains NOLOGIN until the operator provisions its protected credential.
-- The customer-paper schema and runtime role are bootstrapped by this migration so
-- a fresh Supabase database can apply the following paper feature migrations.
-- The role is intentionally NOLOGIN here: the operator bootstrap later installs
-- a protected password, enables LOGIN, and stores the dedicated URI in Secret Manager.
DO $atlas_customer_paper_role_bootstrap$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'atlas_customer_paper') THEN
        EXECUTE 'CREATE ROLE atlas_customer_paper NOLOGIN NOINHERIT NOBYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles r
        WHERE r.rolname = 'atlas_customer_paper'
          AND NOT r.rolsuper AND NOT r.rolinherit AND NOT r.rolbypassrls
          AND NOT r.rolcreatedb AND NOT r.rolcreaterole AND NOT r.rolreplication
          AND NOT EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
          AND NOT EXISTS (
            SELECT 1
            FROM pg_auth_members m
            JOIN pg_roles member_role ON member_role.oid = m.member
            JOIN pg_roles grantor_role ON grantor_role.oid = m.grantor
            WHERE m.roleid = r.oid
              AND NOT (
                member_role.rolname = 'postgres'
                AND grantor_role.rolname = 'supabase_admin'
                AND m.admin_option
                AND (to_jsonb(m) ? 'inherit_option')
                AND COALESCE((to_jsonb(m)->>'inherit_option')::boolean, false) = false
                AND (to_jsonb(m) ? 'set_option')
                AND COALESCE((to_jsonb(m)->>'set_option')::boolean, false) = false
              )
          )
          AND (SELECT count(*) FROM pg_auth_members m WHERE m.roleid = r.oid) <= 1
    ) THEN
        RAISE EXCEPTION 'existing atlas_customer_paper role is not the reviewed least-privilege role';
    END IF;
END
$atlas_customer_paper_role_bootstrap$;


DO $paper_role_check$
DECLARE role_name text := 'atlas_customer_paper';
BEGIN
    IF role_name IS NULL OR role_name !~ '^[A-Za-z_][A-Za-z0-9_]*$' THEN
        RAISE EXCEPTION 'invalid paper runtime role name';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_roles r
        WHERE r.rolname = role_name
          AND NOT r.rolsuper AND NOT r.rolcreaterole AND NOT r.rolcreatedb
          AND NOT r.rolreplication AND NOT r.rolinherit AND NOT r.rolbypassrls
          AND NOT EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
          AND NOT EXISTS (
            SELECT 1
            FROM pg_auth_members m
            JOIN pg_roles member_role ON member_role.oid = m.member
            JOIN pg_roles grantor_role ON grantor_role.oid = m.grantor
            WHERE m.roleid = r.oid
              AND NOT (
                member_role.rolname = 'postgres'
                AND grantor_role.rolname IN ('supabase_admin', 'cloudsqladmin')
                AND m.admin_option
                AND (to_jsonb(m) ? 'inherit_option')
                AND COALESCE((to_jsonb(m)->>'inherit_option')::boolean, false) = false
                AND (to_jsonb(m) ? 'set_option')
                AND COALESCE((to_jsonb(m)->>'set_option')::boolean, false) = false
              )
          )
          AND (SELECT count(*) FROM pg_auth_members m WHERE m.roleid = r.oid) <= 1
    ) THEN
        RAISE EXCEPTION 'paper runtime role does not have the required least-privilege attributes';
    END IF;
END
$paper_role_check$;

CREATE SCHEMA IF NOT EXISTS customer_paper AUTHORIZATION CURRENT_USER;
REVOKE ALL ON SCHEMA customer_paper FROM PUBLIC;

CREATE TABLE IF NOT EXISTS customer_paper.accounts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    currency varchar(12) NOT NULL CHECK (currency = upper(currency) AND currency ~ '^[A-Z0-9]{2,12}$'),
    account_code varchar(40) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_customer_paper_account_code CHECK (
        account_code = upper(account_code) AND account_code IN
        ('PAPER_CASH', 'PAPER_EQUITY', 'PAPER_POSITION', 'PAPER_FEES', 'PAPER_PNL', 'PAPER_CLEARING')
    ),
    UNIQUE (customer_id, currency, account_code),
    UNIQUE (id, customer_id, currency)
);

-- Upgrade the original three-table ledger layout if this script is run again
-- over a previously provisioned disposable paper database.
ALTER TABLE customer_paper.accounts
    ADD COLUMN IF NOT EXISTS account_code varchar(40) NOT NULL DEFAULT 'PAPER_CASH';
ALTER TABLE customer_paper.accounts DROP CONSTRAINT IF EXISTS accounts_customer_id_currency_key;
-- The table declaration creates this equivalent unique constraint on fresh installs.
-- Keep the explicitly named unique index as the single enforcement structure on both
-- fresh and previously provisioned databases; the account identity FKs use a different key.
ALTER TABLE customer_paper.accounts DROP CONSTRAINT IF EXISTS accounts_customer_id_currency_account_code_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_customer_paper_account_code
    ON customer_paper.accounts (customer_id, currency, account_code);
DO $paper_account_code_check$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname='ck_customer_paper_account_code'
          AND conrelid='customer_paper.accounts'::regclass
    ) THEN
        ALTER TABLE customer_paper.accounts
            ADD CONSTRAINT ck_customer_paper_account_code CHECK (
                account_code = upper(account_code) AND account_code IN
                ('PAPER_CASH', 'PAPER_EQUITY', 'PAPER_POSITION', 'PAPER_FEES', 'PAPER_PNL', 'PAPER_CLEARING')
            );
    END IF;
END
$paper_account_code_check$;

CREATE TABLE IF NOT EXISTS customer_paper.journals (
    id uuid PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    idempotency_key varchar(180) NOT NULL,
    event_type varchar(40) NOT NULL,
    reference varchar(180) NOT NULL DEFAULT '',
    metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (customer_id, idempotency_key),
    UNIQUE (id, customer_id)
);

CREATE TABLE IF NOT EXISTS customer_paper.journal_lines (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    journal_id uuid NOT NULL,
    account_id bigint NOT NULL,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    currency varchar(12) NOT NULL CHECK (currency = upper(currency) AND currency ~ '^[A-Z0-9]{2,12}$'),
    signed_amount numeric(38,18) NOT NULL CHECK (signed_amount <> 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (journal_id, customer_id)
        REFERENCES customer_paper.journals (id, customer_id),
    FOREIGN KEY (account_id, customer_id, currency)
        REFERENCES customer_paper.accounts (id, customer_id, currency),
    UNIQUE (journal_id, account_id)
);

-- Idempotently replace the original journal event check with the full known set.
ALTER TABLE customer_paper.journals DROP CONSTRAINT IF EXISTS journals_event_type_check;
ALTER TABLE customer_paper.journals DROP CONSTRAINT IF EXISTS ck_customer_paper_journal_event_type;
ALTER TABLE customer_paper.journals
    ADD CONSTRAINT ck_customer_paper_journal_event_type
    CHECK (event_type IN ('PAPER_SEED', 'SIMULATED_FILL', 'SIMULATED_FEE',
        'SIMULATED_FUNDING', 'SIMULATED_REALIZED_PNL', 'REVERSAL', 'RESET'));

CREATE TABLE IF NOT EXISTS customer_paper.orders (
    id uuid PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    client_order_id varchar(180) NOT NULL,
    venue varchar(40) NOT NULL CHECK (venue = lower(venue) AND venue ~ '^[a-z0-9_-]{1,40}$'),
    market_type varchar(16) NOT NULL CHECK (market_type = 'spot'),
    symbol varchar(80) NOT NULL CHECK (symbol = upper(symbol) AND symbol ~ '^[A-Z0-9][A-Z0-9/_:.-]{0,79}$'),
    side varchar(8) NOT NULL CHECK (side IN ('BUY','SELL')),
    order_type varchar(12) NOT NULL CHECK (order_type IN ('MARKET','LIMIT')),
    quantity numeric(38,18) NOT NULL CHECK (quantity > 0),
    limit_price numeric(38,18),
    currency varchar(12) NOT NULL CHECK (currency = upper(currency) AND currency ~ '^[A-Z0-9]{2,12}$'),
    payload_sha256 varchar(64) NOT NULL CHECK (payload_sha256 ~ '^[a-f0-9]{64}$'),
    metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((order_type='LIMIT' AND limit_price IS NOT NULL AND limit_price > 0)
        OR (order_type='MARKET' AND limit_price IS NULL)),
    UNIQUE (customer_id, client_order_id),
    UNIQUE (id, customer_id)
);

CREATE TABLE IF NOT EXISTS customer_paper.fills (
    id uuid PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    order_id uuid NOT NULL,
    idempotency_key varchar(150) NOT NULL,
    bar_key varchar(180) NOT NULL,
    venue varchar(40) NOT NULL CHECK (venue = lower(venue) AND venue ~ '^[a-z0-9_-]{1,40}$'),
    market_type varchar(16) NOT NULL CHECK (market_type = 'spot'),
    symbol varchar(80) NOT NULL CHECK (symbol = upper(symbol) AND symbol ~ '^[A-Z0-9][A-Z0-9/_:.-]{0,79}$'),
    side varchar(8) NOT NULL CHECK (side IN ('BUY','SELL')),
    quantity numeric(38,18) NOT NULL CHECK (quantity > 0),
    price numeric(38,18) NOT NULL CHECK (price > 0),
    fee_amount numeric(38,18) NOT NULL DEFAULT 0 CHECK (fee_amount >= 0),
    currency varchar(12) NOT NULL CHECK (currency = upper(currency) AND currency ~ '^[A-Z0-9]{2,12}$'),
    realized_pnl numeric(38,18) NOT NULL DEFAULT 0,
    cash_delta numeric(38,18) NOT NULL,
    position_delta numeric(38,18) NOT NULL,
    pnl_delta numeric(38,18) NOT NULL DEFAULT 0,
    quantity_before numeric(38,18) NOT NULL DEFAULT 0 CHECK (quantity_before >= 0),
    average_entry_before numeric(38,18) NOT NULL DEFAULT 0 CHECK (average_entry_before >= 0),
    cost_basis_before numeric(38,18) NOT NULL DEFAULT 0 CHECK (cost_basis_before >= 0),
    quantity_after numeric(38,18) NOT NULL CHECK (quantity_after >= 0),
    average_entry_after numeric(38,18) NOT NULL CHECK (average_entry_after >= 0),
    cost_basis_after numeric(38,18) NOT NULL CHECK (cost_basis_after >= 0),
    realized_pnl_before numeric(38,18) NOT NULL DEFAULT 0,
    realized_pnl_after numeric(38,18) NOT NULL,
    payload_sha256 varchar(64) NOT NULL CHECK (payload_sha256 ~ '^[a-f0-9]{64}$'),
    metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (order_id, customer_id) REFERENCES customer_paper.orders(id, customer_id),
    UNIQUE (customer_id, idempotency_key),
    UNIQUE (customer_id, order_id, bar_key),
    UNIQUE (id, customer_id)
);

CREATE TABLE IF NOT EXISTS customer_paper.order_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    order_id uuid NOT NULL,
    event_key varchar(180) NOT NULL,
    event_type varchar(24) NOT NULL CHECK (
        event_type IN ('SUBMITTED','PARTIALLY_FILLED','FILLED','CANCELLED','EXPIRED','REJECTED')
    ),
    filled_quantity numeric(38,18) NOT NULL DEFAULT 0 CHECK (filled_quantity >= 0),
    metadata_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (order_id, customer_id) REFERENCES customer_paper.orders(id, customer_id),
    UNIQUE (customer_id, event_key)
);

CREATE TABLE IF NOT EXISTS customer_paper.position_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    venue varchar(40) NOT NULL CHECK (venue = lower(venue) AND venue ~ '^[a-z0-9_-]{1,40}$'),
    market_type varchar(16) NOT NULL CHECK (market_type = 'spot'),
    symbol varchar(80) NOT NULL CHECK (symbol = upper(symbol) AND symbol ~ '^[A-Z0-9][A-Z0-9/_:.-]{0,79}$'),
    fill_id uuid NOT NULL,
    reversal_of_fill_id uuid,
    event_type varchar(12) NOT NULL CHECK (event_type IN ('FILL','REVERSAL')),
    idempotency_key varchar(180) NOT NULL,
    signed_quantity numeric(38,18) NOT NULL CHECK (signed_quantity <> 0),
    fill_price numeric(38,18) NOT NULL CHECK (fill_price > 0),
    quantity_before numeric(38,18) NOT NULL DEFAULT 0 CHECK (quantity_before >= 0),
    average_entry_before numeric(38,18) NOT NULL DEFAULT 0 CHECK (average_entry_before >= 0),
    cost_basis_before numeric(38,18) NOT NULL DEFAULT 0 CHECK (cost_basis_before >= 0),
    quantity_after numeric(38,18) NOT NULL CHECK (quantity_after >= 0),
    average_entry_after numeric(38,18) NOT NULL CHECK (average_entry_after >= 0),
    cost_basis_after numeric(38,18) NOT NULL CHECK (cost_basis_after >= 0),
    realized_pnl_delta numeric(38,18) NOT NULL DEFAULT 0,
    realized_pnl_after numeric(38,18) NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (fill_id, customer_id) REFERENCES customer_paper.fills(id, customer_id),
    FOREIGN KEY (reversal_of_fill_id, customer_id) REFERENCES customer_paper.fills(id, customer_id),
    CHECK ((event_type='FILL' AND reversal_of_fill_id IS NULL)
        OR (event_type='REVERSAL' AND reversal_of_fill_id IS NOT NULL)),
    UNIQUE (customer_id, idempotency_key),
    UNIQUE (customer_id, reversal_of_fill_id)
);

-- Customer equity samples are recorded only when the paper portfolio can be
-- valued from cash with no open positions. Unknown/unmarked positions produce no sample.
CREATE TABLE IF NOT EXISTS customer_paper.equity_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    bucket_at timestamptz NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    equity numeric(38,18) NOT NULL CHECK (equity >= 0),
    cash_equity numeric(38,18),
    currency varchar(12) NOT NULL CHECK (currency = 'USDT'),
    valuation_source varchar(40) NOT NULL CHECK (valuation_source = 'PAPER_LEDGER_CASH_ONLY'),
    UNIQUE (customer_id, bucket_at)
);
CREATE INDEX IF NOT EXISTS ix_customer_paper_equity_customer_observed
    ON customer_paper.equity_snapshots (customer_id, observed_at);

-- These are display-only values. Execution, risk, funding and security policies
-- are deliberately excluded from this customer preference record.
CREATE TABLE IF NOT EXISTS customer_paper.workspace_preferences (
    customer_id bigint PRIMARY KEY CHECK (customer_id > 0),
    reduce_motion boolean NOT NULL DEFAULT false,
    compact_markets boolean NOT NULL DEFAULT false,
    touch_feedback boolean NOT NULL DEFAULT true,
    mobile_default_timeframe_days integer NOT NULL DEFAULT 30
        CHECK (mobile_default_timeframe_days IN (7, 30)),
    mobile_chart_crosshair_enabled boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Auth identities used by the paper-only staging service are deliberately
-- isolated from public.customer_profiles. Start above every customer_id already
-- present in this paper ledger, so old test tenants can never collide.
DO $atlas_paper_identity_range$
DECLARE
    existing_max bigint;
BEGIN
    -- This is a creation-time collision guard, not a steady-state constraint:
    -- once the identity table exists, its allocated IDs may legitimately have
    -- paper accounts above this boundary on a later idempotent provision run.
    IF to_regclass('customer_paper.identities') IS NULL THEN
        -- Every customer-owned table must participate in collision detection.
        -- Orders are intentionally checked independently of accounts: legacy or
        -- partially repaired tenants may still have order rows without an account row.
        SELECT GREATEST(
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.accounts), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.journals), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.journal_lines), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.orders), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.fills), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.order_events), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.position_events), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.equity_snapshots), 0),
            COALESCE((SELECT MAX(customer_id) FROM customer_paper.workspace_preferences), 0)
        )
          INTO existing_max;
        IF existing_max >= 8100000000000000000 THEN
            RAISE EXCEPTION
                'paper identity ID range is not above existing customer IDs; refusing to create identity mapping table';
        END IF;
    END IF;
END
$atlas_paper_identity_range$;

CREATE TABLE IF NOT EXISTS customer_paper.identities (
    customer_id bigint GENERATED ALWAYS AS IDENTITY
        (START WITH 8100000000000000000 INCREMENT BY 1) PRIMARY KEY,
    auth_user_id uuid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Keep the next Auth-backed paper tenant ID above every existing tenant, even
-- when identities was created by an earlier operator run. This repairs a stale
-- sequence before any newly confirmed user can receive a numeric paper ID.
DO $atlas_paper_identity_sequence_sync$
DECLARE
    legacy_tenant_max bigint;
    identity_max bigint;
    sequence_high_water bigint;
    next_customer_id bigint;
    relation_row record;
    tenant_table_name text;
    caller_is_superuser boolean := false;
    forced_tables text[] := ARRAY[]::text[];
BEGIN
    -- Serialize identity allocation and freeze tenant-ID writes while the maximum
    -- is calculated. SHARE blocks DML but keeps ordinary readers available.
    LOCK TABLE customer_paper.identities IN ACCESS EXCLUSIVE MODE;
    LOCK TABLE customer_paper.accounts,
               customer_paper.equity_snapshots,
               customer_paper.fills,
               customer_paper.journal_lines,
               customer_paper.journals,
               customer_paper.order_events,
               customer_paper.orders,
               customer_paper.position_events,
               customer_paper.workspace_preferences
        IN SHARE MODE;

    SELECT rolsuper
      INTO caller_is_superuser
      FROM pg_roles
     WHERE rolname = current_user;

    -- FORCE ROW LEVEL SECURITY also filters a table's non-BYPASSRLS owner.
    -- Temporarily remove FORCE (not ENABLE) so the owner can see every tenant
    -- row for collision repair. Locks above keep these relations stable until
    -- the original FORCE state is restored in this same transaction.
    FOR relation_row IN
        SELECT expected.table_name,
               c.oid AS relation_oid,
               c.relforcerowsecurity,
               pg_get_userbyid(c.relowner) AS table_owner
          FROM unnest(ARRAY[
              'accounts', 'equity_snapshots', 'fills', 'identities',
              'journal_lines', 'journals', 'order_events', 'orders',
              'position_events', 'workspace_preferences'
          ]::text[]) AS expected(table_name)
          LEFT JOIN pg_namespace n ON n.nspname = 'customer_paper'
          LEFT JOIN pg_class c
            ON c.relnamespace = n.oid
           AND c.relname = expected.table_name
           AND c.relkind IN ('r', 'p')
         ORDER BY expected.table_name
    LOOP
        IF relation_row.relation_oid IS NULL THEN
            RAISE EXCEPTION
                'customer_paper.% is missing; refusing incomplete identity sequence repair',
                relation_row.table_name;
        END IF;
        IF relation_row.table_owner <> current_user
           AND NOT COALESCE(caller_is_superuser, false) THEN
            RAISE EXCEPTION
                'identity sequence repair must run as owner of customer_paper.% (current role: %); refusing an RLS-filtered tenant scan',
                relation_row.table_name, current_user;
        END IF;
        IF relation_row.relforcerowsecurity THEN
            EXECUTE format(
                'ALTER TABLE customer_paper.%I NO FORCE ROW LEVEL SECURITY',
                relation_row.table_name
            );
            forced_tables := array_append(forced_tables, relation_row.table_name);
        END IF;
    END LOOP;

    SELECT GREATEST(
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.accounts), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.journals), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.journal_lines), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.orders), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.fills), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.order_events), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.position_events), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.equity_snapshots), 0),
        COALESCE((SELECT MAX(customer_id) FROM customer_paper.workspace_preferences), 0)
    )
      INTO legacy_tenant_max;

    SELECT COALESCE(MAX(customer_id), 0)
      INTO identity_max
      FROM customer_paper.identities;

    -- Restore exactly the tables that were FORCE RLS before the scan. RLS remains
    -- ENABLED throughout; the temporary owner exemption is never committed alone.
    FOREACH tenant_table_name IN ARRAY forced_tables LOOP
        EXECUTE format(
            'ALTER TABLE customer_paper.%I FORCE ROW LEVEL SECURITY',
            tenant_table_name
        );
    END LOOP;

    SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END
      INTO sequence_high_water
      FROM customer_paper.identities_customer_id_seq;

    IF GREATEST(legacy_tenant_max, identity_max, sequence_high_water) >= 9223372036854775807 THEN
        RAISE EXCEPTION 'customer paper tenant ID space is exhausted; refusing to allocate another identity';
    END IF;

    next_customer_id := GREATEST(
        legacy_tenant_max, identity_max, sequence_high_water
    ) + 1;
    PERFORM setval(
        'customer_paper.identities_customer_id_seq'::regclass,
        next_customer_id,
        false
    );
END
$atlas_paper_identity_sequence_sync$;


-- Index the child-side columns of composite foreign keys. PostgreSQL does not
-- create these automatically, and these access paths support order/journal/fill
-- lookups and referenced-row maintenance without changing ledger semantics.
CREATE INDEX IF NOT EXISTS ix_customer_paper_fills_order_customer
    ON customer_paper.fills (order_id, customer_id);
CREATE INDEX IF NOT EXISTS ix_customer_paper_journal_lines_account_customer_currency
    ON customer_paper.journal_lines (account_id, customer_id, currency);
CREATE INDEX IF NOT EXISTS ix_customer_paper_journal_lines_journal_customer
    ON customer_paper.journal_lines (journal_id, customer_id);
CREATE INDEX IF NOT EXISTS ix_customer_paper_order_events_order_customer
    ON customer_paper.order_events (order_id, customer_id);
CREATE INDEX IF NOT EXISTS ix_customer_paper_position_events_fill_customer
    ON customer_paper.position_events (fill_id, customer_id);
CREATE INDEX IF NOT EXISTS ix_customer_paper_position_events_reversal_fill_customer
    ON customer_paper.position_events (reversal_of_fill_id, customer_id);

CREATE OR REPLACE FUNCTION customer_paper.reject_mutation()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, customer_paper
AS $paper_immutable$
BEGIN
    RAISE EXCEPTION 'customer paper ledger rows are append-only; post a compensating journal instead'
        USING ERRCODE = '55000';
END
$paper_immutable$;

-- Shared aggregate capacity is public market metadata, not a customer ledger. It has no
-- customer_id, is append-only, and prevents separate tenants from each consuming the
-- full volume of the same completed bar.
CREATE TABLE IF NOT EXISTS customer_paper.market_bar_budgets (
    bar_key varchar(64) PRIMARY KEY CHECK (bar_key ~ '^[0-9a-f]{64}$'),
    venue varchar(40) NOT NULL CHECK (venue ~ '^[a-z0-9_-]{1,40}$'),
    market_type varchar(16) NOT NULL CHECK (market_type = 'spot'),
    symbol varchar(80) NOT NULL CHECK (symbol ~ '^[A-Z0-9][A-Z0-9/_:.-]{0,79}$'),
    timeframe varchar(8) NOT NULL CHECK (timeframe IN ('1m','5m','15m','30m','1h','2h','4h','1d')),
    bar_at timestamptz NOT NULL,
    bar_data_sha256 varchar(64) NOT NULL CHECK (bar_data_sha256 ~ '^[0-9a-f]{64}$'),
    base_volume numeric(38,18) NOT NULL CHECK (base_volume >= 0),
    capacity numeric(38,18) NOT NULL CHECK (capacity >= 0 AND capacity <= base_volume),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS customer_paper.market_bar_allocations (
    allocation_id uuid PRIMARY KEY REFERENCES customer_paper.fills(id),
    bar_key varchar(64) NOT NULL REFERENCES customer_paper.market_bar_budgets(bar_key),
    allocated_quantity numeric(38,18) NOT NULL CHECK (allocated_quantity > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (bar_key, allocation_id)
);

CREATE OR REPLACE FUNCTION customer_paper.assert_market_bar_capacity()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, customer_paper
AS $paper_bar_capacity$
DECLARE
    maximum_capacity numeric(38,18);
    already_allocated numeric(38,18);
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('paper-market-bar:' || NEW.bar_key, 0));
    SELECT capacity INTO maximum_capacity
      FROM customer_paper.market_bar_budgets WHERE bar_key = NEW.bar_key;
    IF maximum_capacity IS NULL THEN
        RAISE EXCEPTION 'paper fill allocation has no verified market-bar budget'
            USING ERRCODE = '23503';
    END IF;
    SELECT COALESCE(SUM(allocated_quantity), 0) INTO already_allocated
      FROM customer_paper.market_bar_allocations WHERE bar_key = NEW.bar_key;
    IF already_allocated + NEW.allocated_quantity > maximum_capacity THEN
        RAISE EXCEPTION 'aggregate paper fill allocations exceed completed-bar capacity'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$paper_bar_capacity$;

DROP TRIGGER IF EXISTS trg_customer_paper_market_bar_allocations_capacity
    ON customer_paper.market_bar_allocations;
CREATE TRIGGER trg_customer_paper_market_bar_allocations_capacity
BEFORE INSERT ON customer_paper.market_bar_allocations
FOR EACH ROW EXECUTE FUNCTION customer_paper.assert_market_bar_capacity();

-- A SECURITY DEFINER probe makes the three critical guard triggers checkable by the
-- restricted runtime role without granting it direct access to PostgreSQL catalogs.
-- The function is read-only, takes no input, and returns only a boolean.
CREATE OR REPLACE FUNCTION customer_paper.verify_market_bar_capacity_guards()
RETURNS boolean
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog
AS $paper_bar_guard_check$
    SELECT count(*) = 3
    FROM pg_catalog.pg_trigger t
    JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'customer_paper'
      AND NOT t.tgisinternal
      AND t.tgenabled IN ('O', 'A')
      AND (
          (c.relname = 'market_bar_budgets'
              AND t.tgname = 'trg_customer_paper_market_bar_budgets_immutable')
          OR (c.relname = 'market_bar_allocations'
              AND t.tgname = 'trg_customer_paper_market_bar_allocations_immutable')
          OR (c.relname = 'market_bar_allocations'
              AND t.tgname = 'trg_customer_paper_market_bar_allocations_capacity')
      );
$paper_bar_guard_check$;
REVOKE ALL ON FUNCTION customer_paper.verify_market_bar_capacity_guards() FROM PUBLIC;

CREATE OR REPLACE FUNCTION customer_paper.assert_balanced_journal()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, customer_paper
AS $paper_balance$
DECLARE
    target_id uuid;
    event_name text;
    line_count bigint;
    currency_count bigint;
    total_amount numeric(38,18);
    cash_count bigint;
    equity_count bigint;
    cash_amount numeric(38,18);
    equity_amount numeric(38,18);
BEGIN
    IF TG_TABLE_NAME = 'journals' THEN
        target_id := NEW.id;
    ELSE
        target_id := NEW.journal_id;
    END IF;
    SELECT event_type INTO event_name
      FROM customer_paper.journals
     WHERE id = target_id;
    SELECT count(*), count(DISTINCT l.currency), coalesce(sum(l.signed_amount), 0),
           count(*) FILTER (WHERE a.account_code = 'PAPER_CASH'),
           count(*) FILTER (WHERE a.account_code = 'PAPER_EQUITY'),
           coalesce(sum(l.signed_amount) FILTER (WHERE a.account_code = 'PAPER_CASH'), 0),
           coalesce(sum(l.signed_amount) FILTER (WHERE a.account_code = 'PAPER_EQUITY'), 0)
      INTO line_count, currency_count, total_amount, cash_count, equity_count, cash_amount, equity_amount
      FROM customer_paper.journal_lines l
      JOIN customer_paper.accounts a
        ON a.id = l.account_id AND a.customer_id = l.customer_id AND a.currency = l.currency
     WHERE l.journal_id = target_id;
    IF line_count < 2 OR currency_count <> 1 OR total_amount <> 0 THEN
        RAISE EXCEPTION 'customer paper journal must contain at least two same-currency lines summing exactly to zero'
            USING ERRCODE = '23514';
    END IF;
    IF event_name = 'PAPER_SEED' AND (
        line_count <> 2 OR cash_count <> 1 OR equity_count <> 1
        OR cash_amount <= 0 OR equity_amount <> -cash_amount
    ) THEN
        RAISE EXCEPTION 'PAPER_SEED must add positive PAPER_CASH balanced by equal negative PAPER_EQUITY'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$paper_balance$;

CREATE OR REPLACE FUNCTION customer_paper.assert_order_event_state()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, customer_paper
AS $paper_event_state$
DECLARE
    previous_event text;
    previous_filled numeric(38,18);
    actual_filled numeric(38,18);
    maximum_quantity numeric(38,18);
BEGIN
    SELECT event_type, filled_quantity INTO previous_event, previous_filled
    FROM customer_paper.order_events
    WHERE customer_id = NEW.customer_id AND order_id = NEW.order_id
      AND id <> NEW.id
    ORDER BY id DESC LIMIT 1;
    SELECT quantity INTO maximum_quantity
    FROM customer_paper.orders WHERE id = NEW.order_id AND customer_id = NEW.customer_id;
    SELECT COALESCE(SUM(quantity), 0) INTO actual_filled
    FROM customer_paper.fills
    WHERE customer_id = NEW.customer_id AND order_id = NEW.order_id;

    IF NEW.filled_quantity <> actual_filled THEN
        RAISE EXCEPTION 'order event filled_quantity must equal the sum of persisted fills'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.event_type = 'SUBMITTED' THEN
        IF previous_event IS NOT NULL OR NEW.filled_quantity <> 0 THEN
            RAISE EXCEPTION 'SUBMITTED must be the first order event with zero fill quantity'
                USING ERRCODE = '23514';
        END IF;
    ELSIF previous_event IS NULL OR previous_event NOT IN ('SUBMITTED','PARTIALLY_FILLED') THEN
        RAISE EXCEPTION 'order terminal state cannot be changed'
            USING ERRCODE = '23514';
    ELSIF NEW.filled_quantity < previous_filled OR NEW.filled_quantity > maximum_quantity THEN
        RAISE EXCEPTION 'order filled quantity must be monotonic and bounded by order quantity'
            USING ERRCODE = '23514';
    ELSIF NEW.event_type IN ('PARTIALLY_FILLED','FILLED') AND NEW.filled_quantity <= 0 THEN
        RAISE EXCEPTION 'filled event requires positive cumulative quantity'
            USING ERRCODE = '23514';
    ELSIF NEW.event_type = 'PARTIALLY_FILLED' AND NEW.filled_quantity >= maximum_quantity THEN
        RAISE EXCEPTION 'PARTIALLY_FILLED must leave a positive quantity open'
            USING ERRCODE = '23514';
    ELSIF NEW.event_type = 'FILLED' AND NEW.filled_quantity <> maximum_quantity THEN
        RAISE EXCEPTION 'FILLED requires the full ordered quantity'
            USING ERRCODE = '23514';
    ELSIF NEW.event_type IN ('CANCELLED','EXPIRED','REJECTED') AND NEW.filled_quantity <> previous_filled THEN
        RAISE EXCEPTION 'terminal order event cannot change cumulative fills'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$paper_event_state$;

-- Deferrable because SUBMITTED and its corresponding order row are inserted in one transaction.
DROP TRIGGER IF EXISTS trg_customer_paper_balance_journal ON customer_paper.journals;
CREATE CONSTRAINT TRIGGER trg_customer_paper_balance_journal
AFTER INSERT ON customer_paper.journals
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION customer_paper.assert_balanced_journal();
DROP TRIGGER IF EXISTS trg_customer_paper_balance_lines ON customer_paper.journal_lines;
CREATE CONSTRAINT TRIGGER trg_customer_paper_balance_lines
AFTER INSERT ON customer_paper.journal_lines
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION customer_paper.assert_balanced_journal();

DROP TRIGGER IF EXISTS trg_customer_paper_order_state_guard ON customer_paper.order_events;
CREATE TRIGGER trg_customer_paper_order_state_guard
BEFORE INSERT ON customer_paper.order_events
FOR EACH ROW EXECUTE FUNCTION customer_paper.assert_order_event_state();

-- The original three-table schema used "lines" rather than "journal_lines".
-- Remove that legacy trigger name before creating the normalized customer-table set.
DROP TRIGGER IF EXISTS trg_customer_paper_lines_immutable ON customer_paper.journal_lines;

DO $paper_immutable_triggers$
DECLARE table_name text;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'accounts','journals','journal_lines','orders','order_events','fills','position_events','equity_snapshots','identities','market_bar_budgets','market_bar_allocations'
    ] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS trg_customer_paper_%I_immutable ON customer_paper.%I', table_name, table_name);
        EXECUTE format('CREATE TRIGGER trg_customer_paper_%I_immutable BEFORE UPDATE OR DELETE ON customer_paper.%I FOR EACH ROW EXECUTE FUNCTION customer_paper.reject_mutation()', table_name, table_name);
    END LOOP;
END
$paper_immutable_triggers$;

ALTER TABLE customer_paper.accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.accounts FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.journals ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.journals FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.journal_lines ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.journal_lines FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.orders FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.order_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.order_events FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.fills ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.fills FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.position_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.position_events FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.equity_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.equity_snapshots FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.workspace_preferences ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.workspace_preferences FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.identities ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.identities FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.market_bar_budgets ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.market_bar_budgets FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.market_bar_allocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.market_bar_allocations FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON SCHEMA customer_paper FROM PUBLIC;
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA customer_paper FROM PUBLIC;
REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA customer_paper FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM PUBLIC;
DO $paper_grants$
DECLARE
    role_name text := 'atlas_customer_paper';
    policy_table text;
    restricted_role text;
    relation_row record;
    schema_owner text;
BEGIN
    SELECT pg_get_userbyid(nspowner)
      INTO schema_owner
      FROM pg_namespace
     WHERE nspname = 'customer_paper';
    IF schema_owner IS NULL THEN
        RAISE EXCEPTION 'customer_paper schema owner is missing; refusing ACL provisioning';
    END IF;

    -- Per-schema defaults cannot revoke globally inherited defaults. Block this
    -- migration if the schema owner would re-grant paper access to future objects.
    IF EXISTS (
        SELECT 1
          FROM pg_default_acl d
          CROSS JOIN LATERAL aclexplode(d.defaclacl) acl
         WHERE d.defaclrole = (SELECT oid FROM pg_roles WHERE rolname = schema_owner)
           AND d.defaclnamespace = 0
           AND d.defaclobjtype IN ('r', 'S', 'f')
           AND (
                acl.grantee = 0
                OR acl.grantee IN (
                    SELECT oid FROM pg_roles
                     WHERE rolname IN ('anon','authenticated','service_role','atlas_paper_reader')
                )
           )
    ) THEN
        RAISE EXCEPTION 'schema owner has global default ACLs for paper-restricted roles; remove those defaults safely before applying paper migration';
    END IF;

    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM PUBLIC', schema_owner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM PUBLIC', schema_owner);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM PUBLIC', schema_owner);
    -- Supabase API/service identities and the separate primary reader must never
    -- retain access to the isolated customer-paper schema, including old objects.
    FOREACH restricted_role IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = restricted_role) THEN
            EXECUTE format('REVOKE ALL ON SCHEMA customer_paper FROM %I', restricted_role);
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA customer_paper FROM %I', restricted_role);
            EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA customer_paper FROM %I', restricted_role);
            EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA customer_paper FROM %I', restricted_role);
            -- Strip schema-scoped future-object grants as well as existing ACLs.
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM %I', schema_owner, restricted_role);
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM %I', schema_owner, restricted_role);
            EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM %I', schema_owner, restricted_role);
            FOR relation_row IN
                SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name,
                       string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum) AS column_names
                  FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                  JOIN pg_attribute a ON a.attrelid = c.oid
                 WHERE n.nspname = 'customer_paper'
                   AND c.relkind IN ('r', 'p', 'v', 'f')
                   AND a.attnum > 0
                   AND NOT a.attisdropped
                 GROUP BY n.nspname, c.relname
            LOOP
                EXECUTE format(
                    'REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM %I',
                    relation_row.column_names,
                    relation_row.qualified_name,
                    restricted_role
                );
            END LOOP;
        END IF;
    END LOOP;
    -- Remove any stale grants from previous/manual provisioning before re-applying the least-privilege contract.
    EXECUTE format('REVOKE ALL ON SCHEMA customer_paper FROM %I', role_name);
    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA customer_paper FROM %I', role_name);
    EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA customer_paper FROM %I', role_name);
    EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA customer_paper FROM %I', role_name);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON TABLES FROM %I', schema_owner, role_name);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON SEQUENCES FROM %I', schema_owner, role_name);
    EXECUTE format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA customer_paper REVOKE ALL ON FUNCTIONS FROM %I', schema_owner, role_name);
    -- Clear any old public-schema table/column grants from the activated login too.
    EXECUTE format('REVOKE ALL ON SCHEMA public FROM %I', role_name);
    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', role_name);
    EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', role_name);
    EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM %I', role_name);
    FOR relation_row IN
        SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name,
               string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum) AS column_names
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_attribute a ON a.attrelid = c.oid
         WHERE n.nspname = 'public'
           AND c.relkind IN ('r', 'p', 'v', 'f')
           AND a.attnum > 0
           AND NOT a.attisdropped
         GROUP BY n.nspname, c.relname
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM %I',
            relation_row.column_names,
            relation_row.qualified_name,
            role_name
        );
    END LOOP;
    -- Remove stale column-only grants in customer_paper before re-applying the runtime allowlist.
    FOR relation_row IN
        SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name,
               string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum) AS column_names
          FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
          JOIN pg_attribute a ON a.attrelid = c.oid
         WHERE n.nspname = 'customer_paper'
           AND c.relkind IN ('r', 'p', 'v', 'f')
           AND a.attnum > 0
           AND NOT a.attisdropped
         GROUP BY n.nspname, c.relname
    LOOP
        EXECUTE format(
            'REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM %I',
            relation_row.column_names,
            relation_row.qualified_name,
            role_name
        );
    END LOOP;
    EXECUTE format('GRANT USAGE ON SCHEMA customer_paper TO %I', role_name);
    FOREACH policy_table IN ARRAY ARRAY[
        'accounts','journals','journal_lines','orders','order_events','fills','position_events',
        'equity_snapshots','workspace_preferences'
    ] LOOP
        IF policy_table = 'workspace_preferences' THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE ON customer_paper.%I TO %I', policy_table, role_name);
        ELSE
            EXECUTE format('GRANT SELECT, INSERT ON customer_paper.%I TO %I', policy_table, role_name);
        END IF;
        EXECUTE format('DROP POLICY IF EXISTS customer_paper_tenant ON customer_paper.%I', policy_table);
        EXECUTE format(
            'CREATE POLICY customer_paper_tenant ON customer_paper.%I FOR ALL TO %I USING (customer_id = (NULLIF((SELECT current_setting(''app.customer_id''::text, true) AS current_setting), ''''::text))::bigint) WITH CHECK (customer_id = (NULLIF((SELECT current_setting(''app.customer_id''::text, true) AS current_setting), ''''::text))::bigint)',
            policy_table, role_name
        );
    END LOOP;
    -- Paper Auth identity mappings are scoped by the signed Auth UUID, not by a
    -- caller-selected numeric customer id. The service sets app.auth_user_id from
    -- verified JWT sub inside each transaction before reading or creating a mapping.
    EXECUTE format('GRANT SELECT, INSERT ON customer_paper.identities TO %I', role_name);
    EXECUTE 'DROP POLICY IF EXISTS customer_paper_identity_owner ON customer_paper.identities';
    EXECUTE format(
        'CREATE POLICY customer_paper_identity_owner ON customer_paper.identities FOR ALL TO %I USING (auth_user_id = (NULLIF((SELECT current_setting(''app.auth_user_id''::text, true) AS current_setting), ''''::text))::uuid) WITH CHECK (auth_user_id = (NULLIF((SELECT current_setting(''app.auth_user_id''::text, true) AS current_setting), ''''::text))::uuid)',
        role_name
    );
    -- Shared public-bar metadata is not tenant financial data. The backend may read/insert
    -- budget rows, but never update/delete them or own the table.
    EXECUTE format('GRANT SELECT, INSERT ON customer_paper.market_bar_budgets TO %I', role_name);
    EXECUTE 'DROP POLICY IF EXISTS customer_paper_bar_budget_backend ON customer_paper.market_bar_budgets';
    EXECUTE format('CREATE POLICY customer_paper_bar_budget_backend ON customer_paper.market_bar_budgets FOR ALL TO %I USING (true) WITH CHECK (true)', role_name);
    EXECUTE format('GRANT SELECT, INSERT ON customer_paper.market_bar_allocations TO %I', role_name);
    EXECUTE 'DROP POLICY IF EXISTS customer_paper_bar_budget_backend ON customer_paper.market_bar_allocations';
    EXECUTE format('CREATE POLICY customer_paper_bar_budget_backend ON customer_paper.market_bar_allocations FOR ALL TO %I USING (true) WITH CHECK (true)', role_name);
    EXECUTE format('GRANT EXECUTE ON FUNCTION customer_paper.verify_market_bar_capacity_guards() TO %I', role_name);
    EXECUTE format('GRANT USAGE ON ALL SEQUENCES IN SCHEMA customer_paper TO %I', role_name);
END
$paper_grants$;

-- Add the paper-only customer's persisted equity observations and display preferences.
-- These tables live only in the isolated customer_paper schema. They do not alter
-- public customer, wallet, funding, withdrawal, or live-trading tables.

CREATE TABLE IF NOT EXISTS customer_paper.equity_snapshots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id bigint NOT NULL CHECK (customer_id > 0),
    bucket_at timestamptz NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now(),
    equity numeric(38,18) NOT NULL CHECK (equity >= 0),
    cash_equity numeric(38,18),
    currency varchar(12) NOT NULL CHECK (currency = 'USDT'),
    valuation_source varchar(40) NOT NULL CHECK (valuation_source = 'PAPER_LEDGER_CASH_ONLY'),
    UNIQUE (customer_id, bucket_at)
);
CREATE INDEX IF NOT EXISTS ix_customer_paper_equity_customer_observed
    ON customer_paper.equity_snapshots (customer_id, observed_at);

CREATE TABLE IF NOT EXISTS customer_paper.workspace_preferences (
    customer_id bigint PRIMARY KEY CHECK (customer_id > 0),
    reduce_motion boolean NOT NULL DEFAULT false,
    compact_markets boolean NOT NULL DEFAULT false,
    touch_feedback boolean NOT NULL DEFAULT true,
    mobile_default_timeframe_days integer NOT NULL DEFAULT 30
        CHECK (mobile_default_timeframe_days IN (7, 30)),
    mobile_chart_crosshair_enabled boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE customer_paper.equity_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.equity_snapshots FORCE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.workspace_preferences ENABLE ROW LEVEL SECURITY;
ALTER TABLE customer_paper.workspace_preferences FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE customer_paper.equity_snapshots FROM PUBLIC;
REVOKE ALL PRIVILEGES ON TABLE customer_paper.workspace_preferences FROM PUBLIC;
DO $atlas_paper_optional_acl$
DECLARE
    role_name text;
    relation_row record;
BEGIN
    FOREACH role_name IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            -- Revoke schema and pre-existing object ACLs as well as the two new tables:
            -- service_role is BYPASSRLS, so table-only revokes are not sufficient.
            EXECUTE format('REVOKE ALL PRIVILEGES ON SCHEMA customer_paper FROM %I', role_name);
            EXECUTE format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA customer_paper FROM %I', role_name);
            EXECUTE format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA customer_paper FROM %I', role_name);
            EXECUTE format('REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA customer_paper FROM %I', role_name);
            FOR relation_row IN
                SELECT format('%I.%I', n.nspname, c.relname) AS qualified_name,
                       string_agg(format('%I', a.attname), ', ' ORDER BY a.attnum) AS column_names
                  FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                  JOIN pg_attribute a ON a.attrelid = c.oid
                 WHERE n.nspname = 'customer_paper'
                   AND c.relkind IN ('r', 'p', 'v', 'f')
                   AND a.attnum > 0
                   AND NOT a.attisdropped
                 GROUP BY n.nspname, c.relname
            LOOP
                EXECUTE format(
                    'REVOKE ALL PRIVILEGES (%s) ON TABLE %s FROM %I',
                    relation_row.column_names,
                    relation_row.qualified_name,
                    role_name
                );
            END LOOP;
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE customer_paper.equity_snapshots FROM %I',
                role_name
            );
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON TABLE customer_paper.workspace_preferences FROM %I',
                role_name
            );
        END IF;
    END LOOP;
END
$atlas_paper_optional_acl$;

GRANT SELECT, INSERT ON TABLE customer_paper.equity_snapshots TO atlas_customer_paper;
GRANT SELECT, INSERT, UPDATE ON TABLE customer_paper.workspace_preferences TO atlas_customer_paper;

REVOKE ALL PRIVILEGES ON SEQUENCE customer_paper.equity_snapshots_id_seq FROM PUBLIC;
DO $atlas_paper_optional_sequence_acl$
DECLARE
    role_name text;
BEGIN
    FOREACH role_name IN ARRAY ARRAY[
        'anon', 'authenticated', 'service_role', 'atlas_paper_reader'
    ] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
            EXECUTE format(
                'REVOKE ALL PRIVILEGES ON SEQUENCE customer_paper.equity_snapshots_id_seq FROM %I',
                role_name
            );
        END IF;
    END LOOP;
END
$atlas_paper_optional_sequence_acl$;
GRANT USAGE, SELECT ON SEQUENCE customer_paper.equity_snapshots_id_seq TO atlas_customer_paper;

-- Initial policy form; the following migration pins current_setting in an initplan.
DROP POLICY IF EXISTS customer_paper_tenant ON customer_paper.equity_snapshots;
CREATE POLICY customer_paper_tenant ON customer_paper.equity_snapshots
    FOR ALL TO atlas_customer_paper
    USING (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint))
    WITH CHECK (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint));

DROP POLICY IF EXISTS customer_paper_tenant ON customer_paper.workspace_preferences;
CREATE POLICY customer_paper_tenant ON customer_paper.workspace_preferences
    FOR ALL TO atlas_customer_paper
    USING (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint))
    WITH CHECK (customer_id = (SELECT NULLIF(current_setting('app.customer_id', true), '')::bigint));

DROP TRIGGER IF EXISTS trg_customer_paper_equity_snapshots_immutable
    ON customer_paper.equity_snapshots;
CREATE TRIGGER trg_customer_paper_equity_snapshots_immutable
    BEFORE UPDATE OR DELETE ON customer_paper.equity_snapshots
    FOR EACH ROW EXECUTE FUNCTION customer_paper.reject_mutation();
