"""Owner values invoicing.api.13 copied into mcp's package (stubs/invoicing.csv), pinned to the TS (RULINGS ruling 1)."""

from api.mcp.service import PEPPOL_OPERATIONS


def test_peppol_operations_match_the_connect_contract() -> None:
  # packages/connect-contract/src/index.ts PEPPOL_OPERATIONS (method, path, company; the schemas are
  # safe_parse_peppol_operation_response):
  #   lookup:      { method: 'POST',   path: '/lookup',       company: false }
  #   submit:      { method: 'POST',   path: '/submit',       company: true }
  #   status:      { method: 'POST',   path: '/status',       company: true }
  #   evidence:    { method: 'POST',   path: '/evidence',     company: true }
  #   register:    { method: 'PUT',    path: '/recipient',    company: true }
  #   unregister:  { method: 'DELETE', path: '/recipient',    company: true }
  #   inboundList: { method: 'POST',   path: '/inbound/list', company: false }
  #   inboundXml:  { method: 'POST',   path: '/inbound/xml',  company: false }
  assert {op: (d["method"], d["path"], d["company"]) for op, d in PEPPOL_OPERATIONS.items()} == {
    "lookup": ("POST", "/lookup", False),
    "submit": ("POST", "/submit", True),
    "status": ("POST", "/status", True),
    "evidence": ("POST", "/evidence", True),
    "register": ("PUT", "/recipient", True),
    "unregister": ("DELETE", "/recipient", True),
    "inboundList": ("POST", "/inbound/list", False),
    "inboundXml": ("POST", "/inbound/xml", False),
  }
