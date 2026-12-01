#!/usr/bin/env python3
"""门下事件常驻消费者：长轮询服务 GET /api/v1/runner/events，「更新」/ 画可 事件一到就立刻走与兜底轮询相同的处理路径。

背景（Charlie 2026-11-29）：App 点「更新」后要秒级开跑。原链路 = approvals.py scan（launchd 5 分钟）+ approval_runner.py
（Hermes cron 10 分钟）两段轮询叠加。本进程（launchd KeepAlive，launchd/com.charlie.menxia-events.plist）只是加速器：
**兜底轮询不动**，本进程挂了 / 断网 / 漏事件，最迟按原节奏处理。服务端设计见 menxia-service docs/RUNNER-EVENTS.md。

收到 refresh.requested / decision.created(approve)：
  1. `approvals.py scan` —— 与 launchd 同一条入账路径（台账文件锁 + 幂等键，重复入账 = dup）；
  2. `approval_runner.py --only <台账 key>` —— 同一 autoexec.lock（全局并发 1）+ 台账锁内 claim CAS；
     锁被兜底 cron 占着时，隔 RETRY_DELAY 秒重试（最多 RETRY_MAX 次），单子已被接走 / 不合格就停。
幂等：本进程记最近处理过的 key（重复事件不重跑）；即使漏记，下游 claim CAS 也只让一个进程接单。
游标：每批事件处理完才持久化 next_cursor（至少一次投递；重复由上面两层去重）。
失败：网络错 / 5xx / 429 指数退避（1s 起，封顶 --max-backoff，带抖动）；401 令牌失效按封顶退避并写日志；游标 400 → 丢弃游标从现在重来（缺口由兜底 scan 补）。

--mode dry-ack（E2E 用）：不碰台账、不跑 runner，只对 refresh.requested 直接 PATCH running（模拟 runner 接单的「更新中」回写）。

用法：event_listener.py [--mode run|dry-ack] [--base URL] [--token-file PATH] [--state PATH] [--wait 25]
                        [--max-backoff 300] [--once] [--max-seconds N]
"""
import argparse
import fcntl
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import approvals as A  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE = os.path.join(A.STATE_DIR, "event_listener.json")
SEEN_MAX = 500
RETRY_DELAY = 10
RETRY_MAX = 12  # 锁忙时最多重试 ~2 分钟，之后交给兜底 cron
IDLE_TICK_SEC = 60  # 空返回后顺带 reap 在办单的最小间隔


def log(msg):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {msg}", flush=True)


class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status


