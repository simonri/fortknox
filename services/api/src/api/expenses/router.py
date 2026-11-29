"""The expenses package's one router (purchasing): körjournal (/mileage), utlägg (/expense-claims) and the receipt hunt
(/receipt-hunt). Each endpoint module registers on it; api.expenses.endpoints imports them."""

from fastapi import APIRouter

router = APIRouter(tags=["expenses"])
