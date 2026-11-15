CREATE FUNCTION public.clear_sibling_je_suggestions_on_link() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  UPDATE public.transactions
  SET potential_journal_entry_id = NULL,
      potential_match_method = NULL,
      potential_match_confidence = NULL
  WHERE company_id = NEW.company_id
    AND potential_journal_entry_id = NEW.journal_entry_id
    AND id <> NEW.id;
  RETURN NULL;
END;
$$;
