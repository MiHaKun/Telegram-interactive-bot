# PTB dispatcher baseline (snapshot)

- 记录日期：2026-11-28
- 基线快照：`perf/memory-trim` @ `2d3418c`（`docs(perf): 记录 2026-11-28 内存后续测量`）
- `origin/master`：`6097f4f`（PR #4 merge）
- PR #5（`perf/memory-trim` 的轻量 `TaskScheduler`）：**OPEN，未合并**。本轮明确以“PR #5 叠加基线”审查，不默认其已在线上。
- 本机测试环境：CPython 3.11.15、`python-telegram-bot` 22.8、HTTPX 0.28.1、uv 0.11.26（`uv.lock` 冻结）。
- 生产观测主机：`uk.zmal.top:7422`，系统时区 `Asia/Shanghai (CST, +0800)`；2026-11-28 12:09 采样 `telegram-bot.service`：`ActiveState=active`、`MainPID=12791`、`MemoryCurrent=34,922,496 B`。
- 采样/复测方法：沿用 `scripts/memory_probe.py` 与 `perf/README.md`；A/B 时同一解释器、同一 mock 数据、同一注入节奏，空闲长轮询下顺序采样。

## 锁定方式

- 夹具：`tests/fixtures/telegram_updates/*.json`，只保留实际使用的 Bot API 字段，固定 `update_id`、`message_id`、`date`、测试 bot 身份（`@unit_test_bot`）。
- 运行器：`tests.test_ptb_characterization.run_fixture(name) -> dict`。它把真实 JSON 交给 PTB `Update.de_json`，按 `interactive-bot/__main__.py:456-493` 注册的 handler 顺序路由，出站调用接到内存 fake Bot API，数据库读真实测试 SQLite。
- 测试：`uv run --frozen pytest -q tests/test_ptb_characterization.py` → **18 passed**（2026-11-28）。测试断言的是**当前行为**，已确认的正常行为进入黄金断言；缺陷只记录、不做“期望行为”断言。

## 现状分类

### 一、保持（新运行时必须一致）

- 私聊 `/start`：创建/读取 user 后回复欢迎语；管理员 `/start` 额外 `get_chat(ADMIN_GROUP_ID)` 并输出管理群提示。
- 私聊普通消息：先 `get_user_state` 验证码检查 → 频率限制 → `get_or_create_user` → 无话题则 `createForumTopic` + 新会话通知 + 名片；再 `copyMessage` 到管理群；首条消息与话题在一个事务写入映射。
- 回复：私聊回复按 `(user_id, user_chat_message_id)` 查 `message_map`，后台回复按 `group_chat_message_id` 查；映射只在本用户/本话题作用域命中。
- 相册：5 秒聚合；首条触发 job，后续消息只落 `media_group_message`；job 内按 `message_id` 升序 `copyMessages`，成功后批量写映射并清理暂存。
- 验证码：`vcode_` 命名空间；接受后 `mark_user_human`，错误后 `set_user_captcha_error`（2 分钟禁言）；回调消息处理完删除。
- 后台话题：`forum_topic_created` → `formn_status=opened`；`forum_topic_closed` → 通知用户并置 closed；`forum_topic_reopened` → 通知并置 opened；closed 状态下用户文本被拒绝。
- `/clear`：仅管理员；先删话题，再按 100 条分块 `deleteMessages`；`RetryAfter` 重试，`BadRequest` 记失败块；只删除成功块的映射。0/100/250 条夹具验证块大小为 0、[100]、[100,100,50]。
- `/broadcast`：仅管理员，必须回复一条消息；按 `BROADCAST_PAGE_SIZE=500` keyset 分页，`BROADCAST_MAX_PARALLEL=5`，令牌桶 20/s，`RetryAfter` 重试 3 次。
- 空 update 批次 / 未知 update 类型：当前 PTB 不报错、不产生业务副作用。

### 二、明确修复后再切换（Review Focus 已要求）

