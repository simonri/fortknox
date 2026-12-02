CREATE FUNCTION public.pause_agent_identity(p_id uuid) RETURNS public.agent_identities
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_uid uuid := app.current_user_id();
  v_row public.agent_identities;
BEGIN
  SELECT * INTO v_row FROM public.agent_identities WHERE id = p_id FOR UPDATE;

  IF NOT FOUND OR v_uid IS NULL OR v_row.sponsor_user_id IS DISTINCT FROM v_uid THEN
    RAISE EXCEPTION 'AGENT_IDENTITY_NOT_FOUND: no such agent among the ones you answer for'
      USING ERRCODE = 'P0002';
  END IF;
  IF v_row.revoked_at IS NOT NULL THEN
    RAISE EXCEPTION 'AGENT_IDENTITY_REVOKED: the agent is revoked'
      USING ERRCODE = '55000';
  END IF;
  IF v_row.paused_at IS NOT NULL THEN
    RETURN v_row;
  END IF;

  UPDATE public.agent_identities
     SET paused_at = now(),
         paused_by = v_uid
   WHERE id = p_id
  RETURNING * INTO v_row;

  UPDATE public.mcp_tasks t
     SET status = 'cancelled',
         status_message = 'Den här agenten är pausad i Accounted. Den som ansvarar för den kan återuppta den under Inställningar.'
   WHERE t.user_id = v_row.sponsor_user_id
     AND t.status IN ('working', 'input_required')
     AND t.api_key_id IN (
       SELECT ak.id FROM public.api_keys ak WHERE ak.agent_identity_id = p_id
     );

  RETURN v_row;
END;
$$;
