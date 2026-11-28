# PTB Dispatcher 重写实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在不改变客服机器人的正常业务行为和部署入口的前提下，从生产运行时移除 `python-telegram-bot`（PTB），用可复现的测量判断常驻内存收益是否值得上线。

**Architecture:** 两个长生命周期 HTTPX 客户端分别负责 `getUpdates` 与业务 API；本项目自行解析所需字段、分发更新、管理退出。新旧入口过渡期共用业务逻辑、SQLite 和有界缓存；验证一致后，新运行时独立生产安装，旧 PTB 发布包用于回滚。

**Tech Stack:** Python ≥3.11（对比实验固定同一 CPython 3.11 构建）、HTTPX 0.28.1（开工核对锁）、`asyncio`、标准库 `sqlite3`、uv、systemd、pytest。

**Spec:** [上一轮内存设计（§4 方案 C）](../specs/2026-11-27-memory-optimization-design.md)；本计划下方的范围、接口与验收条款补充该方案，以本计划明确的新范围为准。

**状态：** 2026-11-28，方案 2 与长轮询范围已确认；本文是实施前审查稿，不授权上线。调研快照为 `perf/memory-trim @ 2d3418c`，其中包含 PR #5 的轻量调度器；开工先核实 `origin/master` 和 PR #5 是否合并，未合并就明确记录叠加基线并分开审查，不默认它已在线上。

## Global Constraints

- **保留 `getUpdates` 长轮询，不新增 Webhook、HTTP 监听、端口、反向代理或公网接收地址。** 同一 token 同时只能有一个实际轮询者。新代码不调用 `setWebhook`、`deleteWebhook`，不丢弃积压更新；发现现有 Webhook 或 409 冲突时退出并报警，不自动改配置抢占。
- 保留 `uv run --frozen --no-dev python -m interactive-bot` 和现有 Docker 入口、systemd/`.env` 配置方式、SQLite/WAL 文件及业务表、用户状态与缓存；本期不改 schema、不新增常驻进程、不引入队列服务、不改 Python 版本或生产并发开关。保留现有命令权限、文案、媒体和回复语义。
- 在 `uk`（`ssh uk.zmal.top -p 7422`）做对比测试；用独立工作目录、测试 token/测试群、合成或脱敏 SQLite 副本。不得对生产用户发测试广播、执行 `/clear`、启动同 token 双实例或复制生产密钥。
- 不把 PTB 类型、私有 API 或安装目录改写带入新运行时；不构建通用 Telegram SDK。旧发布包回滚不依赖在生产现场重新解析依赖。

## 1. 取舍、基线与验收门槛

| 路线 | 取舍 |
| --- | --- |
| 只换轮询和分发，保留 PTB 类型及客户端 | 改动更小，但仍保留 PTB 模型导入成本；不是这轮最终目标，可作为过渡验证手段。 |
| **选定：HTTPX + 最小数据模型和 dispatcher，复用 SQLite 与 asyncio 调度** | 能实际移除 PTB；代价是必须逐项验证 Telegram 参数、更新确认、权限与作业生命周期。 |
| 保留 PTB，仅延迟导入或继续微调 | 维护风险低，但之前移除 APScheduler 仅显示小幅启动峰值改善；如果新运行时不达门槛，保留这条路线。 |

历史实测（不是本次 A/B）：上一版生产约 `VmRSS=48,432 kB`、cgroup `anon=34,082,816 B`、`MemoryCurrent=34,918,400 B`；移除 APScheduler 的分支记录了未实际轮询时完整入口 `ru_maxrss` 约 `44,816 → 43,300 kB`。两类数据口径和版本不同，不相减推算节省量。复测流程见[历史内存采样说明](../../perf/README.md)。

