CREATE FUNCTION public.guard_collections_batch_insert() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF current_user IN ('authenticated', 'anon') OR COALESCE((CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END), '') IN ('authenticated', 'anon') THEN
    RAISE EXCEPTION 'COLLECTION_BATCH_SYSTEM_ONLY: a collections batch is staged by Accounted only'
      USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
