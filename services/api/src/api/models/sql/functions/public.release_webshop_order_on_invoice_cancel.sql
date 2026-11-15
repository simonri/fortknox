CREATE FUNCTION public.release_webshop_order_on_invoice_cancel() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
begin
  update public.webshop_orders
     set invoice_id = null
   where invoice_id = new.id;
  return null;
end;
$$;
