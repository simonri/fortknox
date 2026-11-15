CREATE FUNCTION app.current_company_id() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(pg_catalog.current_setting('app.company_id', true), '')::uuid $$;
