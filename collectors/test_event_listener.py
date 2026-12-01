"""event_listener.py 单测：本地假服务（真 HTTP，线程里的 http.server）模拟 GET /api/v1/runner/events；
runner / scan 子进程、睡眠、台账、锁全用替身。不碰网络、真台账、真 runner。"""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import approvals as A  # noqa: E402
import event_listener as L  # noqa: E402

RID = "rv_01TESTREVIEW000000000000"


def refresh_ev(req="rfr_1", seq=1):
    return {"seq": seq, "review_id": RID, "type": "refresh.requested", "ref_id": req,
            "data": {"request_id": req, "status": "queued", "requested_by": {"id": "usr_charlie", "is_owner": True}},
            "created_at": "2026-11-29T00:00:00Z"}


class FakeService:
    """按脚本依次回应 runner/events；记录收到的请求。脚本项：(status, body_dict)。"""

    def __init__(self):
        self.script, self.seen, self.patches = [], [], []
        svc = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                u = urlparse(self.path)
                svc.seen.append({"path": u.path, "q": {k: v[0] for k, v in parse_qs(u.query).items()},
                                 "auth": self.headers.get("Authorization")})
                if u.path != "/api/v1/runner/events":
                    return self._send(404, {"error": {"code": "not_found"}})
                status, body = svc.script.pop(0) if svc.script else (200, {"items": [], "next_cursor": "c-idle"})
                self._send(status, body)

            def do_PATCH(self):
                n = int(self.headers.get("Content-Length") or 0)
                svc.patches.append({"path": self.path, "body": json.loads(self.rfile.read(n) or b"{}")})
                self._send(200, {"status": "running"})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeDeps(L.Deps):
    def __init__(self, base, tmp, job_after_runner=None, lock_seq=()):
        tok = os.path.join(tmp, "runner.token")
        with open(tok, "w") as f:
            f.write("mxa_" + "x" * 40)
        os.chmod(tok, 0o600)
        super().__init__(base, tok)
        self.calls, self.sleeps = [], []
        self.job_after_runner = job_after_runner if job_after_runner is not None else {"state": "executing", "autoexec": {"phase": "r_dispatch"}}
        self.lock_seq = list(lock_seq)
        self.ledger = {}

    def run(self, argv):
        self.calls.append(argv[1:])
        if argv[1].endswith("approval_runner.py"):
            self.ledger[argv[-1]] = self.job_after_runner() if callable(self.job_after_runner) else self.job_after_runner
            return 0, getattr(self, "run_out", "门下更新：开始 FIXTURE\n"), ""
        return 0, "", ""

    active = False

    def has_active(self):
        return self.active

    def runner_calls(self):
        return [c for c in self.calls if c[0].endswith("approval_runner.py")]

    def sleep(self, s):
        self.sleeps.append(s)

    def job(self, key):
        return self.ledger.get(key)

    def lock_busy(self):
        return self.lock_seq.pop(0) if self.lock_seq else False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmpd = tempfile.TemporaryDirectory()
        self.tmp = self.tmpd.name
        self.state = os.path.join(self.tmp, "state", "event_listener.json")
        self.svc = FakeService()
        self.d = FakeDeps(self.svc.base, self.tmp)

    def tearDown(self):
        self.svc.close()
        self.tmpd.cleanup()

    def write_state(self, cursor):
        os.makedirs(os.path.dirname(self.state), exist_ok=True)
        with open(self.state, "w") as f:
            json.dump({"cursor": cursor, "seen": []}, f)

    def cursor(self):
        with open(self.state) as f:
            return json.load(f)["cursor"]


