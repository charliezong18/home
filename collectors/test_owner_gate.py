"""画可执行器只执行 Charlie 本人对当前版本下的判（approvals.owner_gate）。

两条事件通道各测一遍，走的是同一个判定函数：
- 兜底扫描：approvals.scan_service（GET /api/v1/events）→ 台账建单与否；
- 常驻长轮询：event_listener.poll_once（GET /api/v1/runner/events）→ 是否触发 scan + runner。
不碰网络、真台账、真 runner。"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import approvals as A  # noqa: E402
import event_listener as L  # noqa: E402

RID = "rv_01OWNERGATE0000000000000"
OWNER = {"id": "usr_charlie", "is_owner": True}
GUEST = {"id": "usr_guest", "is_owner": False}


def approve_ev(did, decided_by=OWNER, current=True, drop=(), created_at=None):
    d = {"verdict": "approve", "revision_no": 3, "decided_by": decided_by, "is_current_revision": current}
    for k in drop:
        d.pop(k, None)
    return {"review_id": RID, "type": "decision.created", "ref_id": did,
            "created_at": created_at or "2026-11-29T00:00:00Z", "data": d}


def refresh_ev(req, requested_by=OWNER, drop=(), created_at=None):
    d = {"request_id": req, "status": "queued", "requested_by": requested_by}
    for k in drop:
        d.pop(k, None)
    return {"review_id": RID, "type": "refresh.requested", "ref_id": req,
            "created_at": created_at or "2026-11-29T00:00:00Z", "data": d}


# (名字, 事件构造参数, 是否应放行)
APPROVE_CASES = [
    ("owner_current", dict(did="dc_owner"), True),
    ("guest", dict(did="dc_guest", decided_by=GUEST), False),
    ("old_revision", dict(did="dc_old", current=False), False),
    ("missing_decided_by", dict(did="dc_nodb", drop=("decided_by",)), False),
    ("missing_is_current", dict(did="dc_nocur", drop=("is_current_revision",)), False),
    ("fail_closed_null_id", dict(did="dc_null", decided_by={"id": None, "is_owner": False}, current=False), False),
    ("truthy_string_owner", dict(did="dc_str", decided_by={"id": "u", "is_owner": "true"}), False),
    ("truthy_int_current", dict(did="dc_int", current=1), False),
    ("decided_by_not_dict", dict(did="dc_bad", decided_by=True), False),
]
REFRESH_CASES = [
    ("owner", dict(req="rfr_owner"), True),
    ("guest", dict(req="rfr_guest", requested_by=GUEST), False),
    ("missing_requested_by", dict(req="rfr_none", drop=("requested_by",)), False),
    ("truthy_string_owner", dict(req="rfr_str", requested_by={"id": "u", "is_owner": "true"}), False),
]


class TestGate(unittest.TestCase):
    def test_approve_cases(self):
        for name, kw, want in APPROVE_CASES:
            with self.subTest(name):
                ok, why = A.owner_gate(approve_ev(**kw))
                self.assertIs(ok, want)
                self.assertEqual(why is None, want)

    def test_refresh_cases(self):
        for name, kw, want in REFRESH_CASES:
            with self.subTest(name):
                self.assertIs(A.owner_gate(refresh_ev(**kw))[0], want)

    def test_malformed_event(self):
        for ev in ({"type": "decision.created"}, {"type": "decision.created", "data": "x"},
                   {"type": "comment.created", "data": {"decided_by": OWNER, "is_current_revision": True}}):
            with self.subTest(ev):
                self.assertFalse(A.owner_gate(ev)[0])


class TestScanChannel(unittest.TestCase):
    """兜底扫描通道：只有放行的事件进台账；被跳过的不报错、游标照常前移。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (A.STATE_DIR, A.SERVICE_TOKEN_FILE)
        A.STATE_DIR = os.path.join(self.tmp.name, "state")
        tok = os.path.join(self.tmp.name, "runner.token")
        with open(tok, "w") as f:
            f.write("FIXTURE")
        os.chmod(tok, 0o600)
        A.SERVICE_TOKEN_FILE = tok

    def tearDown(self):
        A.STATE_DIR, A.SERVICE_TOKEN_FILE = self.saved
        self.tmp.cleanup()

    def scan(self, events):
        def h(method, path, token, body=None):
            if path.startswith("/api/v1/events"):
                return {"items": events, "next_cursor": "c-end", "has_more": False}
            if path.endswith("/decisions"):
                return {"items": []}
            if path.endswith("/refresh-requests"):
                return {"items": []}
            return {"title": "折", "labels": ["kind:拍板"], "questions": []}
        out = io.StringIO()
        with contextlib.redirect_stdout(out), A.ledger() as data:
            line = A.scan_service(data, h)
        with open(A.paths()[0]) as f:
            led = json.load(f)
        return line, led, out.getvalue()

    def test_approve(self):
        now = A.iso(A.now())
        evs = [approve_ev(created_at=now, **kw) for _, kw, _ in APPROVE_CASES]
        line, led, logs = self.scan(evs)
        self.assertNotIn("FAIL", line)
        self.assertEqual(sorted(led["jobs"]), [A.service_key(RID, "dc_owner")])
        self.assertEqual(led["references"], {})
        self.assertEqual(led["service_cursor"], "c-end")  # 跳过不卡游标
        for name, kw, want in APPROVE_CASES:
            if not want:
                self.assertIn(f"@{kw['did']}：", logs, name)  # 每条跳过都留一行日志

    def test_refresh(self):
        now = A.iso(A.now())
        evs = [refresh_ev(created_at=now, **kw) for _, kw, _ in REFRESH_CASES]
        line, led, logs = self.scan(evs)
        self.assertNotIn("FAIL", line)
        self.assertEqual(sorted(led["jobs"]), [A.refresh_key(RID, "rfr_owner")])
        self.assertEqual(led["service_cursor"], "c-end")
        self.assertEqual(logs.count("service: 跳过"), len(REFRESH_CASES) - 1)


