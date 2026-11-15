CREATE FUNCTION public.generate_inbox_local_part(p_company_name text) RETURNS text
    LANGUAGE plpgsql
    AS $_$
DECLARE
  -- Crockford-ish base32 without ambiguous chars (no i/l/o/u, digits 2-9)
  v_alphabet constant text := 'abcdefghjkmnpqrstvwxyz23456789';
  v_alphabet_len constant int := 30;
  v_slug text;
  v_suffix text;
  v_candidate text;
  v_attempt int := 0;
  v_max_attempts constant int := 20;
BEGIN
  -- Slugify: normalize Swedish vowels, strip accents, lowercase, non-alnum → hyphen
  v_slug := lower(COALESCE(p_company_name, ''));
  v_slug := translate(v_slug, 'åäöéèêàâüñ', 'aaoeeeaaun');
  v_slug := regexp_replace(v_slug, '[^a-z0-9]+', '-', 'g');
  v_slug := regexp_replace(v_slug, '^-+|-+$', '', 'g');
  v_slug := substring(v_slug from 1 for 24);
  v_slug := regexp_replace(v_slug, '-+$', '', 'g');

  IF v_slug IS NULL OR v_slug = '' THEN
    v_slug := 'company';
  END IF;

  LOOP
    v_attempt := v_attempt + 1;

    -- Build a 4-char suffix
    v_suffix := '';
    FOR i IN 1..4 LOOP
      v_suffix := v_suffix || substr(v_alphabet, 1 + floor(random() * v_alphabet_len)::int, 1);
    END LOOP;

    v_candidate := v_slug || '-' || v_suffix;

    IF NOT EXISTS (SELECT 1 FROM public.company_inboxes WHERE local_part = v_candidate) THEN
      RETURN v_candidate;
    END IF;

    IF v_attempt >= v_max_attempts THEN
      RAISE EXCEPTION 'Failed to generate unique inbox local_part after % attempts for slug %', v_max_attempts, v_slug;
    END IF;
  END LOOP;
END;
$_$;