class TestDelivery(Base):
    def test_event_triggers_scan_then_runner_once_and_persists_cursor(self):
        self.svc.script = [(200, {"items": [], "next_cursor": "c0"}),
                           (200, {"items": [refresh_ev()], "next_cursor": "c1"})]
        L.poll_once(self.state, self.d, wait=0)  # 首次无游标：bootstrap
        self.assertNotIn("after", self.svc.seen[0]["q"])
        self.assertEqual(self.svc.seen[0]["auth"], "Bearer mxa_" + "x" * 40)
        self.assertEqual(self.cursor(), "c0")
        L.poll_once(self.state, self.d, wait=0)
        self.assertEqual(self.svc.seen[1]["q"]["after"], "c0")
        key = A.refresh_key(RID, "rfr_1")
        self.assertEqual([c[0].rsplit("/", 1)[1] for c in self.d.calls], ["approvals.py", "approval_runner.py"])
        self.assertEqual(self.d.calls[0][1:], ["scan"])
        self.assertEqual(self.d.runner_calls()[0][1:], ["--only", key])
        self.assertEqual(self.cursor(), "c1")

    def test_approve_event_maps_to_service_key_and_others_ignored(self):
        ap = {"seq": 2, "review_id": RID, "type": "decision.created", "ref_id": "dec_9", "created_at": "x",
              "data": {"verdict": "approve", "decided_by": {"id": "usr_charlie", "is_owner": True}, "is_current_revision": True}}
        rej = dict(ap, ref_id="dec_10", data={"verdict": "reject"})
        self.svc.script = [(200, {"items": [ap, rej], "next_cursor": "c2"})]
        self.write_state("c1")
        L.poll_once(self.state, self.d, wait=0)
        self.assertEqual([c[-1] for c in self.d.runner_calls()], [A.service_key(RID, "dec_9")])

    def test_duplicate_event_does_not_rerun(self):
        self.svc.script = [(200, {"items": [refresh_ev()], "next_cursor": "c1"}),
                           (200, {"items": [refresh_ev()], "next_cursor": "c1"}),  # 重放 / 两个游标窗口重叠
                           (200, {"items": [refresh_ev(), refresh_ev()], "next_cursor": "c2"})]
        for _ in range(3):
            L.poll_once(self.state, self.d, wait=0)
        self.assertEqual(len(self.d.runner_calls()), 1)
        self.assertEqual(self.cursor(), "c2")

    def test_cursor_persists_across_restart(self):
        self.svc.script = [(200, {"items": [refresh_ev()], "next_cursor": "c7"})]
        L.poll_once(self.state, self.d, wait=0)
        d2 = FakeDeps(self.svc.base, self.tmp)  # 进程重启：新的 deps，同一个状态文件
        L.poll_once(self.state, d2, wait=0)
        self.assertEqual(self.svc.seen[-1]["q"]["after"], "c7")
        self.assertEqual(d2.runner_calls(), [])  # 重启后同一事件若再到也不会重跑（seen 已落盘）

    def test_lock_busy_retries_until_claimed(self):
        n = {"i": 0}

        def after():
            n["i"] += 1
            return {"state": "pending"} if n["i"] < 3 else {"state": "executing", "autoexec": {"phase": "r_dispatch"}}

        self.d.job_after_runner = after
        self.d.lock_seq = [True, True]
        self.svc.script = [(200, {"items": [refresh_ev()], "next_cursor": "c1"})]
        L.poll_once(self.state, self.d, wait=0)
        self.assertEqual(len(self.d.runner_calls()), 3)
        self.assertEqual(self.d.sleeps, [L.RETRY_DELAY, L.RETRY_DELAY])

    def test_ineligible_job_not_retried(self):
        self.d.job_after_runner = {"state": "pending"}
        self.svc.script = [(200, {"items": [refresh_ev()], "next_cursor": "c1"})]
        L.poll_once(self.state, self.d, wait=0)
        self.assertEqual(len(self.d.runner_calls()), 1)
        self.assertEqual(self.d.sleeps, [])

    def test_not_claimed_log_names_reason(self):
        self.d.job_after_runner = {"state": "pending"}
        self.d.run_out = "未接原因：有在办单 k1/某折（phase=r_writing），等它结束后同轮接\n"
        self.svc.script = [(200, {"items": [refresh_ev()], "next_cursor": "c1"})]
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            L.poll_once(self.state, self.d, wait=0)
        self.assertIn("runner 未接：有在办单 k1/某折", buf.getvalue())

    def test_idle_tick_runs_runner_only_when_active_and_throttled(self):
        self.d.active = True
        self.svc.script = [(200, {"items": [], "next_cursor": "c0"})] * 3
        L.loop(self.state, self.d, wait=0, once=True)
        self.assertEqual([c[1:] for c in self.d.runner_calls()], [[]])  # 无 --only
        self.d.calls.clear()
        self.d.active = False
        L.loop(self.state, self.d, wait=0, once=True)
        self.assertEqual(self.d.runner_calls(), [])  # 没有在办单不调

    def test_idle_tick_keeps_failure_reason_and_retry_link(self):
        """F2：runner 的失败行（带 [类别] 原因 + 重试链接）不能被日志截到 300 字切掉。"""
        self.d.active = True
        self.d.run_out = "门下更新：未更新 折——" + "因" * 500 + " 重试：在门下点「更新」https://x/r/rv_1\n"
        line = L.idle_tick(self.d)
        self.assertTrue(line.endswith("重试：在门下点「更新」https://x/r/rv_1"), line[-80:])

    def test_dry_ack_patches_running_without_runner(self):
        self.svc.script = [(200, {"items": [refresh_ev("rfr_9")], "next_cursor": "c1"})]
        L.poll_once(self.state, self.d, mode="dry-ack", wait=0)
        self.assertEqual(self.d.calls, [])
        self.assertEqual(self.svc.patches, [{"path": f"/api/v1/reviews/{RID}/refresh-requests/rfr_9", "body": {"status": "running"}}])


