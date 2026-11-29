CREATE FUNCTION public.agent_identity_connector_name(p_client text) RETURNS text
    LANGUAGE plpgsql STABLE
    SET search_path TO 'public'
    AS $_$
DECLARE
  v_name text;
BEGIN
  IF p_client = 'claude' THEN
    RETURN 'Claude';
  ELSIF p_client = 'chatgpt' THEN
    RETURN 'ChatGPT';
  ELSIF p_client = 'grok' THEN
    RETURN 'Grok';
  ELSIF p_client = 'gemini' THEN
    RETURN 'Gemini';
  ELSIF p_client IN ('cursor', 'cursor_deeplink') THEN
    RETURN 'Cursor';
  ELSIF p_client ~ '^registered:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' THEN
    SELECT nullif(btrim(r.client_name), '')
      INTO v_name
      FROM public.oauth_client_registrations r
     WHERE r.id = substr(p_client, length('registered:') + 1)::uuid;
    RETURN coalesce(v_name, 'AI-anslutning');
  END IF;
  RETURN 'AI-anslutning';
END;
$_$;
