// platform.api.09's mail templates (src/lib/email/*-templates.ts): one call renders a template's subject, html and
// text for a data object, so a single fixture pins every template byte for byte (record_platform_mail_templates.py).
import * as attestBatch from "@/lib/email/attest-batch-templates";
import * as attestDecision from "@/lib/email/attest-decision-templates";
import * as attestNotice from "@/lib/email/attest-notice-templates";
import * as attestRequest from "@/lib/email/attest-request-templates";
import * as bankConnect from "@/lib/email/bank-connect-invite-templates";
import * as bankSwitch from "@/lib/email/bank-switch-templates";
import * as paymentFailed from "@/lib/email/payment-failed-templates";
import * as paymentSigning from "@/lib/email/payment-signing-request-templates";
import * as peppol from "@/lib/email/peppol-plan-required-templates";
import { formatSigningLinkExpiry } from "@/lib/payments/orders/signing-link-expiry";

type Data = Record<string, unknown>;

const TEMPLATES: Record<string, (data: Data) => Record<string, string>> = {
  attest_batch: (d) => ({
    subject: attestBatch.generateAttestBatchEmailSubject(d as never),
    html: attestBatch.generateAttestBatchEmailHtml(d as never),
    text: attestBatch.generateAttestBatchEmailText(d as never),
  }),
  attest_notice: (d) => ({
    subject: attestNotice.generateAttestNoticeEmailSubject(d as never),
    html: attestNotice.generateAttestNoticeEmailHtml(d as never),
    text: attestNotice.generateAttestNoticeEmailText(d as never),
  }),
  attest_decision: (d) => ({
    subject: attestDecision.generateAttestDecisionEmailSubject(d as never),
    html: attestDecision.generateAttestDecisionEmailHtml(d as never),
    text: attestDecision.generateAttestDecisionEmailText(d as never),
  }),
  attest_request: (d) => ({
    subject: attestRequest.generateAttestRequestEmailSubject(d as never),
    html: attestRequest.generateAttestRequestEmailHtml(d as never),
    text: attestRequest.generateAttestRequestEmailText(d as never),
  }),
  bank_connect_invite: (d) => ({
    subject: bankConnect.generateBankConnectInviteEmailSubject(d as never),
    html: bankConnect.generateBankConnectInviteEmailHtml(d as never),
    text: bankConnect.generateBankConnectInviteEmailText(d as never),
  }),
  bank_switch: (d) => ({
    subject: bankSwitch.generateBankSwitchEmailSubject(d as never),
    html: bankSwitch.generateBankSwitchEmailHtml(d as never),
    text: bankSwitch.generateBankSwitchEmailText(d as never),
  }),
  payment_failed: (d) => ({
    subject: paymentFailed.generatePaymentFailedEmailSubject(d as never),
    html: paymentFailed.generatePaymentFailedEmailHtml(d as never),
    text: paymentFailed.generatePaymentFailedEmailText(d as never),
  }),
  payment_signing_request: (d) => ({
    subject: paymentSigning.generatePaymentSigningRequestEmailSubject(
      d as never,
    ),
    html: paymentSigning.generatePaymentSigningRequestEmailHtml(d as never),
    text: paymentSigning.generatePaymentSigningRequestEmailText(d as never),
    // banking's formatSigningLinkExpiry, which the Python test stands in for until banking.api.15 ports it.
    expiry: formatSigningLinkExpiry(d.expiresAt as string),
  }),
  peppol_plan_required: (d) => ({
    subject: peppol.generatePeppolPlanRequiredEmailSubject(),
    html: peppol.generatePeppolPlanRequiredEmailHtml(d as never),
    text: peppol.generatePeppolPlanRequiredEmailText(d as never),
  }),
};

export function render(template: string, data: Data): Record<string, string> {
  return TEMPLATES[template](data);
}
