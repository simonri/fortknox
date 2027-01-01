"""Who may change a pending operation: the pending_operations_update policy.

A signed-in user's update reached their active company's rows only, and a viewer's none (current_active_company_id() and
current_user_can_write()); a session without a user is the service role, which the policy did not filter. Every UPDATE of
the table that a user's request makes carries `UPDATABLE` in its WHERE, so a refused one matches 0 rows, as RLS answered.
"""

from typing import Final

from api.reconciliation.db import WRITER_COMPANIES

UPDATABLE: Final = f"(app.current_user_id() IS NULL OR (company_id = app.current_company_id() AND company_id IN ({WRITER_COMPANIES})))"
