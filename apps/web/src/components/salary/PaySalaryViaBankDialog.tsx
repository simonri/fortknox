// Port stub of Accounted's src/components/salary/PaySalaryViaBankDialog.tsx (salary.web.05): it stands on banking's
// BankIdSigningFlow, bank-payment-dialog and payment orders. It opens only where GET /payments/availability says bank
// payments are on, which no company's is until banking serves it.

import { markPortStub } from "@/lib/port-stub";
import type { PaymentFileAccountView } from "@/lib/salary/payment/payment-account";

interface PaySalaryViaBankDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  salaryRunId: string;
  bookedAccount?: PaymentFileAccountView["account"];
  onDone?: () => void;
}

export default function PaySalaryViaBankDialog(
  _props: PaySalaryViaBankDialogProps,
) {
  markPortStub("src/components/salary/PaySalaryViaBankDialog.tsx:default");
  return null;
}