class FakeDeps(L.Deps):
    """长轮询通道替身：http 直接返回脚本页，run 记下调用并在 runner 后标记已接单。"""

    def __init__(self, tmp, pages):
        tok = os.path.join(tmp, "runner.token")
        with open(tok, "w") as f:
            f.write("mxa_" + "x" * 40)
        os.chmod(tok, 0o600)
        super().__init__("http://unused", tok)
        self.pages, self.calls, self.ledger = list(pages), [], {}

    def http(self, method, path, token, body=None, timeout=40):
        return self.pages.pop(0)

    def run(self, argv):
        self.calls.append(argv[1:])
        if argv[1].endswith("approval_runner.py"):
            self.ledger[argv[-1]] = {"state": "executing", "autoexec": {"phase": "r_dispatch"}}
        return 0, "", ""

    def runner_keys(self):
        return [c[-1] for c in self.calls if c[0].endswith("approval_runner.py")]

    def sleep(self, s):
        pass

    def job(self, key):
        return self.ledger.get(key)

    def lock_busy(self):
        return False


class TestListenerChannel(unittest.TestCase):
    """常驻长轮询通道：只有放行的事件触发 scan + runner；被跳过的不进 seen、游标照常前移。"""

    def setUp(self):
        self.tmpd = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmpd.name, "state", "event_listener.json")

    def tearDown(self):
        self.tmpd.cleanup()

    def poll(self, events):
        d = FakeDeps(self.tmpd.name, [{"items": events, "next_cursor": "c9"}])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            L.poll_once(self.state, d, wait=0)
        with open(self.state) as f:
            st = json.load(f)
        return d, st, out.getvalue()

    def test_approve(self):
        d, st, logs = self.poll([approve_ev(**kw) for _, kw, _ in APPROVE_CASES])
        self.assertEqual(d.runner_keys(), [A.service_key(RID, "dc_owner")])
        self.assertEqual(sum(1 for c in d.calls if c[-1] == "scan"), 1)  # 不放行的不触发 scan
        self.assertEqual(st["seen"], [A.service_key(RID, "dc_owner")])
        self.assertEqual(st["cursor"], "c9")
        self.assertEqual(logs.count("跳过 decision.created"), len(APPROVE_CASES) - 1)

    def test_refresh(self):
        d, st, logs = self.poll([refresh_ev(**kw) for _, kw, _ in REFRESH_CASES])
        self.assertEqual(d.runner_keys(), [A.refresh_key(RID, "rfr_owner")])
        self.assertEqual(st["seen"], [A.refresh_key(RID, "rfr_owner")])
        self.assertEqual(st["cursor"], "c9")
        self.assertEqual(logs.count("跳过 refresh.requested"), len(REFRESH_CASES) - 1)


if __name__ == "__main__":
    unittest.main()
