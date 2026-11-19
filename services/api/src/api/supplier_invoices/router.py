"""The purchasing module's one router for the /supplier-invoices routes. Each endpoint module registers on it, and
api.supplier_invoices.endpoints imports them in path order: the static paths (/exists, /lifecycle,
/payment-batches/...) before /supplier-invoices/{id}, which would otherwise take them as an id."""

from fastapi import APIRouter

router = APIRouter(tags=["supplier-invoices"])
