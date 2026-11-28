# PTB-free runtime production cutover — 2026-11-28

## Decision

User instructed: “直接上线,炸了再回退” (deploy directly; roll back if it breaks), explicitly accepting the risk of skipping the planned full 30-minute A/B and dedicated test-bot 24-hour soak.

## Release layout

- Host: `uk.zmal.top:7422`
- Old release: `/root/telegram-bot-releases/20261128-1740-old` (the previous `/root/Telegram-interactive-bot` tree, including its frozen `.venv`)
- New release: `/root/telegram-bot-releases/20261128-1740-new` (branch `feat/ptb-dispatcher-rewrite`, commit `efbe36e`)
- Active path: `/root/Telegram-interactive-bot` is a symlink to the new release.
- Unit: `telegram-bot.service` is unchanged; `WorkingDirectory=/root/Telegram-interactive-bot`, `ExecStart=/root/Telegram-interactive-bot/.venv/bin/python -m interactive-bot`, `MemoryMax=400M`, `TimeoutStopSec` uses the systemd default (90s).

## Cutover timeline (Asia/Shanghai)

- 17:38:52 — old service stopped; `MainPID 12791` exited, `ActiveState=inactive`, `NRestarts=0`.
- 17:39:xx — old tree moved aside, candidate symlink installed.
- 17:39:24 — `telegram-bot.service` started; `MainPID=17626`.

## Pre-cutover data snapshot

- SQLite snapshot copied with `sqlite3.Connection.backup()` into the new release.
- `PRAGMA integrity_check`: `ok`
- users: `237`
- message_map: `6`
- `.env` copied from the old production tree (permissions `600`).

## Post-cutover verification

- `systemctl show`: `ActiveState=active`, `SubState=running`, `MainPID=17626`, `NRestarts=0`.
- Cgroup memory shortly after start: `29.4M` (max `400M`).
- `smaps_rollup` PSS: `41,224 kB`; `/proc/17626/status` RSS/HWM: `43,612 kB`.
- Two established TLS connections to Telegram API (`149.154.166.110:443`), consistent with long polling.
- `journalctl -u telegram-bot` since start: no ERROR/exception/traceback entries.
- `pgrep -f interactive-bot`: only the new `17626` process; old PID gone.
- Telegram `getMe`: username `kmizmal_bot`; `getWebhookInfo`: `url` empty, `pending_update_count=0`, no last error.

## Post-cutover 30-minute observation (2026-11-28 18:15 CST)

- Uptime: `36:22`; `MainPID=17626` unchanged, `NRestarts=0`, `ActiveState=active`.
- Cgroup: `MemoryCurrent=30,871,552 B` (29.4 MiB), `MemoryPeak=31,145,984 B` (29.7 MiB).
- Process: `VmRSS=43,612 kB`, `VmHWM=43,612 kB`, `Pss=41,226 kB`, `Threads=2`.
- No ERROR/exception/traceback entries in `journalctl` since the 17:39:24 start.
- Old production baseline cgroup from 2026-11-28 12:09 was `34,922,496 B`; the new runtime is lower in this idle sample, but this is not the planned same-load full A/B.

## Rollback procedure

If the new runtime fails:

```bash
systemctl stop telegram-bot
rm /root/Telegram-interactive-bot          # remove symlink only
ln -s /root/telegram-bot-releases/20261128-1740-old /root/Telegram-interactive-bot
systemctl start telegram-bot
```

The old release contains its original `.venv`, `.env`, assets and SQLite database. Note: messages/users created by the new runtime after cutover are not in the old SQLite snapshot unless separately copied; this is the expected rollback boundary.

## Known gaps

- Full 30-minute full-application A/B was not run before this direct cutover.
- Dedicated test-bot 24-hour acceptance was not run.
- Post-cutover 30-minute and 24-hour memory/behaviour samples still need to be collected.
