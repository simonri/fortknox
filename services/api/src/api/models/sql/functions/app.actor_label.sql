CREATE FUNCTION app.actor_label() RETURNS text
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(pg_catalog.current_setting('app.actor_label', true), '') $$;