1. **相册 job 名重复**：`send_media_group_later` 生成 `sendmediagroup_{chat_id}_{target_id}_{direction}`，不含 `media_group_id`。同一聊天连续两个相册时，PTB `JobQueue` 按 name 替换前一个 job；夹具 `albums` 复现：第一组 `3201/3202` 的 `media_group_message` 行永久滞留、无映射，第二组 `3301/3302` 正常。
2. **`copyMessages` 部分成功**：`_send_media_group_later` 用 `zip(sents, media_group_msgs)` 配对；Telegram 可跳过不可复制消息导致返回数少于请求数，`zip` 会静默错配/截断，且随后删除整组暂存行。新运行时必须检测数量/ID，不确定时不猜对应关系、不建/删映射、不整组重发，保留源记录并记录脱敏诊断。
3. **验证码坏 data**：`callback_query_vcode` 直接 `query.data.split("_")[2]`；`vcode_` 会 `IndexError`。夹具 `vcode_missing_fields` 复现。
4. **异常被 runner 吞掉**：PTB `Application` 捕获 handler 异常并调用 `error_handler`（只 `logger.error`/`logger.debug`），更新在 PTB 看来已处理；新运行时需统一边界记录且明确不重试，才能把该更新视为终态。
5. **03:00 清理时区**：`TaskScheduler.run_daily` 用 `datetime.now()` 与 `datetime.combine(now.date(), at)`，即**进程本地时区**；`uk` 为 `Asia/Shanghai`，所以当前实际是本地 03:00（CST）。新运行时按此基线锁定，不得引入 UTC 漂移。
6. **并发排序**：`PERF_CONCURRENT_UPDATES` 默认 `0`，PTB 串行处理；开启后按 `concurrent_updates` 并发，`user_lock` 仅按 `user.id` 串行化，**同一后台话题多个管理员不共享锁**，顺序无保证。新运行时必须按 `(chat_id, thread_id)` 对后台方向串行。
7. **停止/确认语义**：PTB `run_polling` 在停止时可能已确认部分批次；新运行时以计划 §2 的“整批进入终态后才提高 offset”为准。这是明确的语义收紧，不是保持项。

### 三、待批准差异（实现时如需改变，必须记录并评审）

- 错误回包文本：`_forwarding_message_u2a`/`_forwarding_message_a2u` 的 `发送失败: {e}` 会把原始异常文本发给用户；计划要求“不得把未经清洗的 HTTPX 异常直接转给用户”，因此新运行时需要脱敏文案。此项属于待批准的正常路径差异。
- 验证码缺失 `from`/`callback message`/不可访问消息：当前实现抛异常或访问 `update.effective_user` 为 None；新运行时计划定义为显式忽略分支。该项属于异常边界，不是正常业务路径。

## 备注

- 本文件不记录任何 token、原始请求体、验证码或用户消息原文。
- 生产 24h 巡检最终数据、同机 PTB 完整基线 PSS 与处理 P95、生产峰值流量仍为计划 §1 的“待补充”，不在本任务伪造。

## 原型 Go/No-Go（Task 1, Step 5）

- 执行机：`uk.zmal.top`（与生产同一台），Python 3.11.18、PTB 22.8、HTTPX 0.28.1。
- 方法：`scripts/dispatcher_probe.py --ab --duration 20 --warmup 2 --interval 1`；两个独立子进程各自对 localhost mock `getUpdates` 保持长轮询。PTB 模式 import 完整旧应用（含 `telegram.ext`/handlers）；BotAPI 模式 import 最小 `runtime.bot_api`。
- 原始结果（2026-11-28）：
  - PTB 基线：`ru_maxrss=46,216 kB`，稳态 PSS 中位数 **36,197 kB**。
  - BotAPI 原型：`ru_maxrss=35,596 kB`，稳态 PSS 中位数 **25,857 kB**。
  - 差值：**10,340 kB（约 10.1 MiB）**，达到 §1 原型门槛（≥8 MiB）→ **GO**。
- 说明：本原型只验证传输层内存下限，不等于完整应用上线验收；Task 5 仍需完整 A/B。
