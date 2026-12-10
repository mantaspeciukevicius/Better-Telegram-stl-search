# Telegram File Search

Find 3D model files shared on Telegram. Send a query to your bot, then tap **Open original post** to go straight to the file. The bot runs on your own computer or server in Docker. It can search using up to three connected Telegram accounts.

## What gets saved

The bot keeps a small catalogue of file posts in a local SQLite database. For each file it records the filename, format, size, post date, and enough information to identify and reopen the original chat and message. It also saves captions from public posts. The catalogue covers scanned public groups and channels, plus private chats the owner has explicitly approved. The bot keeps track of where it stopped scanning so it can pick up later.

The catalogue holds file details. The files themselves stay on Telegram, and the bot does not unpack ZIP, RAR, or 7z archives. Results found during a live search are kept in memory for browsing.

## How to search

| Try this | What you get |
| --- | --- |
| `/search scale model` | Matches from the local catalogue and a fresh search on Telegram. |
| `/stl scale model` | Standalone STL files and matching archives. Use **STL files** or **Archives** to narrow the results. |
| `/search both scale model` | Matches from the public catalogue. Use `joined` or `unjoined` to narrow by recorded membership. |
| `/search private scale model` | Matches from the approved private catalogue, available to the owner. |
| `/deepsearch scale model` | A longer search that looks for more public sources and adds file details to the catalogue. |
| `/channels 3D models` | Find public groups and channels and look at a sample of their files. |

Telegram searches across an account’s joined chats in pages. Some groups can be missed before the bot reaches its search limit. The bot also searches up to three priority chats one by one. Set `LIVE_PRIORITY_CHATS` in `.env` to a JSON list of exact chat titles, @usernames, or marked Telegram chat IDs. Pinned forum groups fill any remaining slots. Each chat is searched through an account that belongs to it.

**More results** shows the next page of matches already found. **Search further** asks Telegram for more, up to five times per search. It can also find a file whose name is generic when the search words appear in the same album or a linked reply. After a restart or idle timeout, the bot can reload the same result message. Live results may come back in a different order.

Tap **Open original post** to reach the file. For older Telegram groups, tap **Save to Saved Messages** to forward the file to your own Saved Messages if Telegram allows it. If the bot only knows that another connected account can open the post, it names that account and offers **Copy filename**.

## Who can use the bot

The bot answers the owner and one optional secondary account in private Telegram chats. The owner can search across all connected accounts and the approved private catalogue. The secondary account searches its own joined chats and can use the public catalogue.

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

To let a second account use the bot, set `PUBLIC_SEARCH_USER_ID` to that account’s Telegram user ID. Connect that account during setup to enable live search. Keep your `.env`, Telegram sessions, catalogue, and backups on your own server.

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
