# Security

- Keep `.env`, `sessions/`, index data and backups readable only by the deployment owner. Session files grant account access.
- Use only the dedicated user session created for this service. TGCF session files are not used.
- Runtime MTProto requests are limited to public username resolution, keyword discovery, recommendations, document search and re-verification of existing public message IDs. The probe additionally performs getHistory. There are no joins, Downloads, payments or global post-search RPCs.
- Bot access requires the configured numeric owner ID and private chat. A private BotFather conversation does not by itself restrict access.
- TGDirectory receives expanded discovery terms when enabled. Use `DIRECTORY_ENABLED=false` to keep queries out of that directory.
- SQLite stores relevant public filenames and captions, plus source and job metadata. It does not store raw unrelated histories or group membership lists.
- Backup metadata is sensitive. Keep backups private. The Telegram session and bot token are not copied to the backup volume.
- Revoke a leaked BotFather token and terminate a leaked Telegram session from Devices in the official app. Authenticate a fresh dedicated session before restarting.
