"""One door to the iXBRL document (src/lib/bokslut/ixbrl/document/generate.ts): the entry point the input was built for decides the
generator (K2 AB risbs or K3 AB risbs). Every caller (file downloads, preflight's dry run, the Bolagsverket submission) goes through
here, so a K3 input can never be rendered with the K2 concepts."""

from api.annual_report.ixbrl.document.k2_document import generate_k2_ixbrl_document
from api.annual_report.ixbrl.document.k3_document import generate_k3_ixbrl_document
from api.annual_report.ixbrl.document.layout import GeneratedIxbrl
from api.annual_report.ixbrl.entry_points import get_entry_point
from api.annual_report.ixbrl.types import IxbrlArsredovisningInput


def generate_ixbrl_document(ixbrl: IxbrlArsredovisningInput) -> GeneratedIxbrl:
  is_k3 = get_entry_point(ixbrl["entry_point_id"]).regelverk == "K3"
  return generate_k3_ixbrl_document(ixbrl) if is_k3 else generate_k2_ixbrl_document(ixbrl)
