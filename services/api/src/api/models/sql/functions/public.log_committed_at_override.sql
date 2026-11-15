CREATE FUNCTION public.log_committed_at_override(p_entry public.journal_entries, p_jwt_role text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  -- clock_timestamp(), not now(): the seeding flows post many entries inside
  -- one transaction, and now() would stamp every override with the
  -- transaction start instead of the moment it actually happened.
  v_wall_clock timestamptz := clock_timestamp();
BEGIN
  INSERT INTO public.audit_log (
    user_id, company_id, action, table_name, record_id, actor_id,
    old_state, new_state, description, actor_type, actor_label
  )
  VALUES (
    COALESCE(app.current_user_id(), p_entry.user_id),
    p_entry.company_id,
    'COMMITTED_AT_OVERRIDE',
    'journal_entries',
    p_entry.id,
    COALESCE(app.current_user_id(), p_entry.user_id),
    NULL,
    jsonb_build_object(
      'preset_committed_at', p_entry.committed_at,
      'wall_clock', v_wall_clock,
      'jwt_role', COALESCE(NULLIF(p_jwt_role, ''), 'none')
    ),
    format(
      'Preserved preset committed_at %s on draft-to-posted; wall clock %s (jwt role: %s)',
      p_entry.committed_at, v_wall_clock, COALESCE(NULLIF(p_jwt_role, ''), 'none')
    ),
    COALESCE(app.actor_type(), 'system'),
    app.actor_label()
  );
END;
$$;
