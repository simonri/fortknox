CREATE FUNCTION public.is_transaction_booked(p_transaction_id uuid) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
  SELECT EXISTS (SELECT 1 FROM public.bank_row_anchors a WHERE a.transaction_id = p_transaction_id);
$$;