| 层级 | 拟定门槛（开工时冻结；不达标不切流） |
| --- | --- |
| 原型去留 | 同一台 `uk`、同一解释器、同一 mock 数据与空闲长轮询状态，分开顺序跑 5 轮；最小原型的稳态 PSS 中位数至少低 **8 MiB** 才继续。原型与完整应用覆盖范围不同，这一步不是上线验收。 |
| 真正节省内存 | 完整应用同负载 A/B；候选版空闲 30 分钟 PSS 中位数比**当时最佳 PTB 基线**至少低 **8 MiB**，且候选 `VmRSS` 中位数目标 **≤40 MiB**。同时记录 cgroup `anon`/`MemoryCurrent` 与 `VmHWM`；不得用共享页或启动峰值替代常驻 PSS。 |
| 故障与性能 | 六类业务夹具的路由、Bot API 调用和 DB 结果无未批准差异；合成负载 10 updates/s × 10 分钟无积压持续增长、预期成功的更新零失败，文本和回复处理 P95 不高于同轮 PTB 基线 **110%**（生产真实流量未知，先采样）。至少包含突发、429、超时与 SIGTERM 场景。 |
| 持续稳定 | 测试 token 24h、5 分钟间隔采样，首末完整小时 RSS 中位数增加 **≤3,000 kB**，采样 PID 不变、零 OOM、零意外重启和轮询冲突；上线后重复这套检查，另保留 30 分钟早期观测窗口。 |

**待补充：** 开工时的主分支/PR #5 合并状态、所用 CPython/HTTPX 版本及 Git SHA；原生产 24h 内存巡检的最终数据；同机 PTB 完整基线 `PSS` 与处理 `P95`；生产峰值流量；测试 bot、测试群与运维负责人；上线窗口和可接受的停机时间。未实测值不能写作已达标。

## 2. 接口与行为约定

| 模块（拟新增，除非标明） | 职责与接口 |
| --- | --- |
| `interactive-bot/runtime/models.py` | `parse_update(raw: Mapping[str, object]) -> UpdateEvent`；小型 `slots` 数据结构，仅暴露 `update_id`、消息/回调、身份、会话/话题、回复 ID、媒体组、caption 与所用 entities；不要递归解码被回复消息的完整对象。 |
| `interactive-bot/runtime/bot_api.py` | `BotAPI.call(method: str, payload: Mapping[str, object], *, upload: Path \| None = None) -> object`；`BotAPI.get_updates(offset: int \| None, *, timeout: int = 25, limit: int = 20) -> list[dict[str, object]]`；错误类 `BadRequest`、`RateLimited`（`retry_after: float`）、`Conflict`、`AuthError`、`TransientError`、`BotAPIError`。生产固定官方 HTTPS 地址；借助注入的 HTTPX transport 测试。 |
| `interactive-bot/runtime/dispatcher.py` | `select_route(event: UpdateEvent, *, bot_username: str, admin_group_id: int) -> Route \| None`；`Dispatcher.dispatch(event: UpdateEvent) -> None`。路由是纯函数；权限继续在业务命令 handler 检查。 |
| `interactive-bot/runtime/polling.py` | `Poller.run(stop: asyncio.Event) -> None`；只负责取更新、调度已收到的批次以及确认、退避和停止。不实现业务重试。 |
| `interactive-bot/runtime/context.py`、`interactive-bot/runtime/runner.py` | 小型业务上下文（`bot`、`job_queue`、可选 `job`）；`run_bot() -> int` 负责 `getMe`、启动调度、健康记录、接收 SIGTERM/SIGINT 与关闭资源。 |
| `interactive-bot/__main__.py`、`interactive-bot/handlers/user.py`、`interactive-bot/utils.py`（修改） | 保持 CLI 入口；业务函数换成共享上下文与类型，移除对 `telegram.ext`、对象绑定的 `reply_*` 和 PTB 错误的依赖。提取业务传输端口时保持 Bot API/DB 调用顺序。 |
| `interactive-bot/services/task_scheduler.py`、`interactive-bot/services/update_processor.py`（复核/最小修改） | 复用 asyncio 调度器、已有用户锁和广播限流；验证调度器没有跨媒体组合并/替换、关停泄漏或时区漂移。SQLite repository、schema 不变。 |

