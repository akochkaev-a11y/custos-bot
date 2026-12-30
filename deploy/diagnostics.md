# Custos 0.3.6: lightweight diagnostics

New business messages, edits and deletion events create a compact metadata row when ingested, committed together with the durable inbox before processing. Rows contain the Telegram update, connection, chat and message IDs; event kind, known message type, author ID, sent/received timestamps, processing result and media-availability flags. Text, captions, names, credentials and file IDs are not duplicated into diagnostic tables.

Processing records saved, skipped-connection, skipped-consent or failed status. Delivery, attachment, connection and processing errors store only a category and numeric API code or exception class. Deletion notices show the known message type/direction and whether an archive copy exists. A same-account previous connection can provide a stored copy; other accounts are never searched. Recent errors are explicitly described as context, not proof of cause.

If the bot has never received content, the deletion event cannot identify its type. Missing notices state this and the seven-day diagnostic search window. Protected-content flags do not identify view-once media. Existing copies may predate diagnostics and still show their known type. New diagnostics cannot retrospectively establish the type of missing old messages.

An indexed expiry removes diagnostic rows and errors older than seven days at most once per day during polling. No history scans, media downloads, recurring Telegram checks or extra per-message notifications are introduced by diagnostics. The existing message archive, media and outbox are outside this expiry. Physical SQLite files are not guaranteed to shrink when old rows are removed.

The dedicated update workflow tests first, verifies the deployed baseline, stops only Custos briefly, saves the previous code and a private database backup, applies the additive schema and restarts the service. It verifies database integrity and Telegram identity; failures restore the previous code. Existing configuration, enrollment and Connect Bot are unchanged.