class TestFailures(Base):
    def test_5xx_exponential_backoff_then_recovers_without_advancing_cursor(self):
        self.write_state("c1")
        self.svc.script = [(503, {"error": "x"})] * 4 + [(200, {"items": [refresh_ev()], "next_cursor": "c2"})]
        orig = L.backoff_delay
        L.backoff_delay = lambda f, cap: min(cap, 2 ** max(0, f - 1))  # 去掉抖动便于断言
        try:
            for _ in range(5):
                L.loop(self.state, self.d, wait=0, max_backoff=5, once=True)
        finally:
            L.backoff_delay = orig
        self.assertTrue(all(s["q"].get("after") == "c1" for s in self.svc.seen))  # 失败期间游标不动
        self.assertEqual(self.cursor(), "c2")
        self.assertEqual(len(self.d.runner_calls()), 1)

    def test_backoff_grows_and_caps(self):
        L.random.seed(0)
        ds = [L.backoff_delay(i, 30) for i in range(1, 9)]
        self.assertLess(ds[0], 1.3)
        self.assertGreater(ds[3], 6)  # 第 4 次 ≈ 8s
        self.assertTrue(all(d <= 30 * 1.2 for d in ds))
        self.assertGreater(ds[-1], 30 * 0.79)

    def test_consecutive_5xx_in_one_loop_doubles_delay(self):
        self.svc.script = [(502, {})] * 3 + [(200, {"items": [], "next_cursor": "c9"})]
        orig, orig_token = L.backoff_delay, self.d.token
        L.backoff_delay = lambda f, cap: min(cap, 2 ** max(0, f - 1))  # 去掉抖动
        n = {"i": 0}

        def token():  # 第 5 次进入 poll（第 4 次成功之后）时停下 loop
            n["i"] += 1
            if n["i"] >= 5:
                raise KeyboardInterrupt
            return orig_token()

        self.d.token = token
        try:
            with self.assertRaises(KeyboardInterrupt):
                L.loop(self.state, self.d, wait=0, max_backoff=300)
        finally:
            L.backoff_delay = orig
        self.assertEqual(self.d.sleeps, [1, 2, 4])  # 1s 起翻倍；成功后计数归零
        self.assertEqual(self.cursor(), "c9")

    def test_network_error_backs_off(self):
        d = FakeDeps("http://127.0.0.1:1", self.tmp)  # 拒绝连接
        self.assertEqual(L.loop(self.state, d, wait=0, once=True), 1)

    def test_401_uses_max_backoff(self):
        self.svc.script = [(401, {"error": {"code": "unauthenticated"}})]
        self.d.sleep = lambda s: (_ for _ in ()).throw(KeyboardInterrupt(s))
        with self.assertRaises(KeyboardInterrupt) as cm:
            L.loop(self.state, self.d, wait=0, max_backoff=123)
        self.assertEqual(cm.exception.args[0], 123)

    def test_bad_cursor_resets_to_bootstrap(self):
        self.write_state("stale")
        self.svc.script = [(400, {"error": {"code": "invalid_argument"}}), (200, {"items": [], "next_cursor": "fresh"})]
        L.poll_once(self.state, self.d, wait=0)
        self.assertIsNone(self.cursor())
        L.poll_once(self.state, self.d, wait=0)
        self.assertNotIn("after", self.svc.seen[-1]["q"])
        self.assertEqual(self.cursor(), "fresh")


if __name__ == "__main__":
    unittest.main()