**路由：** `allowed_updates` 固定 `message`、`callback_query`。私聊 `/start`；指定后台群 `/clear`、`/broadcast`；相应聊天普通消息双向转发，后台话题创建/关闭/重开仍是一类消息。命令以 PTB 基线的首个 `bot_command` entity 和发送目标为准：覆盖参数、`/start@本机器人`（用户名忽略大小写）、`/start@其他机器人`、未知命令、仅有 `/` 文本与 caption entity，不能用 `startswith('/')` 替代。验证码只认 `vcode_` 命名空间，校验字段完整、发送人与绑定 ID 匹配；缺 `from`、缺 callback message、不可访问消息和其他群走显式分支，不能进入管理员命令或写他人状态。业务正常路径无文本改动；异常边界的差异在 Task 0 单独做基线记录及评审。

**更新确认：** 每次最多 20 条、只持有一批；默认串行。保留 `PERF_CONCURRENT_UPDATES` 的 `0` 默认值和配置读取语义；开启后批内并发取配置与批大小较小者。同一键按 `update_id` 有序；私聊和验证码以用户为键，后台话题命令/消息以 `(chat_id, thread_id)` 为键。跨私聊与后台方向仍使用既有业务锁，不承诺全局顺序。Telegram 在**收到**更高 offset 的请求时即确认旧更新，并非等响应返回。因此只在当前批次全部进入终态后，才允许下一次请求传 `max(update_id)+1`。终态是业务完成、显式忽略，或业务错误被统一边界记录且明确不再重试；取消、未执行和 dispatcher 自身故障不算终态。合法 ID 的坏载荷单条记录后忽略；无合法 ID 的坏批次先整批验证、拒绝分发，不为该批提高 offset，按协议错误退避告警。收到有效空批次后清掉本地 offset；不跨重启持久化，同批按 ID 去重，不依赖 ID 连号。停止时不另开确认请求；可能重收尚未确认但已产生副作用的更新，**不保证恰好一次**，不得吞掉此风险或盲目重试发送、建话题、删除和整批业务。

**恢复与错误分类：** `getUpdates` 服务端等待 25 秒、HTTP 读取超时 35 秒，其他阶段按现有配置；网络/超时/5xx 使用有抖动的 `1 → 2 → 4 → … → 30 s` 退避，429 优先遵从 `retry_after`，有效响应重置退避。退避可被停止信号中断。启动用只读 `getWebhookInfo` 查验无 Webhook。启动身份校验或轮询中的 401/403、409 或不可恢复配置错误导致非零退出；单次业务请求中用户屏蔽机器人等 403 只算该次业务失败，不停整个服务。

**API 与数据：** `getMe`、`getChat`、`createForumTopic`、`copyMessage(s)`、`sendMessage/Photo/Contact`、`getUserProfilePhotos`、`answerCallbackQuery`、`deleteMessage(s)/deleteForumTopic` 是活动用例；其他辅助方法仅在调用点证明确有需要时移植。用 Bot API 的 `reply_parameters` 对象传回复锚点；普通请求走 JSON、验证码本地图片走 multipart（已有 `file_id` 时仍走 JSON），HTML 动态字段转义并按 UTF-16 解析 entities，不能破坏已有可信配置文案。响应中的可选字段按实际使用解析。日志禁止记录 URL 中的 token、请求体、验证码和原消息；不得把未经清洗的 HTTPX 异常直接转给用户。

## Review Focus

1. **确认与关停（T2/T4）**：响应已送达或副作用已执行但尚未确认时崩溃；不得丢弃后续未执行更新或自动重放危险写操作。
2. **权限与归属（T3）**：同名命令发给其他机器人、命令在错群、他人验证码、缺 sender、私聊消息编号碰撞时，不能跨用户、跨话题转发或删消息。
3. **Telegram 部分成功（T1/T3）**：`copyMessages` 可跳过原消息，少返回时不能用 `zip` 错配；`/clear` 部分批次失败只删除成功批次对应的映射。
4. **并发和调度（T4）**：相同源/目标的两个不同相册不得互相取消；同话题多管理员更新保持顺序；失败的每日清理不会让后续日期永久停跑。
5. **真实性（T5/T6）**：不能只测 import 峰值、不能混测不同 Python 或把共享页当净收益；候选故障可回到完整旧发布包且不覆盖新 DB。

