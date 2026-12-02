CREATE FUNCTION public.categorization_templates_bump_version() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
DECLARE
  -- The rule's state and learning counters: changing them is not a new
  -- version. Everything else is what the rule books.
  v_state constant text[] := ARRAY[
    'version',
    'updated_at',
    'created_at',
    'user_id',
    'counterparty_aliases',
    'occurrence_count',
    'confidence',
    'last_seen_date',
    'corrections',
    'source',
    'is_active',
    'mode',
    'paused_at',
    'always_review'
  ];
BEGIN
  IF (to_jsonb(NEW) - v_state) IS DISTINCT FROM (to_jsonb(OLD) - v_state) THEN
    NEW.version := OLD.version + 1;
  ELSE
    NEW.version := OLD.version;
  END IF;
  RETURN NEW;
END;
$$;
