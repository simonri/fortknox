## Your harness: a local agent (Claude Code, Cursor or similar)

- **Mail**: use whichever mail MCP server is connected (Gmail, Outlook). Search **every** mailbox reachable, not only the first one you find.
- **Where mail gets connected**: the client's own MCP server list (for Claude Code, `claude mcp add`). Name that in step 0.
- **Transport**: you have a shell, so move the file directly. Save the attachment to a temporary file, call `gnubok_create_document_upload({ file_name })`, PUT the raw bytes to the returned `upload_url` with the headers in `upload_headers` (`curl -X PUT -H "Authorization: <upload_headers.Authorization>" --data-binary @file "<upload_url>"`), then `gnubok_complete_document_upload` with the same `upload_id` and `file_name`. The result carries the new `document_id`, so you can skip the wait in step 4. When the mail connector cannot give you the bytes, forward the mail to `inbox_address` instead. Delete the temporary files when done.
- **Approval**: list the staged links in the terminal and ask the user. On a clear yes, call `gnubok_approve_pending_operation` per operation; otherwise point them to Granskning in Fortknox.

{{portal}}

{{photos}}