## 3. 实施任务与排期

按工程日估算：T0–T1 约 2 天，T2–T3 约 3 天，T4–T5 约 3 天，T6 另需两个先后发生的 24 小时观察窗口（测试、生产）。负责人和实际起始日待补充。每个任务独立提交；先在未实现时运行到失败，再实现并运行到通过。

### Task 0：锁定 PTB 基线与行为夹具（第 1 天）

**Files:**
- Create: `tests/fixtures/telegram_updates/`、`tests/test_ptb_characterization.py`、`docs/perf/dispatcher-baseline.md`
- Modify: 无（现有 PTB 入口只作为参照，不在本任务改业务代码）

**Interfaces:**
- Consumes: 当前 PTB 入口 `interactive-bot/__main__.py:456-493`、`interactive-bot/handlers/user.py`、`interactive-bot/utils.py`、`db/repository.py` 的 DTO 契约。
- Produces: 脱敏 Bot API JSON 夹具、`tests.test_ptb_characterization.run_fixture(name: str) -> dict[str, object]`、`docs/perf/dispatcher-baseline.md` 中的基线 commit/环境/采样方法。

- [ ] **Step 1: 建立脱敏夹具。** 创建 `/start`、普通文本、回复、两组相册、验证码接受/错误/他人/缺字段、话题关闭/重开、`/clear` 的 0/100/250 条、授权/越权广播。每个 JSON 只保留实际用到的字段；固定随机数、时钟和测试 bot 身份。
- [ ] **Step 2: 写 characterization 测试。** 用真实 JSON 经 PTB `Update` 和现有路由入口，出站接 fake Bot API；断言 API 方法/参数顺序、给用户的回包和数据库行级变化，不只断言 PTB 对象被构造。
- [ ] **Step 3: 运行并锁定基线。**

Run: `uv run --frozen pytest -q tests/test_ptb_characterization.py`
Expected: PASS；任何正常行为差异先记录为待评审，不能直接写进黄金输出。

- [ ] **Step 4: 记录现状与差异。** 在 `docs/perf/dispatcher-baseline.md` 记录 scheduler 重复 job name、03:00 实际时区、`copyMessages` 原有配对方式、异常是否被 runner 吞掉、并发排序现状；把“保持”“明确修复后再切换”“待批准差异”分开。
- [ ] **Step 5: 提交。**

```bash
git add tests/fixtures/telegram_updates tests/test_ptb_characterization.py docs/perf/dispatcher-baseline.md
git commit -m "test: characterize PTB dispatcher baseline"
```

### Task 1：实现最小 HTTP 客户端，做 Go/No-Go 原型（第 2 天）

**Files:**
- Create: `interactive-bot/runtime/bot_api.py`、`tests/test_bot_api.py`、`scripts/dispatcher_probe.py`
- Modify: 无

**Interfaces:**
- Consumes: Bot API HTTPS 地址、现有 `HTTP_POOL_SIZE` 默认 8 和超时配置；测试注入 HTTPX transport。
- Produces: `BotAPI.call(method: str, payload: Mapping[str, object], *, upload: Path | None = None) -> object`、`BotAPI.get_updates(offset: int | None, *, timeout: int = 25, limit: int = 20) -> list[dict[str, object]]`；错误类 `BadRequest`、`RateLimited`（`retry_after: float`）、`Conflict`、`AuthError`、`TransientError`、`BotAPIError`。

- [ ] **Step 1: 写失败测试。** 在 `tests/test_bot_api.py` 写 `test_copy_reply_wire_payload`（JSON 使用 `reply_parameters` 且保留 `message_thread_id`）、`test_photo_path_uses_multipart_but_file_id_uses_json`、`test_rate_limit_and_conflict_mapping`（429 保留 `retry_after`，409 单独分类且异常文本不含 token），另测非 JSON 502、401、明确 `ok:false` 与缺字段。
- [ ] **Step 2: 运行确认失败。**

