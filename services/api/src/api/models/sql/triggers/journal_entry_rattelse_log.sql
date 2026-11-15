CREATE TRIGGER journal_entry_rattelse_log_immutable BEFORE DELETE OR UPDATE ON public.journal_entry_rattelse_log FOR EACH ROW EXECUTE FUNCTION public.journal_entry_rattelse_log_immutable();
