CREATE TRIGGER invoice_write_offs_immutable BEFORE DELETE OR UPDATE ON public.invoice_write_offs FOR EACH ROW EXECUTE FUNCTION public.invoice_write_offs_immutable();