Run: `uv run --frozen pytest -q tests/test_bot_api.py`
Expected: FAIL because `BotAPI` does not exist.

- [ ] **Step 3: 实现客户端。** 各一个复用的轮询池和业务池，轮询池 `max_connections=1`，业务池使用 `HTTP_POOL_SIZE` 默认 8；所有返回体先验证协议形状再取业务字段；文件句柄在请求完成或取消后关闭；不自动重试写请求。
- [ ] **Step 4: 运行确认通过。**

Run: `uv run --frozen pytest -q tests/test_bot_api.py`
Expected: PASS.

- [ ] **Step 5: 在 uk 做原型 A/B。** 用独立候选进程与同样保持长轮询的 PTB 基线，分别记录启动峰值和热稳态 PSS。若原型达不到 §1 的 8 MiB 门槛，交付反证并停止迁移，不把原型切到线上。
- [ ] **Step 6: 提交。**

```bash
git add interactive-bot/runtime/bot_api.py tests/test_bot_api.py scripts/dispatcher_probe.py
git commit -m "feat: add minimal Telegram Bot API client"
```

### Task 2：实现最小 Update 解析和有界轮询（第 3 天）

**Files:**
- Create: `interactive-bot/runtime/models.py`、`interactive-bot/runtime/polling.py`、`tests/test_update_models.py`、`tests/test_polling.py`
- Modify: `interactive-bot/runtime/bot_api.py`（只补轮询所需参数，不改 §2 契约）

**Interfaces:**
- Consumes: `BotAPI.get_updates` 返回的 `list[dict[str, object]]`；`RateLimited`、`Conflict`、`AuthError`、`TransientError`。
- Produces: `parse_update(raw: Mapping[str, object]) -> UpdateEvent`；`Poller.run(stop: asyncio.Event) -> None`；`UpdateEvent` 暴露 `update_id`、消息/回调、身份、会话/话题、回复 ID、媒体组、caption、entities。

- [ ] **Step 1: 写确认测试。** `test_offset_advances_only_after_batch`：输入 ID 51、55，阻塞第二条，看不到任何新请求；释放后 offset 为 56。`test_empty_poll_clears_confirmed_offset`：带 offset 得到空批次后，下一次不传 offset 并接收较小的新 ID。
- [ ] **Step 2: 写解析与错误测试。** `test_invalid_id_rejects_entire_batch`（含一个有效事件时也没有出站副作用、不提高 offset）、`test_unknown_kind_with_valid_id_is_terminal`、`test_retry_after_backoff_reset_and_fatal_conflict`、`test_stop_during_poll_never_acknowledges_unhandled_updates`；用假时钟和脚本化 transport，不访问真实网络。
- [ ] **Step 3: 运行确认失败。**

Run: `uv run --frozen pytest -q tests/test_update_models.py tests/test_polling.py`
Expected: FAIL because parser/poller do not exist.

- [ ] **Step 4: 实现解析和轮询。** 按 §2 实现 offset 确认、退避、停止和更新形状校验；前期串行，T4 接入有界并发。缺字段不得把异常传播到下一条更新。
- [ ] **Step 5: 运行确认通过。**

Run: `uv run --frozen pytest -q tests/test_update_models.py tests/test_polling.py`
Expected: PASS.

- [ ] **Step 6: 提交。**

```bash
git add interactive-bot/runtime/models.py interactive-bot/runtime/polling.py tests/test_update_models.py tests/test_polling.py
git commit -m "feat: add bounded long-poll loop"
```

### Task 3：替换路由和业务适配，做新旧差分（第 4–5 天）

**Files:**
- Create: `interactive-bot/runtime/dispatcher.py`、`interactive-bot/runtime/context.py`、`tests/test_dispatcher_parity.py`
- Modify: `interactive-bot/__main__.py`、`interactive-bot/handlers/user.py`、`interactive-bot/utils.py`、`scripts/perf_probe.py`

