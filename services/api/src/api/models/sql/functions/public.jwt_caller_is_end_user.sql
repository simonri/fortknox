CREATE FUNCTION public.jwt_caller_is_end_user() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  SELECT coalesce(
    (CASE WHEN app.current_user_id() IS NOT NULL THEN jsonb_build_object('sub', app.current_user_id(), 'role', 'authenticated', 'is_anonymous', false) END) ->> 'role',
    ''
  ) IN ('anon', 'authenticated');
$$;
