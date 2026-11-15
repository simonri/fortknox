CREATE FUNCTION app.actor_type() RETURNS text
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(pg_catalog.current_setting('app.actor_type', true), '') $$;
