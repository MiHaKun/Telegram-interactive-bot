# Production hotfix — HTML entity escaping — 2026-11-29

## Decision

User instructed “热更新” after the HTML-escaping fix was verified on uk. Scope: deploy commit `8ca006c` on top of the already-live PTB-free runtime; no other changes.

## Release layout

- Host: `uk.zmal.top:7422`
- Previous live release (rollback target): `/root/telegram-bot-releases/20261128-1740-new` (commit `efbe36e`)
- New live release: `/root/telegram-bot-releases/20261129-1134-new` (commit `8ca006c`)
- Active path: `/root/Telegram-interactive-bot` symlink → new release
- Unit unchanged: `telegram-bot.service`, `WorkingDirectory=/root/Telegram-interactive-bot`, `ExecStart=/root/Telegram-interactive-bot/.venv/bin/python -m interactive-bot`, `MemoryMax=400M`

The staged tree contains the fixed source, a copy of `.env` (`0600`) and a copy of the previous release's frozen `.venv` (relocatable: its `python` symlink points at the shared uv interpreter and no `.pth` pins the old path). The SQLite file was produced by `sqlite3.Connection.backup()` from the live DB while the service was stopped.

## Cutover timeline (Asia/Shanghai)

- 11:33:25 — `systemctl stop telegram-bot`; `MainPID 17626` exited cleanly (`Deactivated successfully`).
- 11:33:25 — DB backed up into the new release: `PRAGMA integrity_check=ok`, users `238`, message_map `6`.
- 11:33:25 — symlink switched to `20261129-1134-new`; `systemctl start telegram-bot`.
- 11:33:25 — new `MainPID 19799`.

## Post-cutover verification

- `ActiveState=active`, `SubState=running`, `NRestarts=0`.
- cgroup `MemoryCurrent=22,958,080 B` (21.9 MiB), `MemoryPeak=23,195,648 B` (22.1 MiB).
- `journalctl -u telegram-bot --since 11:33:25`: no ERROR / exception / traceback (`grep -icE` → `0`); only stop/start lines.
- Exactly one `interactive-bot` process (`19799`); no duplicate worker.
- Live-path import check: `handlers.user._html_text("客服 <官方> 群")` → `客服 &lt;官方&gt; 群`.
- Telegram `getMe=kmizmal_bot`; `getWebhookInfo` URL empty, `pending_update_count=0`, no last error.

## Rollback

```bash
systemctl stop telegram-bot
rm -f /root/Telegram-interactive-bot
ln -s /root/telegram-bot-releases/20261128-1740-new /root/Telegram-interactive-bot
systemctl start telegram-bot
```

Rollback boundary: users/messages created after 11:33:25 are not in the `20261128-1740-new` SQLite snapshot. The PTB-era release `20261128-1740-old` remains the earlier rollback point.

## Known gaps

- Full 30-minute same-load full-application A/B still not run.
- Dedicated test-bot 24-hour acceptance still not run.
- The original HTML entity error was pre-existing (old release log contains 20+ occurrences since 2026-11-12); this hotfix removes it from the live runtime.
