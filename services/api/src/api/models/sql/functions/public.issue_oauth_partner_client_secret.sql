CREATE FUNCTION public.issue_oauth_partner_client_secret(p_slug text, p_overlap interval DEFAULT '7 days'::interval) RETURNS TABLE(client_id text, client_secret text, client_id_issued_at bigint, client_secret_expires_at bigint, previous_secrets_expire_at timestamp with time zone)
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_issued_at timestamptz;
  v_until     timestamptz;
  v_previous  integer;
  v_secret    text;
BEGIN
  IF p_overlap IS NULL OR p_overlap < interval '0' OR p_overlap > interval '30 days' THEN
    RAISE EXCEPTION 'issue_oauth_partner_client_secret: the overlap must be between 0 and 30 days'
      USING ERRCODE = '22023';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM public.oauth_partner_clients c
     WHERE c.slug = p_slug AND c.revoked_at IS NULL
  ) THEN
    RAISE EXCEPTION 'issue_oauth_partner_client_secret: no active partner client has the slug %', p_slug
      USING ERRCODE = 'P0002';
  END IF;

  PERFORM pg_advisory_xact_lock(hashtextextended('oauth_partner_client_secret:' || p_slug, 0));

  SELECT min(c.created_at) INTO v_issued_at
    FROM public.oauth_partner_clients c
   WHERE c.slug = p_slug;

  v_until := now() + p_overlap;
  UPDATE public.oauth_partner_client_secrets s
     SET expires_at = least(coalesce(s.expires_at, 'infinity'::timestamptz), v_until)
   WHERE s.slug = p_slug
     AND s.revoked_at IS NULL
     AND (s.expires_at IS NULL OR s.expires_at > now());
  GET DIAGNOSTICS v_previous = ROW_COUNT;

  v_secret := 'accounted_cs_' || encode(public.gen_random_bytes(32), 'hex');
  INSERT INTO public.oauth_partner_client_secrets (slug, secret_hash)
  VALUES (p_slug, encode(sha256(convert_to(v_secret, 'UTF8')), 'hex'));

  RETURN QUERY SELECT
    p_slug,
    v_secret,
    extract(epoch FROM v_issued_at)::bigint,
    0::bigint,
    CASE WHEN v_previous > 0 THEN v_until END;
END;
$$;
