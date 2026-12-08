# Discord Channel Adapter

OpenBot connects to Discord using the **Discord Gateway v10 (WebSocket)** for inbound messages and the **Discord REST API v10** for outbound replies. Because the bot opens an outbound WebSocket connection to Discord, no public HTTPS webhook URL or reverse proxy is required.

## 1. Create and Configure the Discord Bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Go to **Bot** -> **Reset Token** (or **Add Bot**) and copy the bot token.
3. Under **Privileged Gateway Intents**, enable **Message Content Intent** (`MESSAGE_CONTENT`).
   - OpenBot requests intents `GUILDS | GUILD_MESSAGES | DIRECT_MESSAGES | MESSAGE_CONTENT` (`37377`).
   - Without **Message Content Intent**, Discord delivers empty `content` for regular guild messages that do not mention the bot.
4. Invite the bot to your server via **OAuth2** -> **URL Generator**:
   - **Scopes**: `bot`
   - **Bot Permissions**:
     - `View Channels`
     - `Send Messages`
     - `Send Messages in Threads` (optional, if used inside Discord threads)
     - `Read Message History`

## 2. Configure OpenBot

Set the bot token using either environment variables (`.env`) or the OpenBot Settings UI / `PATCH /api/v1/settings` (stored encrypted with `SecretBox`):

| Variable / Setting | Default | Description |
|---|---|---|
| `DISCORD_BOT_TOKEN` (`discord_bot_token`) | *(unset)* | Discord bot token. Required to start the Gateway client and delivery listener on boot. |
| `DISCORD_REQUIRE_MENTION` (`discord_require_mention`) | `true` | In server channels, only process messages that `@mention` or reply to the bot. Direct messages always respond. |
| `DISCORD_ALLOWED_CHANNEL_IDS` (`discord_allowed_channel_ids`) | *(empty)* | Optional comma-separated list of Discord channel/DM IDs. Empty allows all accessible channels and DMs. |

> **Note:** Changes to `discord_bot_token` saved in Settings take effect after restarting the OpenBot backend so the Gateway client starts with the configured token.

Verify connection state at `GET /api/v1/channels/discord/status` (requires `X-API-Key` if `OPENBOT_API_KEY` is set).

## 3. Message Flow

1. **Inbound (`DiscordGatewayClient`)**:
   - Connects to the Gateway URL returned by `GET /api/v10/gateway/bot`, sends `IDENTIFY`, maintains heartbeats, and reconnects/resumes on transient disconnects.
   - On `MESSAGE_CREATE`, ignores bots, webhooks, self-messages, unsupported message types, disallowed channels, and (when `discord_require_mention=true`) unmentioned guild messages.
   - Maps the sender to `Actor(kind="external", handle="dc_{user_id}")` and the channel/DM to `Thread(external_ref="discord:{channel_id}", kind="chat", include_human=False)`.
   - Posts the cleaned message content (plus Discord IDs/timestamp in `Message.meta["discord"]`) via `delivery.post_message()`, triggering OpenBot's `@handle` routing (`@engineer`, default `@chief_of_staff`, etc.) and `ActorSystem`.
   - Built-in adapter commands: `/new` or `!new` unlinks the channel's active thread and creates a fresh one; `/help`, `!help`, or `/start` prints usage instructions.
2. **Outbound (`DiscordDeliveryListener`)**:
   - Subscribes to `EventBus` for `message.created` events with `sender_kind == "bot"` in `discord:*` threads.
   - Splits replies exceeding Discord's 2000-character limit on paragraph/line/word boundaries and sends each chunk sequentially via `POST /api/v10/channels/{channel_id}/messages`, retrying HTTP `429` (`retry_after`) and transient `5xx`/network errors per chunk.

## 4. Known Limitations & Security Considerations

- **Never commit or log tokens**: `discord_bot_token` is marked `secret=True`, encrypted at rest in `app_settings`, masked in `/api/v1/settings`, and omitted from logs.
- **Bot loops**: Messages from bots (`author.bot`), webhooks (`webhook_id`), and the bot's own user ID are ignored.
- **Attachments & embeds**: Text content is forwarded; binary Discord attachments, embeds, and slash-command Interactions are not processed in this version.
- **`ask_human` interrupts**: Interactive `ask_human` prompts in a thread are not currently bridged back to Discord for inline resumption.
- **Single-process deduplication**: Inbound and outbound message-ID deduplication caches live in memory and reset on process restart.
