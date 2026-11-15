CREATE FUNCTION public.gen_random_bytes(size integer) RETURNS bytea
    LANGUAGE sql PARALLEL SAFE
    SET search_path TO ''
    AS $$
  SELECT extensions.gen_random_bytes(size);
$$;
