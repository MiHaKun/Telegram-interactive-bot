"""Go/No-Go probe for the PTB dispatcher replacement.

Two modes run the same long-polling loop against a local mock Bot API:

- ``botapi``: the new :class:`interactive-bot.runtime.bot_api.BotAPI`
- ``ptb``: ``telegram.Bot.get_updates`` from the legacy baseline environment
  (this mode intentionally requires the old tree/venv; production no longer
  installs python-telegram-bot)

Each child process reports startup ``ru_maxrss`` and steady-state ``Pss`` from
``/proc/self/smaps_rollup``.  ``--ab`` runs both sequentially and compares the
median PSS.  The harness never contacts Telegram; it uses an in-process mock
HTTP server and a throwaway token.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOKEN = "123456:PROBE"
MOCK_PORT = 18080

# The interactive-bot package validates its configuration at import time.
os.environ.setdefault("BOT_TOKEN", TOKEN)
os.environ.setdefault("APP_NAME", "dispatcher-probe")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("ADMIN_USER_IDS", "1")


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib handler API
        length = int(self.headers.get("content-length", "0"))
        if length:
            self.rfile.read(length)
        payload = json.dumps({"ok": True, "result": []}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        return


def serve(port: int, stop: threading.Event) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stop.wait()
    server.shutdown()


def pss_kb() -> int | None:
    try:
        for line in Path("/proc/self/smaps_rollup").read_text().splitlines():
            if line.startswith("Pss:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def rss_peak_kb() -> int:
    import resource

    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


async def _run_botapi(base_url: str, duration: float) -> None:
    BotAPI = importlib.import_module("interactive-bot.runtime.bot_api").BotAPI

    api = BotAPI(TOKEN, base_url=base_url)
    stop = asyncio.Event()

    async def loop() -> None:
        while not stop.is_set():
            try:
                await api.get_updates(None)
            except Exception:
                pass
            await asyncio.sleep(0.05)

    task = asyncio.create_task(loop())
    try:
        await asyncio.sleep(duration)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await api.close()


async def _run_ptb(base_url: str, duration: float) -> None:
    # Import the full legacy application so the baseline includes the same
    # PTB/telegram.ext/handler import cost that production pays today.  This
    # mode must be run from the old baseline tree; the production candidate no
    # longer declares PTB.
    try:
        from telegram import Bot
    except ImportError:
        Bot = None
    if Bot is None:
        raise RuntimeError(
            "ptb mode requires the legacy baseline environment with "
            "python-telegram-bot installed"
        )
    importlib.import_module("interactive-bot.__main__")

    bot = Bot(token=TOKEN, base_url=base_url)
    stop = asyncio.Event()

    async def loop() -> None:
        while not stop.is_set():
            try:
                await bot.get_updates(
                    offset=None, timeout=0, limit=20,
                    allowed_updates=["message", "callback_query"],
                )
            except Exception:
                pass
            await asyncio.sleep(0.05)

    task = asyncio.create_task(loop())
    try:
        await asyncio.sleep(duration)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await bot.shutdown()

    # Keep the import cost attributed to this process.
    del bot


def run_mode(mode: str, base_url: str, duration: float, warmup: float, interval: float) -> dict:
    started = time.perf_counter()
    if mode == "botapi":
        asyncio.run(_run_botapi(base_url, warmup))
    else:
        asyncio.run(_run_ptb(base_url, warmup))

    samples = []
    deadline = time.perf_counter() + duration
    while time.perf_counter() < deadline:
        value = pss_kb()
        if value is not None:
            samples.append(value)
        time.sleep(interval)

    return {
        "mode": mode,
        "window_seconds": round(time.perf_counter() - started, 2),
        "ru_maxrss_kb": rss_peak_kb(),
        "pss_samples_kb": samples,
        "pss_median_kb": int(statistics.median(samples)) if samples else None,
    }


def _ab(base_url: str, duration: float, warmup: float, interval: float) -> int:
    results = []
    for mode in ("ptb", "botapi"):
        process = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--mode", mode,
                "--base-url", base_url,
                "--duration", str(duration),
                "--warmup", str(warmup),
                "--interval", str(interval),
            ],
            capture_output=True,
            text=True,
        )
        if process.returncode != 0:
            print(process.stdout)
            print(process.stderr, file=sys.stderr)
            return 2
        result = json.loads(process.stdout.strip().splitlines()[-1])
        results.append(result)
        print(json.dumps(result, ensure_ascii=False))

    ptb = results[0]["pss_median_kb"]
    botapi = results[1]["pss_median_kb"]
    if ptb is None or botapi is None:
        print("inconclusive: PSS unavailable")
        return 2
    delta = ptb - botapi
    print(
        f"PSS median: ptb={ptb} kB botapi={botapi} kB delta={delta} kB "
        f"threshold={'PASS' if delta >= 8192 else 'FAIL'}"
    )
    return 0 if delta >= 8192 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--ab", action="store_true")
    parser.add_argument("--mode", choices=["botapi", "ptb"], default="botapi")
    parser.add_argument("--base-url", default=f"http://127.0.0.1:{MOCK_PORT}")
    parser.add_argument("--port", type=int, default=MOCK_PORT)
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--warmup", type=float, default=2.0)
    parser.add_argument("--interval", type=float, default=1.0)
    args = parser.parse_args(argv)

    if args.self_check:
        async def _check() -> None:
            BotAPI = importlib.import_module("interactive-bot.runtime.bot_api").BotAPI
            import httpx

            api = BotAPI(
                TOKEN,
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json={"ok": True, "result": []})
                ),
            )
            try:
                assert await api.get_updates(None) == []
            finally:
                await api.close()

        asyncio.run(_check())
        print("self-check ok: BotAPI getUpdates against mock transport")
        return 0

    if args.serve:
        stop = threading.Event()
        try:
            serve(args.port, stop)
        except KeyboardInterrupt:
            stop.set()
        return 0

    if args.ab:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), _Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            return _ab(f"http://127.0.0.1:{args.port}", args.duration, args.warmup, args.interval)
        finally:
            server.shutdown()
            server.server_close()

    result = run_mode(args.mode, args.base_url, args.duration, args.warmup, args.interval)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
