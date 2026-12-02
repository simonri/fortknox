CREATE FUNCTION public.k3_transition_is_committed(p_journal_entry_id uuid, p_committed_at timestamp with time zone) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
  SELECT p_committed_at IS NOT NULL
     AND (
       p_journal_entry_id IS NULL
       OR EXISTS (
         SELECT 1 FROM public.journal_entries je
          WHERE je.id = p_journal_entry_id AND je.status = 'posted'
       )
     );
$$;
