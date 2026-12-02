CREATE TRIGGER party_person_private_keep_replaced BEFORE UPDATE ON public.party_person_private FOR EACH ROW EXECUTE FUNCTION public.party_person_private_keep_replaced();

CREATE TRIGGER set_updated_at_party_person_private BEFORE UPDATE ON public.party_person_private FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
