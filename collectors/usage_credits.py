#!/usr/bin/env python3
"""额度卡（credits）与「本月回本」（payoff）。纯标准库（PyYAML 可选）。

credits：三家各自 try，失败只影响那一行；每行带 status（ok / unavailable / error）、note、as_of。
- claude：Anthropic oauth usage 接口，只读 seven_day 的 utilization / resets_at。凭据先读 Claude Code 的
  credentials 文件，没有再在运行时读钥匙串里的 Claude Code 凭据。只读，不刷新、不写回。
  钥匙串里同一 service 有两条：acct=登录用户 那条是 Claude Code 自己写、自己刷新的；acct 为空那条是
  已停用的第三方菜单栏 app 留下的僵死条目（2026-08 起过期）。不带 -a 读到的是僵死那条 → HTTP 401，
  所以必须带 -a（与 ~/SwiftBarPlugins/ai-usage.5m.py 一致）。expiresAt 已过的令牌跳过、不打接口；
  不在这里刷新——刷新会轮换 refresh token，只有写回才不会把 Claude Code 自己那份作废。
- codex：chatgpt.com backend-api 的 wham/usage，凭据读 Codex CLI 的 auth 文件，只读不刷新；
  只认 limit_window_seconds 在 6–8 天之间的周窗口（官方周窗口 604800）。free 套餐只回 30 天窗口，
  那不是周额度，记 unavailable 并在 note 里写清窗口长度。
- deepseek：官方 user/balance 接口读 balance_infos。key 先看环境变量，再按 credits.yaml 列的路径依次找；
  路径可以是 JSON 配置（只认名字恰好是 deepseek 的段或 provider；$VAR 引用不算；写了 base url 的必须是
  api.deepseek.com），也可以是 KEY=VALUE 的 .env 文件（同名取最后一行）。
note 只写异常类型、HTTP 状态码或找过的位置，最后再把令牌串抹一遍。

payoff：本月（洛杉矶时区）API 等价金额 / 订阅月费。口径：
- worker 里计费方式不是 api 的 run，按 cost_usd；
- Hermes 里 Claude 模型的行，按 cost_usd；
- Claude Code 本地会话（~/.claude/projects/*/*.jsonl）按 token × 单价，排除 worker 自己的 session_id，
  流式重复行（同一 message.id + requestId）只算一次；只读 model / usage / id / timestamp，不读正文。
  cache 写入按 input × 1.25，没单列价的 cache 读取按 input × 0.1。
"""
import datetime as dt
import glob
import json
import os
import pwd
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

import usage_data

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "credits.yaml")
HOME = os.path.expanduser("~")
CLAUDE_CREDS = os.environ.get("USAGE_CLAUDE_CREDENTIALS", os.path.join(HOME, ".claude/.credentials.json"))
CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"
CODEX_AUTH = os.path.join(os.environ.get("CODEX_HOME", os.path.join(HOME, ".codex")), "auth.json")
PROJECTS = os.environ.get("USAGE_CLAUDE_PROJECTS", os.path.join(HOME, ".claude/projects"))

CLAUDE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_URL = "https://chatgpt.com/backend-api/wham/usage"
DEEPSEEK_URL = "https://api.deepseek.com/user/balance"
WEEK_MIN_SECONDS = 6 * 86400
WEEK_MAX_SECONDS = 8 * 86400
TIMEOUT = 15
USER_AGENT = "home-usage-collector"
LABELS = {"claude": "Claude 订阅 · 周额度", "codex": "Codex · 周额度", "deepseek": "DeepSeek · 余额"}


# ---------- 配置 ----------

def _scalar(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
        return s[1:-1]
    if s in ("", "~", "null"):
        return None
    if s in ("true", "false"):
        return s == "true"
    for f in (int, float):
        try:
            return f(s)
        except ValueError:
            pass
    return s


def parse_simple_yaml(text):
    """极简 YAML：key: 标量 / key: + 缩进子块 / - 列表项；# 开头或「 #」后为注释。不支持行内 {} []。"""
    lines = []
    for raw in text.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw).rstrip()
        if line.strip():
            lines.append((len(line) - len(line.lstrip(" ")), line.strip()))

    def block(i, ind):
        if lines[i][1].startswith("- "):
            out = []
            while i < len(lines) and lines[i][0] == ind and lines[i][1].startswith("- "):
                out.append(_scalar(lines[i][1][2:]))
                i += 1
            return out, i
        out = {}
        while i < len(lines) and lines[i][0] == ind:
            key, _, val = lines[i][1].partition(":")
            i += 1
            if val.strip():
                out[key.strip()] = _scalar(val)
            elif i < len(lines) and lines[i][0] > ind:
                out[key.strip()], i = block(i, lines[i][0])
            else:
                out[key.strip()] = None
        return out, i

    return block(0, lines[0][0])[0] if lines else {}


