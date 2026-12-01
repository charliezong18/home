#!/usr/bin/env python3
"""门下画可 → 执行接管台账。只检测、记账、回写标签；不调 claude、不派工（派工归 Hermes）。

画可（merge）≠ 完成，也 ≠ 概括授权：merge 只生成一张「待接手」单，带上他在折里的判（原文）
与归属的 Hermes 会话；执行范围由 Hermes 读全文后在 claim 时显式写进 --scope。

数据源：GitHub REST（gh api，只读）`pulls?state=closed&sort=updated`，按游标增量；
游标只在整轮成功后前移，且每轮回看 OVERLAP，进程停掉/重启/某轮失败后下一轮自动补漏。

第二来源：门下服务 GET /api/v1/events 的 decision.created(verdict=approve)，键 menxia-service#<rv_id>@<decision_id>；
token 读 $MENXIA_SERVICE_TOKEN_FILE（默认 ~/.config/menxia-service/runner.token，600），缺失则跳过并在日志写一行。
消费者是 approval_runner.py（自动执行）；本文件仍只检测、记账、回写。

幂等键：repo#PR@merge_sha。同一 merge 重复出现（重复事件、重叠窗口、重启重扫）＝ no-op。
kind:读物 / kind:参考 → 记 reference（仅留档，不生成执行单）。
会话区以「已并入 #N」开头的折（合并速审的原折）→ 记 reference 并带 merged_into=N，执行归 #N 那一单。

状态：pending 待接手 → executing 执行中 → verifying 验收 → done 完成；blocked 阻塞 旁路。
  done 只能从 verifying 来且必须 --evidence；done 是终态。
门下回写（--writeback，仅改 label，不发会话区评论——会变成假待办）：
  pending/executing/verifying: −wait:你拍 −wait:你读 +wait:agent；executing/verifying 另加 agent:claimed
  blocked: −wait:agent −agent:claimed +agent:blocked +wait:你拍
  done: 去掉 wait:* 与 agent:*
  回写前先 gh api 只读核对要加的 label 在仓里存在，缺的 gh label create 补；写失败退出码 2，台账不回滚。

用法：
  approvals.py scan [--since ISO] [--writeback]   增量检测 merge（launchd 每 5 分钟跑，不带 --writeback）
  approvals.py list [--state S] [--stale-hours H]  JSON；Hermes 心跳用 `list --state pending`
  approvals.py show --key K | --pr N
  approvals.py claim --key K --owner-session S --task-id T --scope 文本 [--event-id E] [--writeback]
  approvals.py transition --key K --to STATE [--evidence 文本] [--reason 文本] [--event-id E] [--writeback]
  approvals.py set-owner --key K --owner-session S
  approvals.py sync --key K                         按台账状态回写门下 label（读回核对）
状态目录：$MENXIA_APPROVALS_STATE，默认 ~/.local/state/menxia-approvals/（approvals.json + events.log）。
"""
import argparse
import datetime as _dt
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import contextmanager

REPO = os.environ.get("MENXIA_REPO", "charliezong18/review")
CHARLIE = os.environ.get("MENXIA_CHARLIE_LOGIN", "charliezong18")
STATE_DIR = os.path.expanduser(os.environ.get("MENXIA_APPROVALS_STATE", "~/.local/state/menxia-approvals"))
HERMES_DB = os.path.expanduser(os.environ.get("MENXIA_HERMES_DB", "~/.hermes/state.db"))
OVERLAP = _dt.timedelta(hours=6)
BOOTSTRAP = _dt.timedelta(hours=24)
REFERENCE_KINDS = {"读物", "参考"}
STATES = {"pending": "待接手", "executing": "执行中", "verifying": "验收", "done": "完成", "blocked": "阻塞"}
ALLOWED = {
    "pending": {"executing", "blocked"},
    "executing": {"verifying", "blocked"},
    "verifying": {"done", "executing", "blocked"},
    "blocked": {"pending", "executing"},
    "done": set(),
}
AUTO_MARKERS = ("<!-- menxia-readstate", "**回话**")
# 合并速审的处置标记：原折会话区首行「已并入 #N（…画可），决定以 #N 为准」后被 merge——执行归 #N 那一单
FOLDED_RE = re.compile(r"^已并入\s*#(\d+)")

