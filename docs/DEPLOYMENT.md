# Docker deployment

Run the commands from the repository directory. Set `APP_UID` and `APP_GID` in `.env` when needed so the container can write to its data directories. Compose defaults to no published ports, a 512 MiB memory limit and one CPU. Docker handles restarts and log rotation.

## First authentication

Get a token from [BotFather](https://t.me/BotFather) and an API ID and hash from [Telegram's developer portal](https://my.telegram.org). Run `./setup.sh` from the checkout. The command creates local storage and `.env` when needed, builds the container, verifies the bot token, and prompts for three distinct reader accounts. Use `./setup.sh --qr` for terminal QR codes instead of phone login. The primary account becomes `OWNER_ID`. Setup starts the bot after reporting **3/3 connected**.

Stop this checkout's bot before rerunning onboarding or using `./setup.sh --check` so two processes do not use the same session files. Existing sessions are checked and reused. If a slot is invalid, move that slot's `.session` file and any SQLite sidecars out of `sessions/` while the bot is stopped, then rerun setup with the same Telegram account. Keep the existing `OWNER_ID` and any `.reader-id` files so setup can verify the account.

New checkouts receive a Compose project name in `.env`. If setup reports that an existing project belongs to a different checkout, set a distinct `COMPOSE_PROJECT_NAME` in this checkout's `.env` and retry.

## Start and verify

```bash
docker compose up -d
docker compose ps
docker compose logs --tail=30 bot
```

Use `/start` from the owner account and then `/channels STL`. Confirm that the bot replies to the primary account. Choose a public unjoined source for `/index`, run `/search` with an observed filename, and open the original link. Use `docker compose restart bot`, wait for the service to become healthy, and repeat the local search. Test a mid-job restart separately and compare the job and index state. No host reboot is required for this check.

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

The primary login owns the bot. Slots `reader2` and `reader3` are additional Telegram read sessions. Use the same terminal setup command to add them. The browser helper is optional for deployments that already expose a private viewer. It expects the project directory at `/setup` or at the path set in `TELEGRAM_SETUP_ROOT`.

The scheduler refreshes connected accounts' joined public groups and channels. It separately loads one bounded page of older history or new documents per turn. Rate limits remain in force during both jobs and background scans. `/stats` reports coverage and connected reader slots. A large history takes time.

## Private approval

Use `/allowprivate primary Example Private Group` to approve that exact source for the primary reader. Use `reader2` or `reader3` for a different authenticated reader. If titles collide, use the marked numeric Telegram peer ID. The bot reads attachment metadata only. Basic private groups may have no direct message link. `/revokeprivate <reader> <exact title or ID>` removes the grant. Private searches stay local, and daily version 5 backups keep the public index and its progress. Private data, grants, search jobs, and watch configuration must be recreated after restore.

## Storage budget

The service defaults to a 50,000,000,000-byte budget. `/stats` includes the database, WAL, sessions and backups. The default SQLite page cap keeps the main index below about 18 GB and the backup budget is 10 GB. Space is also reserved for WAL, rotating logs, and host free space. A low disk-space or budget condition pauses indexing. This is an application ceiling, with no ext4 project quota on the existing shared volume. Docker image layers, build caches, and files copied into the deployment externally are outside the application guard.
