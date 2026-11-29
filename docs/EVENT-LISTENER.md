# 门下事件常驻消费者 `collectors/event_listener.py`

需求（Charlie 2026-11-29）：门下 App 点「更新」后秒级开跑，不再「排队中」10–15 分钟。
原链路：`approvals.py scan`（launchd `com.charlie.menxia-approvals`，5 分钟）入台账 → `approval_runner.py`（Hermes cron，10 分钟）接单，两段轮询叠加。

## 做法

服务端新增长轮询端点 `GET /api/v1/runner/events?after=&wait=25`（mxa_ 鉴权，设计见 menxia-service `docs/RUNNER-EVENTS.md`）。
本进程常驻（launchd KeepAlive，模板 `launchd/com.charlie.menxia-events.plist`），一直挂着长轮询；收到 `refresh.requested` / `decision.created(approve)`：

1. `approvals.py scan` —— 与 launchd 兜底同一条入账路径；
2. `approval_runner.py --only <台账 key>` —— 同一个 `autoexec.lock`、同一个 claim CAS；`--only` 只限制「开新单时考虑哪张」，在办单照常续办。
   跑完读台账：已接单 → 完成；仍 pending 且 `autoexec.lock` 被占（兜底 cron 正在跑）→ 每 10 秒重试，最多 12 次；仍 pending 但锁空闲 → 不合格 / 有在办单 / 日上限 / 未启用，留给兜底。

**兜底轮询不动。** 本进程只是加速器：挂了、断网、漏事件，最迟按原 5+10 分钟处理。

## 幂等与并发（为什么不会双跑）

| 场景 | 保证 |
| --- | --- |
| 同一事件重复到达（游标重放、重启） | 状态文件 `seen` 记最近 500 个台账 key，命中跳过；不依赖它也安全，见下两行 |
| 与 launchd scan 同时入账 | `approvals.ledger()` 文件锁 + 幂等键（`refresh_key` / `service_key`），第二次 = dup |
| 与 cron runner 同时接单 | `autoexec.lock` 非阻塞锁（全局并发 1）+ 台账锁内 claim CAS（pending 且无 autoexec → executing） |
| 服务端 PATCH running 重放 | 服务端同状态重放幂等 |

游标在一批事件处理完后才原子写入状态文件（至少一次投递；重复由上表去重）。

## 失败处理

- 网络错误 / 5xx / 429：指数退避 1s, 2s, 4s… 封顶 `--max-backoff`（默认 300s），±20% 抖动，成功一次归零；失败期间游标不动。
- 401（令牌缺失 / 作废）：按封顶间隔重试并写日志（不退出，避免 KeepAlive 崩溃循环）。
- 400（游标被拒，如服务换了签名密钥）：丢弃游标从「现在」重来；缺口由兜底 scan 补。
- 单条处理异常：记日志，不堵后续事件和游标。

## 文件

| 路径 | 说明 |
| --- | --- |
| `~/.local/state/menxia-approvals/event_listener.json` | 游标 + 最近处理过的 key（`$MENXIA_EVENTS_STATE` 可改） |
| `~/.config/menxia-service/runner.token` | 与 approvals.py 共用的 mxa_ 令牌（`--token-file` 可改） |
| `~/Library/Logs/ai-home/menxia-events.log` | launchd stdout/stderr |

## 已知限制

- runner 由本进程触发时，它打印的「门下更新：开始 …」只进 `menxia-events.log`，不经 Hermes cron 的输出通道推送给 Charlie；
  后续阶段（完成 / 卡住）仍由 cron 那一轮输出。需要即时推送「开始」的话，Hermes 可 tail 这份日志或另加通知。
- launchd 环境与 Hermes cron 环境不同：plist 的 PATH 已含 `~/.local/bin` 与 `/opt/homebrew/bin`，但 runner 派 worker 所需的 claude 登录态
  / hd.py 依赖在 launchd 下是否齐全**未实测**，安装后先看第一单日志。

## 测试

- `collectors/test_event_listener.py`（13 条，本地线程 HTTP 假服务）：事件 → scan + runner 各一次、游标落盘；approve 映射 service_key、reject 忽略；
  重复事件不重跑；重启后游标续上；锁忙重试到接单；不合格不重试；dry-ack 只 PATCH；5xx 退避且游标不动、连续失败 1/2/4 翻倍、封顶；网络错误；401 用封顶间隔；坏游标重置。
- `collectors/test_approval_runner.py::TestOnlyFilter`（2 条）：`--only` 只接指定单；不存在的 key 什么都不开。
- `scripts/e2e_refresh_latency.sh`：对 staging 计时 queued → running，断言 < 30s（listener 用 `--mode dry-ack`，不碰台账、不跑 agent）。
