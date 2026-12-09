# Telegram File Search

A self-hosted Telegram bot that combines live searches from multiple accounts with indexed history to find STL files and other 3D-model attachments. Results link to the original Telegram posts. It supports formats such as STL, 3MF, OBJ, STEP, ZIP, RAR, and 7z. The bot uses Telegram user sessions to read chats, a BotFather token to reply, and SQLite to store searchable metadata. Attachment contents stay in Telegram.

## Search

| Command | What it searches |
| --- | --- |
| `/search Renault FT17` | Indexed history and live Telegram results from joined groups and channels. The owner searches across all connected reader accounts. |
| `/stl Renault FT17` | Combined search for standalone STL files and matching archives, with a filter for each. |
| `/search both Renault FT17` | The local public index. Use `joined` or `unjoined` to narrow by recorded membership. |
| `/search private Renault FT17` | The local index of private groups the owner explicitly approved. |
| `/deepsearch Renault FT17` | A bounded discovery and indexing job that can use another eligible reader during a cooldown. |
| `/channels 3D models` | Discover and sample public sources. |

Search shows indexed hits while it checks Telegram, then merges both in the same message. **More results** pages through collected matches. **Search further** fetches additional Telegram pages for available readers, up to five fetch rounds per search. **All results** shows both file types. **STL files** shows standalone `.stl` attachments. **Archives** shows matching ZIP, RAR, and 7z bundles, which may contain models, variants, or supported files. SearchBot does not inspect the contents of archives.

Search ranks strong filename matches first and can try alternate names, such as Death Korps or Trench Infantry for Krieg. The owner can search the approved private index alongside public history and live results. The secondary bot user gets the public index and live results from their own Telegram account.

**Open original post** uses the direct link when available to the current account. If only another connected account is known to have access, the bot names that account and offers **Copy filename**. Live search results stay out of the shared index. Background scans index metadata from joined public sources and approved private sources, with checkpoints and account-specific retry delays.

## Run with Docker Compose

```bash
git clone https://github.com/mantaspeciukevicius/Better-Telegram-stl-search.git
cd Better-Telegram-stl-search
```

1. Create a bot with [BotFather](https://t.me/BotFather) and obtain an API ID and hash from [Telegram's developer portal](https://my.telegram.org).
2. From the repository directory, prepare the local configuration and storage folders.

   ```bash
   cp .env.example .env
   chmod 600 .env
   mkdir -p -m 700 data sessions backups
   ```

3. Set `BOT_TOKEN`, `API_ID`, and `API_HASH` in `.env`. If your host user has a UID or GID other than 1000, set `APP_UID` and `APP_GID` to match the owner of the storage folders.
4. Build and authenticate your primary Telegram user session.

   ```bash
   docker compose build
   docker compose run --rm --no-deps bot python -m scripts.login
   ```

5. Set `OWNER_ID` in `.env` to the user ID printed by the login command. Start the bot and send `/start` from that account.

   ```bash
   docker compose up -d
   docker compose ps
   ```

Set `PUBLIC_SEARCH_USER_ID` to allow a second account to search its own joined chats and the public index from its private chat with the bot. Live search requires a connected reader for that account. The owner controls private index access, background jobs, and administration. Keep `.env`, the reader sessions, index, and backups local to your deployment.

See the [deployment guide](docs/DEPLOYMENT.md), [architecture](docs/ARCHITECTURE.md), and [security model](docs/SECURITY.md) for additional readers, private source approval, and backups.

## Run the tests

```bash
uv venv --python 3.13
uv pip sync requirements.txt
uv pip install pytest
.venv/bin/python -m pytest -q
```
