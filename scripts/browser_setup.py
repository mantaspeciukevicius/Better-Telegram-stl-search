"""One-time setup, reachable only on the browser container's loopback interface."""
import argparse
import asyncio
import fcntl
import html
import io
import os
import re
import secrets
import tempfile
from pathlib import Path

import qrcode
from aiohttp import web
from aiogram import Bot
from dotenv import dotenv_values
from qrcode.image.svg import SvgPathFillImage
from telethon import TelegramClient, errors

ROOT = Path(os.environ.get("TELEGRAM_SETUP_ROOT", "/setup"))
PORT = 18773


class Setup:
    def __init__(self, reader=None):
        self.reader = reader
        self.destination = ROOT / "sessions" / f"{reader or 'indexer'}.session"
        self.key = secrets.token_urlsafe(24)
        self.stage = "form"
        self.qr = None
        self.credentials = {}
        self.task = None
        self.finished = asyncio.Event()
        self.password = asyncio.Queue(maxsize=1)
        self.message = ""

    def page(self, content, refresh=False):
        reload = '<meta http-equiv="refresh" content="2">' if refresh else ""
        return web.Response(text=f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{reload}
<title>Telegram File Search setup</title><style>
body{{margin:0;background:#eef3f8;color:#14243a;font:16px system-ui}}
main{{margin:8vh auto;padding:32px;max-width:520px;background:white;border-radius:16px}}
h1{{line-height:1.15}}label,input{{display:block}}label{{margin:16px 0}}
input{{box-sizing:border-box;width:100%;margin-top:5px;padding:10px;font:inherit}}
button{{background:#124b83;color:white;border:0;border-radius:8px;padding:12px 20px;font:inherit}}
img{{width:280px;max-width:100%;display:block}}</style><main><h1>Connect Telegram</h1>
<p role="status">{html.escape(self.message)}</p>{content}</main></html>""",
            content_type="text/html")

    async def index(self, request):
        if request.method == "POST":
            if request.headers.get("Origin") != f"http://127.0.0.1:{PORT}":
                raise web.HTTPForbidden()
            fields = await request.post()
            if self.stage == "form" and self.reader:
                settings = dotenv_values(ROOT / ".env")
                self.credentials = {"API_ID": settings["API_ID"], "API_HASH": settings["API_HASH"]}
                self.message = "Connecting to Telegram."
                self.stage = "busy"
                self.task = asyncio.create_task(self.authorize())
            elif self.stage == "form":
                api_id = fields.get("api_id", "").strip()
                api_hash = fields.get("api_hash", "").strip()
                token = fields.get("bot_token", "").strip()
                if not (re.fullmatch(r"[1-9][0-9]{0,9}", api_id) and int(api_id) <= 2147483647
                        and re.fullmatch(r"[0-9a-fA-F]{32}", api_hash)
                        and re.fullmatch(r"[0-9]{4,16}:[A-Za-z0-9_-]{20,100}", token)):
                    self.message = "Check your API ID, API hash and BotFather token."
                else:
                    self.credentials = {"API_ID": api_id, "API_HASH": api_hash, "BOT_TOKEN": token}
                    self.message = "Checking the credentials."
                    self.stage = "busy"
                    self.task = asyncio.create_task(self.authorize())
            elif self.stage == "password":
                password = fields.get("password", "")
                if 0 < len(password) <= 512 and self.password.empty():
                    self.stage = "busy"
                    self.message = "Checking the two-step verification password."
                    self.password.put_nowait(password)
            raise web.HTTPSeeOther(f"/{self.key}/")
        if self.stage == "form" and self.reader:
            return self.page(f"<p>Connect an additional indexing account in {self.reader}.</p>"
                             '<form method="post"><button>Generate QR code</button></form>')
        if self.stage == "form":
            return self.page("""<form method="post" autocomplete="off">
<label>Telegram API ID<input name="api_id" required inputmode="numeric"></label>
<label>Telegram API hash<input name="api_hash" required type="password" autocomplete="off"></label>
<label>BotFather token<input name="bot_token" required type="password" autocomplete="off"></label>
<button>Generate QR code</button></form>
<p>Need a bot token? Send <strong>/newbot</strong> to <strong>@BotFather</strong> in Telegram.</p>""")
        if self.stage == "qr":
            return self.page(f'<p>On your phone, open Telegram → Settings → Devices → Link Desktop Device. '
                             f'Scan the QR code below.</p><img src="qr?revision={self.qr.expires.timestamp()}" '
                             'alt="Telegram login QR code">', refresh=True)
        if self.stage == "password":
            return self.page('<form method="post" autocomplete="off"><label>Telegram two-step verification '
                             'password<input name="password" type="password" autocomplete="off" required></label>'
                             '<button>Confirm</button></form>')
        if self.stage == "done":
            return self.page("<p>You can close this tab and return to Codex.</p>")
        return self.page("", refresh=True)

    async def image(self, _request):
        if self.stage != "qr" or not self.qr:
            raise web.HTTPNotFound()
        output = io.BytesIO()
        qrcode.make(self.qr.url, image_factory=SvgPathFillImage).save(output)
        return web.Response(body=output.getvalue(), content_type="image/svg+xml")

    def save(self, session, owner_id):
        with (self.destination.parent / ".setup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.save_locked(session, owner_id)

    def save_locked(self, session, owner_id):
        environment = ROOT / ".env"
        settings = dotenv_values(environment)
        owner = settings.get("OWNER_ID")
        if self.reader:
            identity = self.destination.with_suffix(".reader-id")
            reserved = identity.exists()
            if reserved and identity.read_text().strip() != str(owner_id):
                raise ValueError("The account differs from this reader's saved identity.")
            known = {owner}
            for path in self.destination.parent.glob("reader*.reader-id"):
                if path != identity:
                    known.add(path.read_text().strip())
            if str(owner_id) in known:
                raise ValueError("This Telegram account is already connected")
            if not reserved:
                with identity.open("x") as handle:
                    handle.write(f"{owner_id}\n")
            try:
                os.link(session, self.destination)
            except OSError:
                if not reserved:
                    identity.unlink()
                raise
            return
        if owner not in (None, "", str(owner_id)):
            raise ValueError("Sign in with the configured Telegram owner.")
        values = {**settings, **self.credentials, "OWNER_ID": str(owner_id)}
        destination = self.destination
        with tempfile.NamedTemporaryFile(mode="w", dir=ROOT, prefix=".env.setup-", delete=False) as handle:
            staged = Path(handle.name)
            for key, value in values.items():
                if value is not None:
                    handle.write(f"{key}='{value.replace(chr(39), chr(92) + chr(39))}'\n")
        try:
            # Refuse to replace an existing session, including after a partially completed setup.
            os.link(session, destination)
            try:
                staged.replace(environment)
            except OSError:
                destination.unlink()
                raise
        finally:
            staged.unlink(missing_ok=True)

    async def authorize(self):
        try:
            if not self.reader:
                async with Bot(self.credentials["BOT_TOKEN"]) as bot:
                    await asyncio.wait_for(bot.get_me(), 15)
            with tempfile.TemporaryDirectory(prefix=".onboarding-", dir=ROOT / "sessions") as work:
                session = Path(work) / "new.session"
                # Login-token notifications require updates until authorization succeeds.
                client = TelegramClient(str(session), int(self.credentials["API_ID"]),
                                        self.credentials["API_HASH"], device_model="Telegram File Search",
                                        flood_sleep_threshold=0, request_retries=0)
                try:
                    await asyncio.wait_for(client.connect(), 20)
                    self.qr = await client.qr_login()
                    for _ in range(10):
                        self.stage = "qr"
                        self.message = "QR code ready. It refreshes if it expires."
                        try:
                            me = await self.qr.wait()
                            break
                        except asyncio.TimeoutError:
                            await self.qr.recreate()
                        except errors.SessionPasswordNeededError:
                            for _ in range(3):
                                self.stage = "password"
                                self.message = "Telegram requires your two-step verification password."
                                password = await asyncio.wait_for(self.password.get(), 120)
                                try:
                                    me = await client.sign_in(password=password)
                                    break
                                except errors.PasswordHashInvalidError:
                                    continue
                            else:
                                raise RuntimeError("Password attempts exhausted")
                            break
                    else:
                        raise TimeoutError("QR attempts expired")
                    if not me or me.bot:
                        raise RuntimeError("Telegram user required")
                finally:
                    await client.disconnect()
                    self.qr = None
                self.save(session, me.id)
            self.stage = "done"
            self.message = ("Telegram reader connected. Bot ownership is unchanged." if self.reader else
                            "Telegram connected. Your bot credentials and owner ID were saved on the Docker host.")
            self.finished.set()
        except Exception as exc:
            self.stage = "form"
            self.message = f"Setup could not finish ({type(exc).__name__}). Check your values and try again."
        finally:
            self.credentials.clear()


@web.middleware
async def shield(request, handler):
    if request.host != f"127.0.0.1:{PORT}":
        raise web.HTTPForbidden()
    return await handler(request)


async def secure_headers(_request, response):
    response.headers.update({
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
                                   "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin",
    })


async def main(reader=None):
    os.umask(0o077)
    setup = Setup(reader)
    if setup.destination.exists():
        raise SystemExit("A session already exists in this slot.")
    if reader:
        settings = dotenv_values(ROOT / ".env")
        if not all(settings.get(key) for key in ("API_ID", "API_HASH", "OWNER_ID")):
            raise SystemExit("Complete primary setup before adding another reader.")
    ready = ROOT / "sessions/.setup-url"
    app = web.Application(middlewares=[shield], client_max_size=4096)
    app.on_response_prepare.append(secure_headers)
    app.router.add_get(f"/{setup.key}/", setup.index)
    app.router.add_post(f"/{setup.key}/", setup.index)
    app.router.add_get(f"/{setup.key}/qr", setup.image)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    published = False
    try:
        await web.TCPSite(runner, "127.0.0.1", PORT).start()
        # Publish only after binding, so a failed second helper leaves the active link alone.
        with tempfile.NamedTemporaryFile(mode="w", dir=ready.parent, prefix=".setup-link-", delete=False) as handle:
            handle.write(f"http://127.0.0.1:{PORT}/{setup.key}/\n")
        Path(handle.name).replace(ready)
        published = True
        print("Browser setup ready.", flush=True)
        try:
            await asyncio.wait_for(setup.finished.wait(), 1800)
            await asyncio.sleep(90)
        except asyncio.TimeoutError:
            pass
    finally:
        if setup.task and not setup.task.done():
            setup.task.cancel()
            await asyncio.gather(setup.task, return_exceptions=True)
        await runner.cleanup()
        if published:
            ready.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reader", choices=("reader2", "reader3"))
    asyncio.run(main(parser.parse_args().reader))
