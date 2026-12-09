# Telegram File Search

A self-hosted Telegram bot that combines live searches from multiple accounts with indexed history to find STL files and other 3D-model attachments. Results link to the original Telegram posts. It supports formats such as STL, 3MF, OBJ, STEP, ZIP, RAR, and 7z. The bot uses Telegram user sessions to read chats, a BotFather token to reply, and SQLite to store searchable metadata. Attachment contents stay in Telegram.

## Search

| Command | What it searches |
| --- | --- |
| `/search scale model` | Indexed history and live Telegram results from joined groups and channels. The owner searches across all connected reader accounts. |
| `/stl scale model` | Combined search for standalone STL files and matching archives, with a filter for each. |
| `/search both scale model` | The local public index. Use `joined` or `unjoined` to narrow by recorded membership. |
| `/search private scale model` | The local index of private groups the owner explicitly approved. |
| `/deepsearch scale model` | A bounded discovery and indexing job that can use another eligible reader during a cooldown. |
| `/channels 3D models` | Discover and sample public sources. |

Search shows indexed hits while it checks Telegram, then merges both in the same message. **More results** pages through collected matches. **Search further** fetches additional Telegram pages for available readers, up to five fetch rounds per search. **All results** shows both file types. **STL files** shows standalone `.stl` attachments. **Archives** shows matching ZIP, RAR, and 7z bundles, which may contain models, variants, or supported files. SearchBot does not inspect the contents of archives.

After a restart or idle timeout, paging reloads the search in the same message and opens the requested page if it is still available. Live results can change when reloaded.

Live search also checks up to three joined groups directly. Set `LIVE_PRIORITY_CHATS` in the deployment’s `.env` to a JSON list of exact chat titles, @usernames, or marked Telegram chat IDs. Pinned forum groups fill any remaining slots. Each group is queried through a reader that belongs to it. These direct results stay out of the index.

Live search can match a generic filename through text in the same Telegram album or an explicit same-chat reply. It checks linked posts after an empty search or when you tap **Search further**. It checks a bounded window of messages in the source chat, can follow a reply to its exact parent, and checks one page of same-chat supergroup replies when Telegram provides thread metadata. Results are labeled **Album caption** or **Linked reply** when that text is the match. The button opens the attachment's post.

Search ranks strong filename matches first and can try alternate names, such as Death Korps or Trench Infantry for Krieg. The owner can search the approved private index alongside public history and live results. The secondary bot user gets the public index and live results from their own Telegram account.

**Open original post** uses the direct link when available to the current account. If only another connected account is known to have access, the bot names that account and offers **Copy filename**. Live search results stay out of the shared index. Background scans index metadata from joined public sources and approved private sources, with checkpoints and account-specific retry delays.

## Run with Docker Compose

```bash
git clone https://github.com/mantaspeciukevicius/Better-Telegram-stl-search.git
cd Better-Telegram-stl-search
```

1. Create a bot with [BotFather](https://t.me/BotFather) and obtain an API ID and hash from [Telegram's developer portal](https://my.telegram.org).
2. From the repository directory, run:

   ```bash
   ./setup.sh
   ```

Enter the bot token and API credentials when prompted, then connect three distinct Telegram accounts. The first is the bot owner. For QR login, run `./setup.sh --qr` and scan each code from the corresponding account. The script saves the owner ID, verifies **3/3 connected**, and starts the bot. Send `/start` from the primary account.

The default is three accounts. Use `./setup.sh --accounts 1` or `--accounts 2` for a smaller deployment.
Rerun setup to complete missing slots. To verify existing sessions, stop the bot with `docker compose stop bot`, run `./setup.sh --check`, then bring it back with `docker compose up -d bot`.

Set `PUBLIC_SEARCH_USER_ID` to allow a second account to search its own joined chats and the public index from its private chat with the bot. Live search requires a connected reader for that account. The owner controls private index access, background jobs, and administration. Keep `.env`, the reader sessions, index, and backups local to your deployment.

See the [deployment guide](docs/DEPLOYMENT.md), [architecture](docs/ARCHITECTURE.md), and [security model](docs/SECURITY.md) for additional readers, private source approval, and backups.

## Compare search quality

Use the [offline benchmark](docs/SEARCH_QUALITY.md) to compare known-file recall, working links, and time to the first useful result against your Telegram accounts and public discovery tools.

## Run the tests

```bash
uv venv --python 3.13
uv pip sync requirements.txt
uv pip install pytest
.venv/bin/python -m pytest -q
```
