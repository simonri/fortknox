"""src/lib/invoices/send-order.ts: the ways an invoice can go out to a customer, in the recommended order.

The API reads the list alone: the settings and customer schemas and the customer record validate
company_settings.invoice_send_order and customers.invoice_send_way against it. The rest of the TS file (the order the editor
tries, the order list on Utskick) runs in the browser: apps/web/src/lib/invoices/send-order.ts.
"""

from typing import Literal, get_args

type SendOrderWay = Literal["peppol", "kivra", "billo", "email"]
SEND_ORDER_WAYS: tuple[SendOrderWay, ...] = get_args(SendOrderWay.__value__)