**Interfaces:**
- Consumes: Task 0 的夹具、Task 1 的 `BotAPI`、Task 2 的 `parse_update`/`UpdateEvent`、现有 `db.repository` 与 `run_db`。
- Produces: `select_route(event: UpdateEvent, *, bot_username: str, admin_group_id: int) -> Route | None`；`Dispatcher.dispatch(event: UpdateEvent) -> None`；业务 handler 改为接受共享 `BotContext`，不再依赖 `telegram.ext`。

- [ ] **Step 1: 写路由和业务差分测试。** `test_route_matrix_matches_ptb_for_commands_and_chat_types`、`test_invalid_callback_cannot_change_other_user_state`、`test_reply_mapping_is_scoped_to_user`、`test_first_album_reuses_persisted_thread`、`test_album_partial_result_never_creates_wrong_maps`、`test_clear_keeps_failed_chunks`、`test_broadcast_authorization_and_retry`；同时保留现有 pytest 回归，不改为只验证 mock 被调用。
- [ ] **Step 2: 运行确认失败。**

Run: `uv run --frozen pytest -q tests/test_dispatcher_parity.py tests/test_forwarding.py tests/test_concurrency_and_broadcast.py tests/test_user_state.py`
Expected: FAIL for missing dispatcher/business adapter.

- [ ] **Step 3: 实现路由与适配。** 旧 PTB 入口用适配器消费同一业务接口；新入口使用 `UpdateEvent` 和 `BotAPI`。正常路径逐条对比出站语义与数据库结果。媒体组输入按严格升序消息 ID 发送；若 `copyMessages` 返回条数不等或 ID 不可信，不猜对应关系、不创建或删除任何映射、不整组重发，保留源记录并记录脱敏诊断和人工处置；这是待评审的异常路径修复，不能悄悄改正常相册逻辑。
- [ ] **Step 4: 运行专项和全量测试。**

Run: `uv run --frozen pytest -q tests/test_dispatcher_parity.py tests/test_forwarding.py tests/test_concurrency_and_broadcast.py tests/test_user_state.py && uv run --frozen pytest -q`
Expected: PASS with no unapproved behavior differences.

- [ ] **Step 5: 提交。**

```bash
git add interactive-bot/runtime/dispatcher.py interactive-bot/runtime/context.py interactive-bot/__main__.py interactive-bot/handlers/user.py interactive-bot/utils.py tests/test_dispatcher_parity.py scripts/perf_probe.py
git commit -m "feat: add dispatcher and business adapter"
```

### Task 4：接入调度和服务生命周期（第 6 天）

**Files:**
- Create: `interactive-bot/runtime/runner.py`、`tests/test_runtime_lifecycle.py`
- Modify: `interactive-bot/services/task_scheduler.py`、`interactive-bot/services/update_processor.py`、`interactive-bot/__main__.py`

**Interfaces:**
- Consumes: Task 1–3 的 `BotAPI`、`Poller`、`Dispatcher`、`BotContext`；现有 `TaskScheduler`、用户锁和广播限流。
- Produces: `run_bot() -> int`，负责 `getMe`、`getWebhookInfo`、调度启动、SIGTERM/SIGINT 排空和资源关闭；过渡期 `BOT_RUNTIME=lite` 只切换入口，不改业务。

- [ ] **Step 1: 写生命周期和调度测试。** `test_two_albums_for_same_chats_are_not_replaced`、`test_same_topic_order_and_bounded_workers`（不同用户可并行、同话题多管理员有序）、`test_concurrent_batch_does_not_confirm_past_unfinished_update`（55 先结束、51 未结束时不发送 offset 56）。
- [ ] **Step 2: 写关停与定时测试。** `test_daily_cleanup_rearms_after_failure`、`test_signal_shutdown_drains_started_work_and_closes_clients`（取消等待中的长轮询、不再启动未执行更新、不发最终确认）；用可控时钟断言验证码 60 秒删除、相册 5 秒发送。
- [ ] **Step 3: 运行确认失败。**

Run: `uv run --frozen pytest -q tests/test_task_scheduler.py tests/test_runtime_lifecycle.py tests/test_polling.py`
Expected: FAIL for missing lifecycle wiring.

