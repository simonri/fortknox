## Your harness: ChatGPT

- **Mail**: use the Gmail or Outlook connector to search and read. Search **every** mailbox connected here, not only the first one you find.
- **Where mail gets connected**: Settings, then Connectors. Name that path in step 0.
- **Transport**: your mail connector reads mail; do not assume it can forward or send. If it exposes a forward or send action, forward the mail to the company's inbox address (`inbox_address` from the worklist). If it does not, do not try to move the file yourself: list each found mail for the user (sender, subject, date, the worklist item it answers) and ask them to forward those mails to `inbox_address`, then continue from step 4 when they say it is done. Never paste file contents or base64 into a tool call.
- **Approval**: there is no approval widget here. After staging, list the staged links in chat (document, target, amount) and ask the user to approve. On a clear yes, call `gnubok_approve_pending_operation` per operation; otherwise point them to Granskning in Fortknox.