def http_json(base, method, path, token, body=None, timeout=40):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, method=method, data=data,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                                          "User-Agent": "menxia-event-listener",
                                          **({"Content-Type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        with e:
            body = e.read().decode(errors="replace")
        raise HttpError(e.code, body) from None


def load_state(path):
    try:
        with open(path) as f:
            s = json.load(f)
    except (OSError, ValueError):
        s = {}
    s.setdefault("cursor", None)
    s.setdefault("seen", [])
    return s


def save_state(path, s):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    s["seen"] = s["seen"][-SEEN_MAX:]
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)  # 原子替换：崩在中间也不会留下半个游标


def ledger_key(ev):
    if ev.get("type") == "refresh.requested":
        return A.refresh_key(ev["review_id"], (ev.get("data") or {}).get("request_id") or ev.get("ref_id"))
    if ev.get("type") == "decision.created" and (ev.get("data") or {}).get("verdict") == "approve":
        return A.service_key(ev["review_id"], ev["ref_id"])
    return None


class Deps:
    """可替换的副作用（测试注入）。"""

    def __init__(self, base, token_file):
        self.base, self.token_file = base, token_file

    def token(self):
        return A.service_token(self.token_file)

    def http(self, method, path, token, body=None, timeout=40):
        return http_json(self.base, method, path, token, body, timeout)

    def run(self, argv):
        p = subprocess.run(argv, capture_output=True, text=True, timeout=1800)
        return p.returncode, p.stdout, p.stderr

    def sleep(self, s):
        time.sleep(s)

    def job(self, key):
        path, _ = A.paths()
        try:
            with open(path) as f:
                return (json.load(f).get("jobs") or {}).get(key)
        except (OSError, ValueError):
            return None

    def has_active(self):
        """台账里有没有执行器在办单（autoexec.phase 非空且未 closed）。"""
        path, _ = A.paths()
        try:
            with open(path) as f:
                jobs = (json.load(f).get("jobs") or {}).values()
        except (OSError, ValueError):
            return False
        return any((j.get("autoexec") or {}).get("phase") not in (None, "closed") for j in jobs)

    def lock_busy(self):
        p = os.path.join(A.STATE_DIR, "autoexec.lock")
        if not os.path.exists(p):
            return False
        with open(p) as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
            return False


def process_run(ev, key, deps):
    """真跑：scan 入账 → runner --only key；锁忙则重试。返回给日志的一行。"""
    py = sys.executable or "python3"
    rc, out, err = deps.run([py, os.path.join(HERE, "approvals.py"), "scan"])
    if rc != 0:
        return f"scan rc={rc}: {(err or out).strip()[:300]}（交给兜底轮询）"
    lines = []
    for attempt in range(RETRY_MAX + 1):
        rc, out, err = deps.run([py, os.path.join(HERE, "approval_runner.py"), "--only", key])
        if out.strip():
            lines.append(out.strip())
        if rc != 0:
            return f"runner rc={rc}: {(err or out).strip()[:300]}"
        j = deps.job(key)
        if not j:
            return "台账里没有该单（scan 未入账：可能不合格 / 超出 24h 首扫窗口）" + (f"；{lines}" if lines else "")
        if j.get("autoexec") or j.get("state") != "pending":
            return f"已接单 state={j.get('state')}" + (f"；runner: {' | '.join(lines)}" if lines else "")
        if not deps.lock_busy():
            # 原因由 runner 的「未接原因：…」行给出（有在办单 <key>/<title> / 日上限 x/y / 不合格 / 未启用 / 急停）
            reasons = [ln.split("未接原因：", 1)[1] for x in lines for ln in x.splitlines() if "未接原因：" in ln]
            if reasons:
                return f"runner 未接：{'；'.join(reasons)}；留给兜底轮询（在办单结束时 runner 同轮会接）"
            return "runner 未接（runner 没给原因：不合格 / 有在办单 / 日上限 / 未启用），留给兜底轮询" + (f"；runner: {' | '.join(lines)}" if lines else "")
        if attempt < RETRY_MAX:
            deps.sleep(RETRY_DELAY)
    return f"autoexec.lock 一直被占（{RETRY_MAX} 次重试），留给兜底轮询"


def process_dry_ack(ev, key, deps, token):
    if ev.get("type") != "refresh.requested":
        return "dry-ack：画可事件只记日志"
    rid, req = ev["review_id"], (ev.get("data") or {}).get("request_id") or ev.get("ref_id")
    r = deps.http("PATCH", f"/api/v1/reviews/{rid}/refresh-requests/{req}", token, {"status": "running"})
    return f"dry-ack：PATCH running → {r.get('status')}"


def poll_once(state_path, deps, mode="run", wait=25):
    """一次长轮询 + 处理。返回 'ok' / 'empty'；网络与 HTTP 错误抛出（由 loop 退避）。"""
    tok, why = deps.token()
    if not tok:
        raise HttpError(401, f"无 runner 令牌：{why}")
    s = load_state(state_path)
    q = f"/api/v1/runner/events?wait={wait}" + (f"&after={urllib.parse.quote(s['cursor'])}" if s["cursor"] else "")
    try:
        page = deps.http("GET", q, tok, timeout=wait + 15)
    except HttpError as e:
        if e.status == 400 and s["cursor"]:
            log(f"游标被服务拒绝（{e}），丢弃游标从现在重来；缺口由兜底 scan 补")
            s["cursor"] = None
            save_state(state_path, s)
            return "empty"
        raise
    items = page.get("items") or []
    for ev in items:
        key = ledger_key(ev)
        if not key:
            continue
        if key in s["seen"]:
            log(f"重复事件 {key}，跳过")
            continue
        ok, why = A.owner_gate(ev)  # 与兜底 scan 同一判定：只认本人（画可还须当前版本）
        if not ok:
            log(f"跳过 {ev.get('type')} {key}：{why}")
            continue
        log(f"事件 {ev.get('type')} {key}")
        try:
            res = process_dry_ack(ev, key, deps, tok) if mode == "dry-ack" else process_run(ev, key, deps)
        except Exception as e:  # noqa: BLE001 — 单条失败不堵游标；兜底轮询会再处理
            res = f"处理失败 {type(e).__name__}: {str(e)[:200]}（留给兜底轮询）"
        log(f"  → {res}")
        s["seen"].append(key)
    if page.get("next_cursor"):
        s["cursor"] = page["next_cursor"]
    save_state(state_path, s)  # 处理完才落游标
    return "ok" if items else "empty"


def idle_tick(deps):
    """长轮询空返回后的轻量收尾：有在办单时跑一次 `approval_runner.py`（无 --only，runner 自己带 autoexec.lock）。
    作用：worker 异步退出后不必等兜底 cron（10 分钟）——这里 ≤IDLE_TICK_SEC 内就 reap，runner 同轮接下一张。
    取舍：没有在办单时不调（避免每 25s 起一个 python 进程；无在办单时下一张单由事件 / 兜底 cron 接）；
    最小间隔 IDLE_TICK_SEC，不让 check_worker / CI 查询比原来的 cron 密太多。返回日志行或 None。"""
    if not deps.has_active():
        return None
    py = sys.executable or "python3"
    rc, out, err = deps.run([py, os.path.join(HERE, "approval_runner.py")])
    # F2：runner 失败行带「[类别] 原因 + 重试链接」，300 字会切掉原因和链接；放宽到 2000（只是日志，runner 已擦凭据）
    return f"idle tick runner rc={rc}" + (f": {(out or err).strip()[:2000]}" if (out or err).strip() else "")


def backoff_delay(failures, cap):
    return min(cap, 2 ** max(0, failures - 1)) * (0.8 + 0.4 * random.random())


def loop(state_path, deps, mode="run", wait=25, max_backoff=300, max_seconds=None, once=False):
    failures, t0, last_tick = 0, time.monotonic(), None
    while True:
        try:
            res = poll_once(state_path, deps, mode, wait)
            failures = 0
            if res == "empty" and mode == "run" and (last_tick is None or time.monotonic() - last_tick >= IDLE_TICK_SEC):
                last_tick = time.monotonic()
                try:
                    msg = idle_tick(deps)
                    if msg:
                        log(msg)
                except Exception as e:  # noqa: BLE001 — 加速器，失败不影响长轮询
                    log(f"idle tick 失败 {type(e).__name__}: {str(e)[:200]}（留给兜底轮询）")
        except HttpError as e:
            failures += 1
            d = max_backoff if e.status == 401 else backoff_delay(failures, max_backoff)
            log(f"服务错误 {e}；{d:.1f}s 后重试（连续失败 {failures}）")
            if once:
                return failures
            deps.sleep(d)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            failures += 1
            d = backoff_delay(failures, max_backoff)
            log(f"网络错误 {type(e).__name__}: {str(e)[:200]}；{d:.1f}s 后重试（连续失败 {failures}）")
            if once:
                return failures
            deps.sleep(d)
        if once or (max_seconds is not None and time.monotonic() - t0 >= max_seconds):
            return failures


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mode", choices=["run", "dry-ack"], default="run")
    ap.add_argument("--base", default=A.SERVICE_BASE)
    ap.add_argument("--token-file", default=A.SERVICE_TOKEN_FILE)
    ap.add_argument("--state", default=os.environ.get("MENXIA_EVENTS_STATE", DEFAULT_STATE))
    ap.add_argument("--wait", type=int, default=25)
    ap.add_argument("--max-backoff", type=float, default=300)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--max-seconds", type=float)
    a = ap.parse_args(argv)
    log(f"event_listener 启动 mode={a.mode} base={a.base} state={a.state}")
    loop(a.state, Deps(a.base, a.token_file), a.mode, a.wait, a.max_backoff, a.max_seconds, a.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
