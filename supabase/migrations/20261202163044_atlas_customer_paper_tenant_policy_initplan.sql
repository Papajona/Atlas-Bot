-- Pin the customer id setting lookup in a PostgreSQL initplan, matching
-- the optimized tenant policies already used by the other customer_paper tables.

DROP POLICY IF EXISTS customer_paper_tenant ON customer_paper.equity_snapshots;
CREATE POLICY customer_paper_tenant ON customer_paper.equity_snapshots
    FOR ALL TO atlas_customer_paper
    USING (
        customer_id =
        (NULLIF((SELECT current_setting('app.customer_id'::text, true) AS current_setting), ''::text))::bigint
    )
    WITH CHECK (
        customer_id =
        (NULLIF((SELECT current_setting('app.customer_id'::text, true) AS current_setting), ''::text))::bigint
    );

DROP POLICY IF EXISTS customer_paper_tenant ON customer_paper.workspace_preferences;
CREATE POLICY customer_paper_tenant ON customer_paper.workspace_preferences
    FOR ALL TO atlas_customer_paper
    USING (
        customer_id =
        (NULLIF((SELECT current_setting('app.customer_id'::text, true) AS current_setting), ''::text))::bigint
    )
    WITH CHECK (
        customer_id =
        (NULLIF((SELECT current_setting('app.customer_id'::text, true) AS current_setting), ''::text))::bigint
    );
