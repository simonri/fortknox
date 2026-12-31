"""The legal documents and the acceptance writes, for the modules that call them: the session gate, the signups and the
analytics consent route."""

from api.workspace.acceptance import record_signup_acceptances, store_analytics_consent
from api.workspace.legal_documents import LEGAL_PATHS

__all__ = ["LEGAL_PATHS", "record_signup_acceptances", "store_analytics_consent"]