- [ ] **Step 4: 接入调度。** 媒体组 job key 含方向、源/目标和媒体组 ID；仅按原开关调度清理，03:00 时区按 Task 0 实测的基线锁定。启动检查 `getMe` 和 `getWebhookInfo`，Webhook URL 非空则报错退出，不对外写配置。
- [ ] **Step 5: 接入退出顺序。** 停拉取、停止启动新更新、对已开始的 handler/在途短任务给最长 20 秒预算，再取消清理休眠与剩余作业，等待已下发的 DB 工作退出后关闭 SQLite，并关闭两个 HTTP 客户端。停止时不确认新一批，验证 systemd 的 `TimeoutStopSec` 大于实测排空上界。常规切换等相册/广播结束，意外中断记录可核对的分批结果；不自动为中断任务生成重发作业。
- [ ] **Step 6: 运行确认通过并提交。**

Run: `uv run --frozen pytest -q tests/test_task_scheduler.py tests/test_runtime_lifecycle.py tests/test_polling.py`
Expected: PASS. 用本地 mock 和 uk 测试 token 验证启动、SIGTERM 和重启。

```bash
git add interactive-bot/runtime/runner.py interactive-bot/services/task_scheduler.py interactive-bot/services/update_processor.py interactive-bot/__main__.py tests/test_runtime_lifecycle.py
git commit -m "feat: wire runtime lifecycle and scheduling"
```

### Task 5：移除生产 PTB 依赖与完整 A/B（第 7–8 天）

**Files:**
- Modify: `pyproject.toml`、`uv.lock`、`interactive-bot/__main__.py`、`tests/`、`.github/workflows/ci.yml`、`scripts/smoke_test.py`、`scripts/perf_probe.py`、`scripts/dispatcher_probe.py`、`deploy/README.md`、`docs/perf/README.md`
- Create: `docs/perf/dispatcher-ab.json`

**Interfaces:**
- Consumes: Task 0–4 通过后的新运行时；旧 PTB 发布包作为外部回滚，不将其导入生产候选。
- Produces: 无 PTB 的生产依赖链、干净环境启动结果、同机 A/B 原始样本与 `docs/perf/dispatcher-ab.json`。

- [ ] **Step 1: 写无 PTB 测试。** `test_production_runtime_imports_without_ptb` 在干净 `--no-dev` 环境用 `importlib.util.find_spec('telegram') is None` 并启动 mock 轮询入口；现有配置及数据表保持一致。不要只断言 `sys.modules` 尚未 import。
- [ ] **Step 2: 运行确认失败。**

Run: `uv run --frozen pytest -q -k production_runtime_imports_without_ptb`
Expected: FAIL while `pyproject.toml` still declares PTB.

- [ ] **Step 3: 移除依赖并更新锁。** 删除 `python-telegram-bot`，保留 HTTPX 及现有运行依赖；更新 `pyproject.toml`/`uv.lock`；仅在 Task 0–4 通过后移除过渡开关。黄金结果使用已审查的静态夹具，PTB 对照测试可在单独旧基线环境运行。
- [ ] **Step 4: 执行完整验证。**

Run: `uv lock --check && uv sync --frozen && uv run --frozen pytest -q && uv run --frozen python scripts/smoke_test.py && uv run --frozen python scripts/perf_probe.py --self-test`
Expected: all exit 0. 另用独立环境验证 `uv sync --frozen --no-dev` 与无 PTB 启动；检查 systemd 单元及容器入口未改。Docker 构建不在内存紧张宿主上强跑，如无安全环境则记为待补充。

- [ ] **Step 5: 做同机 A/B。** 在 uk 用两个锁定的独立目录、同一业务数据快照、同一 mock 响应和注入节奏，旧/新顺序交替采样；先 2 分钟预热，再 30 分钟每分钟读 `smaps_rollup`（PSS）、`/proc/<pid>/status`（RSS/HWM），同等 cgroup 记录 `anon` 与 `memory.current`；单独运行 10 updates/s × 10 分钟，记录用户可见转发延迟、poll RTT、更新速率/积压、重试、处理失败及忙时峰值。没有相同负载和解释器的测量不进入比值。
- [ ] **Step 6: 检查门槛并提交。**

