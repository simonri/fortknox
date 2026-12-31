"""Fixtures shared by the company_lookup tests."""

from api.tests.auth.conftest import idp
from api.tests.company_lookup.bankid_harness import bankid

__all__ = ["bankid", "idp"]
