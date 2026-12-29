# Connect Bot

Separate bot `@connect_line_bot` for consolidating new private-chat messages of explicitly connected accounts into one collector account. The existing Custos service and archive are unchanged.

## Behavior

Each delivery identifies the connected account and interlocutor by name, username when available, and numeric ID, with incoming/outgoing direction and Moscow time. Username links are included when available; ID mentions depend on Telegram privacy rules. Phone numbers are not available through this API.

Only new `business_message` updates are relayed. Ordinary supported media are sent by Telegram file ID. There is no edit/deletion tracking, history import, reply-triggered retrieval, `getFile`, disappearing-media recovery or AI. Delivery uses a transient durable queue; successfully delivered bodies are removed. Enrollment metadata and update offset remain. Telegram copies already delivered remain in the collector's chat. Delivery after a crash between Telegram's response and local commit may be duplicated; exactly-once delivery is not promised.

Participants get setup/status/stop replies, never conversation copies. Before enrolling, the bot delivers a notice stating that all permitted incoming and outgoing messages go to the collector. The collector ID is fixed by deployment, not by whoever first starts the bot.

## Setup

1. Save the new bot token as the repository Actions secret `CONNECT_LINE_BOT_TOKEN`. Never commit tokens. Existing `INDIRA_SSH_KEY` is used for deployment.
2. Run `.github/workflows/connect-line.yml`. It tests first and skips deployment when the new secret is missing. It installs only `connect-line.service`, `/opt/connect-line`, `/etc/connect-line`, and `/var/lib/connect-line`.
3. Configuration validates bot identity and an empty webhook; enables account connections and sets the display name to Connect Bot. It reads only the existing Custos collector ID from its SQLite `meta.owner`, using a read-only connection. No Custos token is copied.
4. Open the new bot from the main collector account and send `/start`. `/invite` returns the shared reusable link with no expiration. `/invite_reset` invalidates the previous link and pending joins. Already connected accounts remain enrolled.
5. On each owned source account, open the shared link, read the disclosure, then manually connect `@connect_line_bot` to permitted private chats. On iPhone: Telegram → Settings → Edit → Chat Automation. Reading messages suffices.
6. Telegram allows one account-connected bot at a time. Connecting Connect Bot replaces the previous automation bot on that account; deployment never performs this replacement automatically.
7. Send an ordinary new message in both directions in a permitted test chat; verify the collector gets both with correct source/peer IDs. `/stop` from a source stops future forwarding and removes its queued copies; disconnect it in Telegram too.

The shared URL is an enrollment capability: forward only to accounts intended for enrollment. Each account still manually grants chat access. `/status` reports connections and pending deliveries.

## Operation

Python 3 standard library only. Run tests in this directory:

```sh
python3 -m unittest discover -s tests -v
```

The systemd service restarts on failure and runs as an isolated `connect-line` user. Config is root:connect-line 0640; data directory 0700. Logs omit tokens, message bodies, raw Telegram error descriptions and personal IDs. Temporary message data exist in the delivery queue while pending; this is not forensic erasure or end-to-end encryption of stored data.

API documentation: https://core.telegram.org/bots/api
