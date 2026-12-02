CREATE FUNCTION public.invoice_attachments_fixed(p_invoice_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT EXISTS (
    SELECT 1 FROM public.invoices i
    WHERE i.id = p_invoice_id AND i.status <> 'draft'
  ) OR EXISTS (
    SELECT 1 FROM public.invoice_deliveries d
    WHERE d.invoice_id = p_invoice_id AND d.status = 'sent'
  );
$$;