os.environ["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "/usr/bin:/bin")


def now():
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)


def iso(t):
    return t.astimezone(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse(s):
    return _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def log(msg):
    print(f"[{_dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------- GitHub（只读拉取，可在测试里替换） ----------

def gh_json(path):
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"gh api {path} rc={r.returncode}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout or "null")


def fetch_merged_since(since, gh=gh_json):
    """closed PR 按 updated 倒序翻页，updated < since 即停（merged ⇒ updated ≥ merged_at，不会漏）。"""
    out, page = [], 1
    while True:
        batch = gh(f"repos/{REPO}/pulls?state=closed&sort=updated&direction=desc&per_page=50&page={page}")
        if not batch:
            break
        for p in batch:
            if p.get("merged_at") and parse(p["merged_at"]) >= since:
                out.append(p)
        if parse(batch[-1]["updated_at"]) < since or len(batch) < 50:
            break
        page += 1
    return out


def gh_pages(path, gh=gh_json, per_page=100):
    """翻完全部页（评论/label 超过一页时不截断）。"""
    out, page = [], 1
    sep = "&" if "?" in path else "?"
    while True:
        batch = gh(f"{path}{sep}per_page={per_page}&page={page}") or []
        out += batch
        if len(batch) < per_page:
            return out
        page += 1


def fetch_decisions(n, gh=gh_json):
    """他在折里的判（原文）：会话区评论 + 行内评论，只收 Charlie 账号（user.login）的，去掉续读标记与 agent 的 **回话**。
    局限：agent 也用 Charlie 的 gh 账号时，login 区分不了人和 agent；靠 **回话** 前缀排除 agent 回复。"""
    items = []
    for kind, path in (("conversation", f"repos/{REPO}/issues/{n}/comments"),
                       ("inline", f"repos/{REPO}/pulls/{n}/comments")):
        for c in gh_pages(path, gh):
            body = (c.get("body") or "").strip()
            author = (c.get("user") or {}).get("login")
            if not body or body.startswith(AUTO_MARKERS) or author != CHARLIE:
                continue
            items.append({"id": c["id"], "where": kind, "at": c["created_at"], "author": author,
                          "path": c.get("path"), "body": body[:2000]})
    return sorted(items, key=lambda x: x["at"])


# ---------- 归属 Hermes 会话 ----------

def term_re(term):
    """完整 token 匹配：前后不能紧贴 ASCII 字母数字/_/-，所以 pull/190 不中 pull/1901，branch-190 不中 branch-1900 / x-branch-190；
    不用 \\w——它含中文，「折menxia-mac-plan已合」这种中文紧贴写法会漏计。"""
    return re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(term) + r"(?![A-Za-z0-9_-])")


def resolve_owner(pr, db=None):
    """merge 前在 Hermes 消息里提到该折分支名 / pull/N 次数最多的非 cron 会话；并列或为零 → None。
    SQL LIKE 只做粗筛，计数以 Python 正则的完整 token 命中为准（按消息条数计）。"""
    db = db or HERMES_DB
    if not os.path.exists(db):
        return None, "hermes state.db 不存在"
    terms = [t for t in (pr.get("head", {}).get("ref"), f"review/pull/{pr['number']}") if t]
    cutoff = parse(pr["merged_at"]).timestamp()
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        counts = {}
        for t in terms:
            rx = term_re(t)
            rows = con.execute(
                "SELECT m.session_id, m.content, m.tool_calls FROM messages m JOIN sessions s ON s.id = m.session_id "
                "WHERE s.source != 'cron' AND m.timestamp <= ? AND (m.content LIKE ? OR m.tool_calls LIKE ?)",
                (cutoff, f"%{t}%", f"%{t}%")).fetchall()
            for sid, content, calls in rows:
                if rx.search(content or "") or rx.search(calls or ""):
                    counts[sid] = counts.get(sid, 0) + 1
    finally:
        con.close()
    if not counts:
        return None, f"merge 前无会话提到 {terms}"
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
        return None, f"并列：{ranked[:3]}"
    return ranked[0][0], f"命中 {terms}：{ranked[:3]}"


# ---------- 台账 ----------

def paths():
    return os.path.join(STATE_DIR, "approvals.json"), os.path.join(STATE_DIR, "events.log")


@contextmanager
def ledger():
    os.makedirs(STATE_DIR, exist_ok=True)
    path, _ = paths()
    with open(path + ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            data = {}
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            data.setdefault("cursor", None)
            data.setdefault("jobs", {})
            data.setdefault("references", {})
            yield data
            evs = data.pop("_events", [])
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)
            for msg in evs:  # 台账落盘成功后才记事件；落盘失败则事件一条不写
                event(msg)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def queue_event(data, msg):
    data.setdefault("_events", []).append(msg)


def event(msg):
    _, ev = paths()
    with open(ev, "a", encoding="utf-8") as f:
        f.write(f"{iso(now())} {msg}\n")


def key_of(pr):
    return f"{REPO}#{pr['number']}@{pr['merge_commit_sha']}"


def labels_of(pr):
    return [l["name"] for l in pr.get("labels", [])]


def kind_of(labels):
    return next((l[5:] for l in labels if l.startswith("kind:")), None)


def section(body, title):
    """PR body 里 `## title` 一节的正文（呈折模板固定有「待你拍板」「目的地」）。"""
    lines, keep = [], False
    for ln in (body or "").splitlines():
        if ln.startswith("## "):
            keep = ln[3:].strip() == title
            continue
        if keep:
            lines.append(ln)
    return "\n".join(lines).strip() or None


def folded_into(n, decisions):
    """会话区评论以「已并入 #N」开头（N≠本折）→ N；行内批注与自指不算。"""
    for d in decisions:
        if d["where"] != "conversation":
            continue
        m = FOLDED_RE.match(d["body"])
        if m and int(m.group(1)) != n:
            return int(m.group(1))
    return None


def ingest(data, pr, gh=gh_json, db=None):
    """返回 'new-job' / 'new-reference' / 'dup'。"""
    k = key_of(pr)
    if k in data["jobs"] or k in data["references"]:
        return "dup"
    labels = labels_of(pr)
    merged_by = (pr.get("merged_by") or {}).get("login")
    if not merged_by:  # pulls 列表接口不带 merged_by，取单个 PR 详情补上（执行器只认 Charlie 画可）
        merged_by = ((gh(f"repos/{REPO}/pulls/{pr['number']}") or {}).get("merged_by") or {}).get("login")
    base = {"key": k, "repo": REPO, "pr": pr["number"], "title": pr["title"], "merge_sha": pr["merge_commit_sha"],
            "merged_at": pr["merged_at"], "merged_by": merged_by,
            "labels_at_merge": labels, "detected_at": iso(now())}
    if kind_of(labels) in REFERENCE_KINDS:
        data["references"][k] = {**base, "note": "读物/参考：画可＝读毕，不生成执行单"}
        queue_event(data, f"reference {k}")
        return "new-reference"
    decisions = fetch_decisions(pr["number"], gh)
    parent = folded_into(pr["number"], decisions)
    if parent:
        data["references"][k] = {**base, "merged_into": parent,
                                 "note": f"已并入 #{parent}：merge＝并折处置，执行归 #{parent} 那一单，不生成执行单"}
        queue_event(data, f"reference {k} merged_into=#{parent}")
        return "new-reference"
    owner, why = resolve_owner(pr, db)
    data["jobs"][k] = {
        **base, "state": "pending", "state_zh": STATES["pending"],
        "merge_is_authorization": False,
        "authorized_scope": None,
        "pending_decisions": section(pr.get("body"), "待你拍板"),
        "destination": section(pr.get("body"), "目的地"),
        "decisions": decisions,
        "owner_session": owner, "owner_reason": why,
        "task_id": None, "evidence": None, "block_reason": None,
        "history": [{"at": iso(now()), "to": "pending", "by": "scan"}], "event_ids": [],
        "writeback": None,
    }
    queue_event(data, f"job {k} owner={owner}")
    return "new-job"


# ---------- 门下服务来源（服务模式画可 = POST decisions verdict=approve） ----------

SERVICE = "menxia-service"
# 2026-12 服务换到 menxia.cc（menxia-service docs/DECISIONS.md D-29）；mxa_ 令牌不绑域名，换 base 不用重发
SERVICE_BASE = os.environ.get("MENXIA_SERVICE_BASE", "https://menxia.cc")
SERVICE_TOKEN_FILE = os.path.expanduser(os.environ.get("MENXIA_SERVICE_TOKEN_FILE",
                                                       "~/.config/menxia-service/runner.token"))


def service_token(path=None):
    """返回 (token, 跳过原因)。文件不存在 / 权限宽于 600 / 空 → 跳过此来源，不报错。"""
    path = path or SERVICE_TOKEN_FILE
    if not os.path.exists(path):
        return None, f"token 不存在 {path}"
    if os.stat(path).st_mode & 0o077:
        return None, f"token 权限应为 600 {path}"
    with open(path, encoding="utf-8") as f:
        tok = f.read().strip()
    return (tok, None) if tok else (None, f"token 为空 {path}")


def service_http(method, path, token, body=None):
    """门下服务 API（bearer）。可在测试里替换。"""
    import urllib.request
    req = urllib.request.Request(SERVICE_BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                          "Accept": "application/json", "User-Agent": "menxia-approvals"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read() or b"null")


def service_key(review_id, decision_id):
    return f"{SERVICE}#{review_id}@{decision_id}"


def ingest_service(data, ev, http, token):
    """一条 decision.created(approve) 事件 → 'new-job' / 'new-reference' / 'dup'。"""
    rid, did = ev["review_id"], ev["ref_id"]
    k = service_key(rid, did)
    if k in data["jobs"] or k in data["references"]:
        return "dup"
    rev = (ev.get("data") or {}).get("revision_no")
    for j in list(data["jobs"].values()) + list(data["references"].values()):  # 同一 review 同一 revision 重复 approve
        if rev is not None and j.get("source") == SERVICE and j.get("review_id") == rid and j.get("revision_no") == rev:
            j.setdefault("duplicate_decisions", [])
            if did not in j["duplicate_decisions"]:
                j["duplicate_decisions"].append(did)
                queue_event(data, f"dup-approve {rid} rev={rev} decision={did} → {j['key']}")
            return "dup"
    rv = http("GET", f"/api/v1/reviews/{rid}", token) or {}
    rv = rv.get("review", rv)
    labels = [l if isinstance(l, str) else l.get("name") for l in rv.get("labels") or []]
    qs = rv.get("questions") or []
    base = {"key": k, "source": SERVICE, "repo": SERVICE, "pr": None, "review_id": rid, "decision_id": did,
            "title": rv.get("title") or ev.get("review_title"), "merge_sha": None,
            "revision_no": (ev.get("data") or {}).get("revision_no"),
            "merged_at": ev["created_at"], "merged_by": None, "web_url": rv.get("web_url"),
            "labels_at_merge": labels, "detected_at": iso(now())}
    if kind_of(labels) in REFERENCE_KINDS:
        data["references"][k] = {**base, "note": "读物/参考：画可＝读毕，不生成执行单"}
        queue_event(data, f"reference {k}")
        return "new-reference"
    decs = http("GET", f"/api/v1/reviews/{rid}/decisions", token) or {}
    decs = decs.get("items", decs) if isinstance(decs, dict) else decs
    me = next((d for d in decs or [] if d.get("id") == did), {})
    # N-2：只把 owner（Charlie）对当前版本下的判交给定范围模型。服务 GET /decisions 的每条只有 decider.id、没有 is_owner，
    # owner 的 id 取自本事件 data.decided_by（owner_gate 已核 is_owner is True）；当前版本 = 本事件 revision_no
    # （owner_gate 已核 is_current_revision is True）。拍板人 / 受邀人的判一律剔除；拿不到 owner id 就一条都不给，且单直接 blocked（fail-closed，见下）。
    who = (ev.get("data") or {}).get("decided_by")
    owner_id = who.get("id") if isinstance(who, dict) and who.get("is_owner") is True else None
    rev_ok = isinstance(rev, int) and not isinstance(rev, bool)  # 事件缺 revision_no 时 None == None 不能算“当前版本”
    owner_decs = [d for d in decs or [] if owner_id and rev_ok and isinstance(d.get("decider"), dict)
                  and d["decider"].get("id") == owner_id and d.get("revision_no") == rev]
    # revb2 Fable F8：拿不到 owner id、或 owner 当前版本一条判都没有 → 建单即 blocked（写 block_reason），
    # 不进 pending、执行器不接；留单是为了台账可见、人工处理。
    if not owner_id:
        block = "fail-closed：事件 decided_by 缺 owner id（或 is_owner 不是 True），拿不到本人的判，不交给执行器"
    elif not owner_decs:
        block = f"fail-closed：服务 decisions 里没有 owner {owner_id} 对当前版本 rev={rev} 的判，不交给执行器"
    else:
        block = None
    state = "blocked" if block else "pending"
    data["jobs"][k] = {
        "decider": me.get("decider") or None,
        **base, "state": state, "state_zh": STATES[state],
        "merge_is_authorization": False, "authorized_scope": None,
        "pending_decisions": "\n".join(f"{i + 1}) {q.get('prompt') or q.get('text') or q.get('title') or q}" for i, q in enumerate(qs))
        or None,
        "destination": None,
        "decisions": [{"id": d.get("id"), "where": "decision", "at": d.get("created_at"), "path": None,
                       "author": f"{CHARLIE}（owner {owner_id}）",
                       "body": json.dumps({x: d.get(x) for x in ("verdict", "answers", "note")}, ensure_ascii=False)[:2000]}
                      for d in owner_decs],
        "owner_session": None, "owner_reason": "门下服务来源，无 Hermes 会话归属",
        "task_id": None, "evidence": None, "block_reason": block,
        "history": [{"at": iso(now()), "to": state, "by": "scan", **({"reason": block} if block else {})}],
        "event_ids": [], "writeback": None,
    }
    queue_event(data, f"job {k} source=menxia-service" + (f" BLOCKED: {block}" if block else ""))
    return "new-job"


def refresh_key(review_id, request_id):
    return f"{SERVICE}#{review_id}@refresh:{request_id}"


def ingest_refresh(data, ev, http, token):
    """一条 refresh.requested 事件（门下「更新」按钮，服务 D-19）→ kind=refresh 的待接手单；'new-job' / 'dup'。
    不定范围：消费者 approval_runner.py 直接派 worker 重写该折。"""
    rid = ev["review_id"]
    req = (ev.get("data") or {}).get("request_id") or ev.get("ref_id")
    k = refresh_key(rid, req)
    if k in data["jobs"]:
        return "dup"
    rv = http("GET", f"/api/v1/reviews/{rid}", token) or {}
    items = (http("GET", f"/api/v1/reviews/{rid}/refresh-requests", token) or {}).get("items") or []
    me = next((x for x in items if x.get("request_id") == req), {})
    data["jobs"][k] = {
        "key": k, "kind": "refresh", "source": SERVICE, "repo": SERVICE, "pr": None, "review_id": rid,
        "request_id": req, "note": me.get("note"), "title": rv.get("title") or ev.get("review_title"),
        "web_url": rv.get("web_url"), "revision_no_at_request": rv.get("current_revision_no"),
        # N-6/N7：存发起人（事件 data.requested_by，owner_gate 已核 is_owner），不再存该折拍板人
        "requested_by": (ev.get("data") or {}).get("requested_by"), "merge_sha": None, "merged_at": ev["created_at"], "merged_by": None,
        "labels_at_merge": [l if isinstance(l, str) else l.get("name") for l in rv.get("labels") or []],
        "detected_at": iso(now()), "state": "pending", "state_zh": STATES["pending"],
        "merge_is_authorization": False, "authorized_scope": None, "pending_decisions": None, "destination": None,
        "decisions": [], "owner_session": None, "owner_reason": "门下「更新」请求，无 Hermes 会话归属",
        "task_id": None, "evidence": None, "block_reason": None,
        "history": [{"at": iso(now()), "to": "pending", "by": "scan"}], "event_ids": [], "writeback": None,
    }
    queue_event(data, f"job {k} kind=refresh")
    return "new-job"


def owner_gate(ev):
    """只认 Charlie 本人对当前版本下的判（服务 RUNNER-EVENTS.md「执行者身份」）。返回 (放行?, 跳过原因)。
    画可：data.decided_by.is_owner is True 且 data.is_current_revision is True；
    更新：data.requested_by.is_owner is True。字段缺失 / 类型不对（如 "true"、1）/ false 一律不放行——
    受邀拍板人也能下判，服务源行缺失时 fail-closed 给 false，所以这里严格比对 `is True`。
    兜底 scan（GET /api/v1/events）与常驻长轮询（GET /api/v1/runner/events）共用此函数。"""
    d = ev.get("data") if isinstance(ev, dict) else None
    if not isinstance(d, dict):
        return False, "事件无 data"
    t = ev.get("type")
    if t == "decision.created":
        who = d.get("decided_by")
        if not (isinstance(who, dict) and who.get("is_owner") is True):
            return False, f"画可非本人（decided_by={who!r}）"
        if d.get("is_current_revision") is not True:
            return False, f"画可针对的不是当前版本（is_current_revision={d.get('is_current_revision')!r}）"
        return True, None
    if t == "refresh.requested":
        who = d.get("requested_by")
        if not (isinstance(who, dict) and who.get("is_owner") is True):
            return False, f"更新请求非本人（requested_by={who!r}）"
        return True, None
    return False, f"不受理的事件类型 {t!r}"


def scan_service(data, http=None, token_file=None):
    """在 scan 的同一把台账锁里扫服务 events。无 token → 跳过并返回一行原因；失败不前移服务游标。"""
    tok, why = service_token(token_file)
    if not tok:
        return f"service: 跳过（{why}）"
    http = http or service_http
    cur = data.get("service_cursor")
    floor = None if cur else now() - BOOTSTRAP  # 首次只收 24 小时内的画可，旧的只推游标
    res = {"new-job": [], "new-reference": [], "dup": []}
    try:
        while True:
            q = "/api/v1/events?limit=100" + (f"&since={cur}" if cur else "")
            page = http("GET", q, tok) or {}
            for ev in page.get("items") or []:
                is_refresh = ev.get("type") == "refresh.requested"
                if not is_refresh and (ev.get("type") != "decision.created" or (ev.get("data") or {}).get("verdict") != "approve"):
                    continue
                if not ev.get("ref_id") or (floor and parse(ev["created_at"]) < floor):
                    continue
                ok, why = owner_gate(ev)
                if not ok:  # 不建单、不报错、不重试；游标照常前移
                    log(f"service: 跳过 {ev.get('type')} {ev.get('review_id')}@{ev.get('ref_id')}：{why}")
                    continue
                res[(ingest_refresh if is_refresh else ingest_service)(data, ev, http, tok)].append(ev["review_id"])
            cur = page.get("next_cursor") or cur
            if not page.get("has_more"):
                break
    except Exception as e:  # noqa: BLE001 — 服务挂了不影响 GitHub 来源；本页之前入账的单保留（幂等键防重）
        return f"service: FAIL {type(e).__name__}: {str(e)[:200]}"
    data["service_cursor"] = cur
    return f"service: new_jobs={res['new-job']} references={res['new-reference']} dup={res['dup']}"


def scan(since=None, gh=gh_json, db=None, writeback=False, service=None):
    """service: None=按 token 文件决定；False=不扫服务；callable=注入的 http 替身。"""
    t0 = now()
    with ledger() as data:
        cur = parse(data["cursor"]) if data["cursor"] else None
        start = since or ((cur - OVERLAP) if cur else t0 - BOOTSTRAP)
        prs = fetch_merged_since(start, gh)
        res = {"new-job": [], "new-reference": [], "dup": []}
        new_keys = []
        for pr in sorted(prs, key=lambda p: p["merged_at"]):
            st = ingest(data, pr, gh, db)
            res[st].append(pr["number"])
            if st == "new-job":  # 按 repo#PR@merge_sha 精确记，同 PR 旧 merge 的单不被连带回写
                new_keys.append(key_of(pr))
        if not since:  # --since 是手动补扫，不动游标
            data["cursor"] = iso(t0)
        svc_line = None if service is False else scan_service(data, None if service is None else service)
    if svc_line:
        log(svc_line)
    if writeback:
        for k in new_keys:
            sync(k, gh)
    log(f"scan since={iso(start)} merged={len(prs)} new_jobs={res['new-job']} "
        f"references={res['new-reference']} dup={res['dup']}")
    return res


def find(data, key=None, pr=None):
    if key:
        return data["jobs"].get(key)
    hits = [j for j in data["jobs"].values() if j["pr"] == pr]
    return hits[-1] if hits else None


def transition(key, to, evidence=None, reason=None, event_id=None, by="hermes", **extra):
    with ledger() as data:
        j = data["jobs"].get(key)
        if not j:
            raise SystemExit(f"no job {key}")
        if event_id and event_id in j["event_ids"]:
            return j, "dup-event"
        if to not in ALLOWED[j["state"]]:
            raise SystemExit(f"illegal {j['state']} -> {to}")
        if to == "done" and not evidence:
            raise SystemExit("done 需要 --evidence")
        if to == "blocked" and not reason:
            raise SystemExit("blocked 需要 --reason")
        if extra.get("authorized_scope") is not None:
            extra["authorized_scope"] = extra["authorized_scope"].strip()
            if not extra["authorized_scope"]:
                raise SystemExit("--scope 不能为空白")
        if to == "executing" and not (extra.get("authorized_scope") or (j["authorized_scope"] or "").strip()):
            raise SystemExit("executing 需要 Hermes 读全文后给 --scope（merge 不是概括授权）")
        for k, v in extra.items():
            if v is not None:
                j[k] = v
        j["state"], j["state_zh"] = to, STATES[to]
        if evidence:
            j["evidence"] = evidence
        j["block_reason"] = reason if to == "blocked" else None
        j["history"].append({"at": iso(now()), "to": to, "by": by, "event_id": event_id,
                             "evidence": evidence, "reason": reason})
        if event_id:
            j["event_ids"].append(event_id)
        queue_event(data, f"{key} -> {to}")
        return dict(j), "ok"


# ---------- 门下回写（label） ----------

def want_labels(state):
    if state == "done":
        return set(), {"wait:agent", "wait:你拍", "wait:你读", "wait:闲", "agent:claimed", "agent:blocked"}
    if state == "blocked":
        return {"agent:blocked", "wait:你拍"}, {"wait:agent", "agent:claimed", "wait:你读"}
    add = {"wait:agent"} | ({"agent:claimed"} if state in ("executing", "verifying") else set())
    return add, {"wait:你拍", "wait:你读", "wait:闲", "agent:blocked"} | ({"agent:claimed"} - add)


LABEL_COLORS = {"wait:agent": "c5def5", "agent:claimed": "0e8a16", "agent:blocked": "b60205", "wait:你拍": "fbca04"}


def run_cmd(cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)


def ensure_labels(names, gh=None, edit=None):
    """回写前确认 label 在仓里存在（gh api 只读列全量）；缺的用 gh label create 补，返回补建的名字。"""
    gh = gh or gh_json
    have = {l["name"] for l in gh_pages(f"repos/{REPO}/labels", gh)}
    missing = sorted(set(names) - have)
    for name in missing:
        (edit or run_cmd)(["gh", "label", "create", name, "-R", REPO, "--color", LABEL_COLORS.get(name, "ededed"),
                           "--description", "menxia approvals 台账回写"])
    return missing


def sync(key, gh=None, edit=None):
    gh = gh or gh_json
    with ledger() as data:
        j = dict(data["jobs"][key])
    if j.get("source") == SERVICE:  # 服务来源没有 GitHub label；状态由服务内评论体现
        return {"key": key, "state": j["state"], "skipped": "menxia-service 来源无 label 回写"}
    add, rm = want_labels(j["state"])
    cur = set(labels_of(gh(f"repos/{REPO}/pulls/{j['pr']}")))
    to_add, to_rm = sorted(add - cur), sorted(rm & cur)
    if to_add:
        ensure_labels(to_add, gh, edit)
    if to_add or to_rm:
        cmd = ["gh", "pr", "edit", str(j["pr"]), "-R", REPO]
        for l in to_add:
            cmd += ["--add-label", l]
        for l in to_rm:
            cmd += ["--remove-label", l]
        (edit or run_cmd)(cmd)
    after = sorted(labels_of(gh(f"repos/{REPO}/pulls/{j['pr']}")))
    ok = add <= set(after) and not (rm & set(after))
    with ledger() as data:
        data["jobs"][key]["writeback"] = {"at": iso(now()), "state": j["state"], "labels": after, "verified": ok}
        queue_event(data, f"sync {key} state={j['state']} labels={after} verified={ok}")
    return {"key": key, "state": j["state"], "added": to_add, "removed": to_rm, "labels_readback": after,
            "verified": ok}


# ---------- CLI ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    s.add_argument("--since")
    s.add_argument("--writeback", action="store_true")
    s = sub.add_parser("list")
    s.add_argument("--state", choices=list(STATES))
    s.add_argument("--stale-hours", type=float)
    s.add_argument("--references", action="store_true")
    s = sub.add_parser("show")
    s.add_argument("--key")
    s.add_argument("--pr", type=int)
    s = sub.add_parser("claim")
    for a in ("--key", "--owner-session", "--task-id", "--scope"):
        s.add_argument(a, required=True)
    s.add_argument("--event-id")
    s.add_argument("--writeback", action="store_true")
    s = sub.add_parser("transition")
    s.add_argument("--key", required=True)
    s.add_argument("--to", required=True, choices=list(STATES))
    for a in ("--evidence", "--reason", "--event-id", "--task-id"):
        s.add_argument(a)
    s.add_argument("--writeback", action="store_true")
    s = sub.add_parser("set-owner")
    s.add_argument("--key", required=True)
    s.add_argument("--owner-session", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--key", required=True)
    a = ap.parse_args(argv)

    if a.cmd == "scan":
        scan(parse(a.since) if a.since else None, writeback=a.writeback)
    elif a.cmd == "list":
        with ledger() as data:
            if a.references:
                print(json.dumps(list(data["references"].values()), ensure_ascii=False, indent=2))
                return
            jobs = [j for j in data["jobs"].values() if not a.state or j["state"] == a.state]
            if a.stale_hours is not None:
                lim = now() - _dt.timedelta(hours=a.stale_hours)
                jobs = [j for j in jobs if j["state"] not in ("done",) and parse(j["history"][-1]["at"]) < lim]
            print(json.dumps(jobs, ensure_ascii=False, indent=2))
    elif a.cmd == "show":
        with ledger() as data:
            print(json.dumps(find(data, a.key, a.pr), ensure_ascii=False, indent=2))
    elif a.cmd == "claim":
        j, st = transition(a.key, "executing", event_id=a.event_id, owner_session=a.owner_session,
                           task_id=a.task_id, authorized_scope=a.scope)
        print(json.dumps({"result": st, "state": j["state"], "scope": j["authorized_scope"]}, ensure_ascii=False))
        if a.writeback:
            print(json.dumps(sync(a.key), ensure_ascii=False))
    elif a.cmd == "transition":
        j, st = transition(a.key, a.to, a.evidence, a.reason, a.event_id, task_id=a.task_id)
        print(json.dumps({"result": st, "state": j["state"]}, ensure_ascii=False))
        if a.writeback:
            print(json.dumps(sync(a.key), ensure_ascii=False))
    elif a.cmd == "set-owner":
        with ledger() as data:
            data["jobs"][a.key]["owner_session"] = a.owner_session
            data["jobs"][a.key]["owner_reason"] = "Hermes 手动指定"
            queue_event(data, f"{a.key} owner={a.owner_session}")
    elif a.cmd == "sync":
        print(json.dumps(sync(a.key), ensure_ascii=False))


def cli(argv=None):
    try:
        main(argv)
    except RuntimeError as e:  # gh 失败：不动游标，下一轮自然补扫
        print(f"approvals FAIL: {e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:  # gh label create / gh pr edit 写失败：台账状态已落，label 未回写
        err = (e.stderr or "").strip()[:300] if isinstance(e.stderr, str) else ""
        print(f"approvals WRITEBACK FAIL: {' '.join(map(str, e.cmd))} rc={e.returncode}: {err}；"
              f"台账已更新但门下 label 未回写，修好后跑 `approvals.py sync --key K` 补", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(cli())
