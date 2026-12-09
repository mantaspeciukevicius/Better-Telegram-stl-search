# Docker deployment

Run the commands from the repository directory. Set `APP_UID` and `APP_GID` in `.env` when needed so the container can write to its data directories. Compose defaults to no published ports, a 512 MiB memory limit and one CPU. Docker handles restarts and log rotation.

## First authentication

1. Get a fresh token from [BotFather](https://t.me/BotFather) using `/newbot`.
2. Get an API ID and hash from [Telegram's developer portal](https://my.telegram.org) under API development tools.
3. Fill in `BOT_TOKEN`, `API_ID`, and `API_HASH` in the owner-only `.env` file.
4. Run the following in a terminal on your Docker host and enter the prompts there.

```bash
docker compose build
docker compose run --rm --no-deps bot python -m scripts.login
```

Record the printed numeric ID as `OWNER_ID` in `.env`. The authenticated session and bot allowlist must refer to the same personal account.

## Start and verify

```bash
docker compose up -d
docker compose ps
docker compose logs --tail=30 bot
```

Use `/start` from the owner account and then `/channels STL`. Use a second account to confirm it receives no response. Choose a public unjoined source for `/index`, run `/search` with an observed filename, and open the original link. Use `docker compose restart bot`, wait for the service to become healthy, and repeat the local search. Test a mid-job restart separately and compare the job and index state. No host reboot is required for this check.

To test unjoined history and captionless sample links directly, stop this service first so it does not share the session file with a second process.

```bash
docker compose stop bot
docker compose run --rm --no-deps bot python -m scripts.probe @public_username
docker compose up -d
```

## Restore

Stop the bot. Move `data/index.sqlite` and any associated `-wal` and `-shm` files to an owner-only recovery directory. Copy a chosen verified backup into `data/index.sqlite` with permissions 0600. Start the bot and verify `/stats` and a known search. The daily backups retain fourteen snapshots and contain SQLite index data only.

## Optional browser-based authentication

The optional setup helper listens on a loopback interface. Open it from the same host or through a private, authenticated browser environment. Enter the API ID, API hash and BotFather token in the setup tab, then scan the QR code in Telegram under **Settings → Devices → Link Desktop Device**. Complete two-step verification if Telegram prompts for it. The helper saves the dedicated session and numeric owner ID and turns off automatically. The regular bot does not publish ports.

## SSD usage

The current Compose deployment has no per-project disk quota. The index, SQLite WAL, Telegram session and backups use the host filesystem's available space. Attachment contents are never downloaded. The daily backup is a full SQLite snapshot, with up to 14 retained, so backup storage grows alongside the index. Docker logs rotate at 5 MB per file and keep at most three files. The 512 MiB Compose limit applies to RAM.

Check the deployment directory with `du -h -d 1 .` and the host's available space with `df -h .`. The installed Docker image and any build cache use space separately.

## Background inventory and extra Telegram readers

The primary login still owns the bot. Slots `reader2` and `reader3` are additional Telegram read sessions. Complete one QR login at a time in the same private browser environment. Start the browser setup helper with `python -m scripts.browser_setup --reader reader2` or `--reader reader3`. The helper uses the stored Telegram API credentials, publishes its temporary loopback URL to the owner-only `sessions/.setup-url` file, and never changes the bot token or owner. Restart the bot after adding a reader. A repeated login to the same account does not count as a second reader.

The scheduler refreshes connected accounts' joined public groups and channels. It separately loads one bounded page of older history or new documents per turn. Rate limits remain in force during both jobs and background scans. `/stats` reports coverage and connected reader slots. A large history takes time.

## Private approval

Use `/allowprivate primary Example Private Group` to approve that exact source for the primary reader. Use `reader2` or `reader3` for a different authenticated reader. If titles collide, use the marked numeric Telegram peer ID. The bot reads attachment metadata only. Basic private groups may have no direct message link. `/revokeprivate <reader> <exact title or ID>` removes the grant. Private searches stay local, and daily version 5 backups keep the public index and its progress. Private data, grants, search jobs, and watch configuration must be recreated after restore.

## Storage budget

The service defaults to a 50,000,000,000-byte budget. `/stats` includes the database, WAL, sessions and backups. The default SQLite page cap keeps the main index below about 18 GB and the backup budget is 10 GB. Space is also reserved for WAL, rotating logs, and host free space. A low disk-space or budget condition pauses indexing. This is an application ceiling, with no ext4 project quota on the existing shared volume. Docker image layers, build caches, and files copied into the deployment externally are outside the application guard.