Run: 检查 §1 的内存、业务与性能门槛；不达标就停止迁移并记录反证。

```bash
git add pyproject.toml uv.lock interactive-bot scripts tests .github/workflows/ci.yml deploy/README.md docs/perf
git commit -m "build: remove PTB from production runtime"
```

### Task 6：测试机器人验收、生产切换和回滚（单独确认上线窗口）

**Files:**
- Create: `docs/perf/production-cutover-2026-11-28.md`（上线后填写实际日期）
- Modify: 无（只改部署状态与记录，不改代码）

**Interfaces:**
- Consumes: Task 0–5 的通过结果、旧/新发布目录及各自冻结 venv、当前 SQLite 一致性快照。
- Produces: 测试 bot 24h 证据、生产切换/回滚记录、上线后 30 分钟与 24h 指标。

- [ ] **Step 1: 测试 bot 验收。** 在 uk 用专用测试 bot + 管理测试群完成文本、回复、话题、图片/相册、验证码、`/clear` 与小规模广播；模拟断网、429 和 SIGTERM，跑满 24h。证据包含最长无进展时间、内存趋势、积压和冲突；不满足任一硬门槛就不切换。
- [ ] **Step 2: 预发布演练。** 准备新/旧发布目录和各自冻结 venv，记录 SHA/环境，备份配置与 SQLite 一致性快照，演练同一副本前进和回滚，`PRAGMA integrity_check` 为 `ok`。生产预检确认无 active Webhook、无大广播或未发完相册，无需重新导入 pickle、无需 schema 或 unit 重写。
- [ ] **Step 3: 按窗口切换。** 停旧实例并确认 PID 退出，再启动新实例；不得双跑生产 token，不使用 `drop_pending_updates` 或负 offset。用 `systemctl show telegram-bot -p ActiveState -p MainPID -p NRestarts -p MemoryCurrent`、`journalctl -u telegram-bot --since <上线时间>` 和经脱敏的测试业务确认就绪。保留 30 分钟与 24h 指标，区分进程 RSS、PSS 与 cgroup。
- [ ] **Step 4: 记录回滚条件。** **立即回滚：** 错发/跨用户、权限回归、掉更新且不能解释、正常业务失败、重复 409/意外重启；内存或 P95 门槛不达标则不继续放量。回滚时先停新实例，再切旧代码和旧 venv 并用**当前** SQLite 启动，检查转发和账号状态；只有数据确实损坏时才在保留事故现场、评估新写入损失后考虑恢复备份。记录切换前后队列状态、已知可能重复的更新与恢复时长。
- [ ] **Step 5: 提交验收记录。**

```bash
git add docs/perf/production-cutover-2026-11-28.md
git commit -m "docs: record dispatcher cutover and rollback evidence"
```

## 4. 观测口径与参考

- 计数：`poll_ok`、`poll_retry`（按类别）、`poll_conflict`、`updates_received/ignored/failed`、批次深度、未确认数、调度作业数、`memory.events` OOM/重启。空闲健康以成功的空轮询仍在发生为准；不要以无业务消息时间判断服务停摆。日志复用现有采样方式，不添加常驻监控服务。
- 来源：[Telegram `getUpdates`](https://core.telegram.org/bots/api#getupdates)、[Telegram `Update`](https://core.telegram.org/bots/api#update)、[`copyMessages` 跳过不可复制的消息](https://core.telegram.org/bots/api#copymessages)、[Telegram 请求格式及错误包](https://core.telegram.org/bots/api#making-requests)、[HTTPX 0.28.1 异步客户端](https://github.com/encode/httpx/blob/0.28.1/docs/async.md)、[HTTPX 0.28.1 超时](https://github.com/encode/httpx/blob/0.28.1/docs/advanced/timeouts.md)。
- **交付物：** 逐任务可审查的提交、行为差分结果、原始 A/B 样本与失败记录、uk 测试验收、上线/回滚清单。首先审查本计划；实施与生产部署不是本轮文档交付的一部分。