def load_config(path=CONFIG):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        import yaml  # type: ignore
        return yaml.safe_load(text) or {}
    except ImportError:
        return parse_simple_yaml(text)


# ---------- 公共 ----------

def http_get_json(url, headers):
    """→ dict。HTTP 非 2xx 抛 urllib.error.HTTPError。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
        return json.loads(res.read().decode("utf-8"))


def _read_json(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def scrub(note, secrets):
    """把令牌串从 note 里抹掉：已知令牌原样替换，再把 Bearer 后面的串抹掉。"""
    s = str(note or "")
    for x in secrets:
        if x:
            s = s.replace(str(x), "***")
    return re.sub(r"(?i)bearer\s+\S+", "Bearer ***", s)[:200]


def _err_note(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return type(e).__name__


def _iso(ts):
    """epoch 秒 / ISO 串 → 带时区 ISO 串（洛杉矶）；解析不了原样返回字符串或 None。"""
    if ts in (None, ""):
        return None
    try:
        if isinstance(ts, (int, float)):
            d = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
        else:
            d = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(usage_data.TZ).replace(microsecond=0).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _row(cid, kind, now, status, note, used_pct=None, resets_at=None, balance=None, currency=None):
    return {"id": cid, "label": LABELS[cid], "kind": kind, "used_pct": used_pct, "resets_at": resets_at,
            "balance": balance, "currency": currency, "status": status, "note": note,
            "as_of": now.replace(microsecond=0).isoformat()}


# ---------- 三家 ----------

def keychain_account(env=None):
    """钥匙串条目的账号：USAGE_CLAUDE_KEYCHAIN_ACCOUNT 优先，否则用 pwd 查当前 uid 的登录名
    （不看 USER / LOGNAME，launchd 里可能被改）。调用时才算，失败只影响 claude 这一行。"""
    env = os.environ if env is None else env
    return env.get("USAGE_CLAUDE_KEYCHAIN_ACCOUNT") or pwd.getpwuid(os.getuid()).pw_name


def keychain_read(service=CLAUDE_KEYCHAIN_SERVICE, account=None, run=subprocess.run):
    """运行时读 macOS 钥匙串（只读）；读不到返回 None。必须带 -a：同 service 下还有一条僵死条目。"""
    try:
        p = run(["security", "find-generic-password", "-s", service, "-a", account or keychain_account(), "-w"],
                capture_output=True, text=True, timeout=10)
    except (OSError, KeyError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def _expired(oauth, now):
    """expiresAt 已过 → True。Claude Code 存毫秒；小于 1e11 的按秒处理。没有字段或不是数字按未过期处理。"""
    exp = oauth.get("expiresAt")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        return False
    secs = exp / 1000 if exp >= 1e11 else exp
    return secs <= now.timestamp()


def claude_token(creds_path=CLAUDE_CREDS, keychain=keychain_read, now=None):
    """→ (token, 找过的位置列表, 是否只找到过期令牌)。"""
    tried, saw_expired = [], False
    for where, raw in (("credentials 文件", lambda: _read_json(creds_path)),
                       ("钥匙串", lambda: json.loads(keychain() or "null"))):
        tried.append(where)
        try:
            j = raw()
        except ValueError:
            j = None
        o = (j or {}).get("claudeAiOauth") if isinstance(j, dict) else None
        o = o if isinstance(o, dict) else {}
        tok = o.get("accessToken")
        if isinstance(tok, str) and tok:
            if now is not None and _expired(o, now):
                saw_expired = True
                continue
            return tok, tried, False
    return None, tried, saw_expired


def claude_row(now, fetch=http_get_json, creds_path=CLAUDE_CREDS, keychain=keychain_read):
    secrets = []
    try:
        tok, tried, saw_expired = claude_token(creds_path, keychain, now)
        if not tok:
            if saw_expired:
                return _row("claude", "weekly_pct", now, "unavailable",
                            "令牌已过期（只读不刷新，等 Claude Code 下次运行时刷新）：" + "、".join(tried))
            return _row("claude", "weekly_pct", now, "unavailable", "没找到凭据：" + "、".join(tried))
        secrets.append(tok)
        j = fetch(CLAUDE_URL, {"Authorization": f"Bearer {tok}", "anthropic-beta": "oauth-2025-04-20"})
        sd = (j or {}).get("seven_day") if isinstance(j, dict) else None
        if not isinstance(sd, dict) or sd.get("utilization") is None:
            return _row("claude", "weekly_pct", now, "unavailable", "响应里没有 seven_day")
        return _row("claude", "weekly_pct", now, "ok", None, used_pct=round(float(sd["utilization"]), 1),
                    resets_at=_iso(sd.get("resets_at")))
    except Exception as e:  # noqa: BLE001 — 只影响这一行
        return _row("claude", "weekly_pct", now, "error", scrub(_err_note(e), secrets))


def codex_row(now, fetch=http_get_json, auth_path=CODEX_AUTH):
    secrets = []
    try:
        j = _read_json(auth_path)
        toks = (j or {}).get("tokens") if isinstance(j, dict) else None
        tok = toks.get("access_token") if isinstance(toks, dict) else None
        if not isinstance(tok, str) or not tok:
            return _row("codex", "weekly_pct", now, "unavailable", "没找到凭据：Codex auth 文件")
        secrets.append(tok)
        headers = {"Authorization": f"Bearer {tok}"}
        acct = toks.get("account_id")
        if isinstance(acct, str) and acct:
            secrets.append(acct)
            headers["ChatGPT-Account-Id"] = acct
        r = fetch(CODEX_URL, headers)
        rl = (r or {}).get("rate_limit") if isinstance(r, dict) else None
        all_wins = [w for w in (rl.values() if isinstance(rl, dict) else [])
                    if isinstance(w, dict) and isinstance(w.get("limit_window_seconds"), (int, float))
                    and not isinstance(w["limit_window_seconds"], bool)]
        wins = [w for w in all_wins if WEEK_MIN_SECONDS <= w["limit_window_seconds"] <= WEEK_MAX_SECONDS
                and w.get("used_percent") is not None]
        if not wins:
            if any(WEEK_MIN_SECONDS <= w["limit_window_seconds"] <= WEEK_MAX_SECONDS for w in all_wins):
                return _row("codex", "weekly_pct", now, "unavailable", "周窗口没有 used_percent")
            lens = sorted({_window_len(w["limit_window_seconds"]) for w in all_wins})
            return _row("codex", "weekly_pct", now, "unavailable",
                        "没有周窗口" + (f"（只有 {'、'.join(lens)}的窗口）" if lens else ""))
        w = min(wins, key=lambda x: abs(x["limit_window_seconds"] - 7 * 86400))
        return _row("codex", "weekly_pct", now, "ok", None, used_pct=round(float(w["used_percent"]), 1),
                    resets_at=_iso(w.get("reset_at")))
    except Exception as e:  # noqa: BLE001
        return _row("codex", "weekly_pct", now, "error", scrub(_err_note(e), secrets))


def _window_len(secs):
    """窗口秒数 → 「5 小时」「30 天」这类说明。"""
    if secs >= 86400 and secs % 86400 == 0:
        return f"{int(secs // 86400)} 天"
    if secs >= 3600 and secs % 3600 == 0:
        return f"{int(secs // 3600)} 小时"
    return f"{int(secs)} 秒"


_BASE_KEYS = ("api_base_url", "baseUrl", "base_url", "baseURL")


def _usable_key(section):
    """一段 provider 配置里取 key：必须是实值（不是 $VAR 引用）；若写了 base url，主机必须是 api.deepseek.com，
    否则那是别家托管 DeepSeek 模型的 key，不能发给官方余额接口。"""
    for bk in _BASE_KEYS:
        if isinstance(section.get(bk), str) and section[bk]:
            if urllib.parse.urlsplit(section[bk]).hostname != "api.deepseek.com":
                return None
            break
    for kk in ("api_key", "apiKey", "key"):
        v = section.get(kk)
        if isinstance(v, str) and v.strip() and not v.strip().startswith("$"):
            return v.strip()
    return None


def _find_deepseek_key(obj):
    """配置 JSON 里找名字恰好是 deepseek 的段（{"deepseek": {...}}）或 provider（{"name": "deepseek", ...}）下的 key。"""
    if isinstance(obj, dict):
        if str(obj.get("name", "")).strip().lower() == "deepseek":
            got = _usable_key(obj)
            if got:
                return got
        for k, v in obj.items():
            if str(k).strip().lower() == "deepseek" and isinstance(v, dict):
                got = _usable_key(v)
                if got:
                    return got
            got = _find_deepseek_key(v)
            if got:
                return got
    elif isinstance(obj, list):
        for v in obj:
            got = _find_deepseek_key(v)
            if got:
                return got
    return None


def deepseek_key(paths, env=None):
    """→ (key, 找过的位置列表)。"""
    env = os.environ if env is None else env
    tried = ["环境变量 DEEPSEEK_API_KEY"]
    if env.get("DEEPSEEK_API_KEY"):
        return env["DEEPSEEK_API_KEY"], tried
    for p in paths or []:
        tried.append(str(p))
        k = _read_env_key(p, "DEEPSEEK_API_KEY") if str(p).endswith(".env") else _find_deepseek_key(_read_json(p))
        if k:
            return k, tried
    return None, tried


def _read_env_key(path, name):
    """KEY=VALUE 文件里读一个变量（允许 export 前缀、成对引号、未加引号值后的 ` # 注释`；同名多行取最后一行，
    与 dotenv 一致）。没有、为空或是 $VAR 引用返回 None。"""
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    found = None
    for line in lines:
        s = line.strip()
        if s.startswith("export "):
            s = s[7:].lstrip()
        k, sep, v = s.partition("=")
        if sep and k.strip() == name:
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            else:
                v = re.split(r"\s+#", v, maxsplit=1)[0].strip()
            found = v
    return found if found and not found.startswith("$") else None


def deepseek_row(now, cfg, fetch=http_get_json, env=None):
    secrets = []
    try:
        key, tried = deepseek_key(cfg.get("deepseek_key_paths"), env)
        if not key:
            return _row("deepseek", "balance", now, "unavailable", "没找到 key：" + "、".join(tried))
        secrets.append(key)
        j = fetch(DEEPSEEK_URL, {"Authorization": f"Bearer {key}"})
        infos = (j or {}).get("balance_infos") if isinstance(j, dict) else None
        infos = [b for b in (infos or []) if isinstance(b, dict) and b.get("total_balance") is not None]
        if not infos:
            return _row("deepseek", "balance", now, "unavailable", "响应里没有 balance_infos")
        b = next((x for x in infos if x.get("currency") == "USD"), infos[0])
        cur = b.get("currency") if b.get("currency") in ("USD", "CNY") else None
        return _row("deepseek", "balance", now, "ok", None, balance=round(float(b["total_balance"]), 2), currency=cur)
    except Exception as e:  # noqa: BLE001
        return _row("deepseek", "balance", now, "error", scrub(_err_note(e), secrets))


def collect_credits(cfg, now, fetch=http_get_json, claude_kw=None, codex_kw=None, env=None):
    """三行：claude / codex / deepseek。任何一行异常都不影响另外两行。"""
    return [claude_row(now, fetch, **(claude_kw or {})),
            codex_row(now, fetch, **(codex_kw or {})),
            deepseek_row(now, cfg, fetch, env)]


def quota_from_credits(credits):
    """旧 quota 字段（schema 1 读者用）：从 claude 那行推出；五小时字段恒为 null。"""
    c = next((x for x in credits or [] if x.get("id") == "claude"), None)
    if not c or c.get("status") != "ok":
        return {"seven_day_pct": None, "resets_at": None, "five_hour_pct": None, "source": "none",
                "as_of": c.get("as_of") if c else None}
    return {"seven_day_pct": c["used_pct"], "resets_at": c["resets_at"], "five_hour_pct": None, "source": "oauth",
            "as_of": c["as_of"]}


# ---------- 回本 ----------

def price_for(model, prices):
    """模型名 → 单价 dict；不是 Claude 价目表里的模型返回 None。按最长前缀（带 - 边界）匹配。"""
    m = str(model or "").lower().split("[")[0].strip().rsplit("/", 1)[-1].removeprefix("claude-").replace(".", "-")
    best = None
    for k in (prices or {}):
        if (m == k or m.startswith(k + "-")) and (best is None or len(k) > len(best)):
            best = k
    return prices[best] if best else None


def token_cost(usage, price, cfg):
    inp, out = float(price.get("input") or 0), float(price.get("output") or 0)
    cr = price.get("cache_read")
    cr = float(cr) if cr is not None else inp * float(cfg.get("cache_read_multiplier", 0.1))
    cw = inp * float(cfg.get("cache_write_multiplier", 1.25))
    n = lambda k: usage_data._num(usage.get(k))
    return (n("input_tokens") * inp + n("output_tokens") * out + n("cache_creation_input_tokens") * cw
            + n("cache_read_input_tokens") * cr) / 1e6


def local_sessions_cost(since, until, cfg, exclude_sids=(), projects=PROJECTS):
    """Claude Code 本地会话 → API 等价美元。只读 assistant 行的 model / usage / id / timestamp。"""
    prices = cfg.get("prices") or {}
    excl = set(exclude_sids or ())
    cutoff = dt.datetime.fromisoformat(since).replace(tzinfo=usage_data.TZ).timestamp() - 86400
    seen, total = set(), 0.0
    for path in glob.glob(os.path.join(projects, "*", "*.jsonl")):
        if os.path.basename(path)[:-6] in excl:
            continue
        try:
            if os.path.getmtime(path) < cutoff:
                continue
            f = open(path, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with f:
            for line in f:
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(o, dict) or o.get("type") != "assistant" or o.get("sessionId") in excl:
                    continue
                msg = o.get("message") if isinstance(o.get("message"), dict) else {}
                u = msg.get("usage")
                price = price_for(msg.get("model"), prices)
                day = usage_data.la_day(o.get("timestamp"))
                if not isinstance(u, dict) or not price or not day or day < since or day > until:
                    continue
                key = (msg.get("id"), o.get("requestId"))
                if key[0] or key[1]:
                    if key in seen:
                        continue                       # 流式输出同一条消息写多行：只算一次
                    seen.add(key)
                total += token_cost(u, price, cfg)
    return total


def payoff(rows, today, cfg, now, projects=PROJECTS):
    """本月 API 等价 / 月费。rows 需覆盖本月 1 日起。"""
    month_start = today.replace(day=1).isoformat()
    until = today.isoformat()
    fee = float(cfg.get("monthly_fee_usd") or 0)
    out = {"month": today.strftime("%Y-%m"), "fee_usd": fee or None, "api_equiv_usd": None, "ratio": None,
           "status": "ok", "note": None, "as_of": now.replace(microsecond=0).isoformat()}
    try:
        prices = cfg.get("prices") or {}
        mrows = [r for r in rows if r.get("day") and month_start <= r["day"] <= until]
        worker = sum(r["cost_usd"] for r in mrows if r["source"] == "worker" and r.get("billing") != "api")
        hermes = sum(r["cost_usd"] for r in mrows if r["source"].startswith("hermes") and price_for(r.get("model"), prices))
        sids = {r.get("session_id") for r in rows if r["source"] == "worker" and r.get("session_id")}
        notes = []
        try:
            local = local_sessions_cost(month_start, until, cfg, sids, projects)
        except Exception as e:  # noqa: BLE001 — 本地会话读不了，其余照算
            local = 0.0
            notes.append(f"本地会话未计入（{type(e).__name__}）")
        total = worker + hermes + local
        out["api_equiv_usd"] = round(total, 2)
        out["ratio"] = round(total / fee, 2) if fee else None
        notes.insert(0, f"worker ${worker:.2f} · Hermes Claude ${hermes:.2f} · 本地会话 ${local:.2f}")
        out["note"] = "；".join(notes)
        if not fee:
            out["status"] = "unavailable"
            out["note"] = "credits.yaml 没有 monthly_fee_usd"
    except Exception as e:  # noqa: BLE001
        out.update(status="error", note=type(e).__name__)
    return out
