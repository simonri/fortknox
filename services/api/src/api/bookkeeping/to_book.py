"""The value the API shares with the web app's Att bokföra list (src/lib/bookkeeping/to-book.ts): the inbox-page rule
(api.documents.inbox_page) carries it over in a redirect. The rest of the file is the list's own and lives in
apps/web/src/lib/bookkeeping/to-book.ts.
"""

# The address parameter that names the list to return to (as on the booking screen).
TO_BOOK_RETURN_PARAM = "tillbaka"
