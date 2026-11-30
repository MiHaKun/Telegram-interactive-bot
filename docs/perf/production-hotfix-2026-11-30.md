# Production hotfix — JSON 5xx mapping — 2026-11-30

## Decision

User instructed “热更新” after commit `a1c34cb` (`bot_api._decode`: any 5xx → `TransientError`) passed on uk. Scope: deploy that commit on top of the live `20261129-1134-new` runtime; no other changes.

## Release layout

- Host: `uk.zmal.top:7422`
- Previous live release (rollback target): `/root/telegram-bot-releases/20261129-1134-new` (commit `8ca006c`)
- New live release: `/root/telegram-bot-releases/20261130-2214-new` (commit `a1c34cb`)
- Active path: `/root/Telegram-interactive-bot` symlink → new release
- Unit unchanged: `telegram-bot.service`, `MemoryMax=400M`

Staging copied `.env` (`0600`) and the previous release's frozen `.venv`; `log.txt` and `.codegraph` were excluded from the rsync (the 11-29 deployment had copied a stale worktree `log.txt` into production), so the new release starts with an empty own log.

## Cutover timeline (Asia/Shanghai)

- 22:13:56 — staged precheck: `502 JSON -> TransientError OK`.
- 22:13:56 — `systemctl stop telegram-bot`; previous `MainPID 19799` exited.
- 22:13:56 — SQLite `Connection.backup()` into new release: `integrity_check=ok`, users `238`, message_map `6`.
- 22:13:56 — symlink switched; `systemctl start telegram-bot`; new `MainPID 22547`.

## Post-cutover verification

- `ActiveState=active`, `SubState=running`, `NRestarts=0`.
- cgroup `MemoryCurrent=22,908,928 B` (21.8 MiB), `MemoryPeak=23,146,496 B` (22.1 MiB).
- `journalctl` since start: only the `Started telegram-bot.service` line; `grep -icE "error|exception|traceback"` → `0`.
- `/root/Telegram-interactive-bot/log.txt` → 0 bytes (fresh file, no stale content).
- Exactly one `interactive-bot` process (`22547`).
- Live decode check: `502 JSON -> TransientError OK`.
- Telegram `getMe=kmizmal_bot`; `getWebhookInfo` URL empty, `pending_update_count=0`, no last error.

## Rollback

```bash
systemctl stop telegram-bot
rm -f /root/Telegram-interactive-bot
ln -s /root/telegram-bot-releases/20261129-1134-new /root/Telegram-interactive-bot
systemctl start telegram-bot
```

Rollback boundary: users/messages created after 22:13:56 are not in the `20261129-1134-new` SQLite snapshot.

## Known gaps

- Full 30-minute same-load full-application A/B still not run.
- Dedicated test-bot 24-hour acceptance still not run.
