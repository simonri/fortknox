## Your harness: Claude

- **Mail**: use the Gmail connector (`search_threads`, then `get_thread`), or Outlook if that is what is connected. Search **every** mailbox connected here, not only the first one you find.
- **Where mail gets connected**: Settings, then Connectors (claude.ai/settings/connectors). Name that path in step 0.
- **Transport**: you cannot move file bytes out of the mail connector. Bring a document in by **forwarding the mail** to the company's inbox address (`inbox_address` from the worklist) with the connector's `forward` tool. Fortknox turns the attachment, or the mail body when there is none, into an inbox document. Forwarding sends mail: the client asks the user to allow it, which is expected. Forward only mails you judged to be the receipt for a worklist item.
- **Approval**: when everything is staged, call `gnubok_list_pending_operations({ render_ui: true })`. It opens the approval widget: the user approves or rejects each link by click.

{{portal}}

{{photos}}
