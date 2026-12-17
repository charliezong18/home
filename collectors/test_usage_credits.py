"""usage_credits：额度三行 + 本月回本。全用模拟响应，不联网、不读真凭据；假令牌都是明显的占位串。"""
import datetime as dt
import json
import os
import shutil
import tempfile
import unittest
import urllib.error

import collect_usage
import usage_credits as uc
from usage_data import TZ

FAKE_TOKEN = "test-token-placeholder"
FAKE_KEY = "fake-key"
FAKE_ACCOUNT = "fake-account"
NOW = dt.datetime(2026, 12, 15, 9, 30, tzinfo=TZ)


def no_keychain():
    return None


class Fetch:
    """记录调用的假 fetch：responses = {url: dict | Exception}。"""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append((url, headers))
        r = self.responses.get(url)
        if isinstance(r, Exception):
            raise r
        return r


def http_error(url, code):
    return urllib.error.HTTPError(url, code, "x", {}, None)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = uc.load_config()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, obj):
        p = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))
        return p

    def claude_creds(self):
        return self.write("claude.json", {"claudeAiOauth": {"accessToken": FAKE_TOKEN}})

    def codex_auth(self):
        return self.write("codex.json", {"tokens": {"access_token": FAKE_TOKEN, "account_id": FAKE_ACCOUNT}})


class ConfigTest(Base):
    def test_simple_parser_reads_credits_yaml(self):
        with open(uc.CONFIG, encoding="utf-8") as f:
            c = uc.parse_simple_yaml(f.read())
        self.assertEqual(c["monthly_fee_usd"], 200)
        self.assertEqual(c["cache_write_multiplier"], 1.25)
        self.assertEqual(c["prices"]["fable-5-2"], {"input": 8, "output": 40, "cache_read": 0.2})
        self.assertEqual(c["prices"]["opus-5-5"]["cache_read"], 0.2)
        self.assertEqual(c["prices"]["haiku-5-5"], {"input": 0.1, "output": 0.5})
        self.assertEqual(c["prices"]["sonnet-4-6"], {"input": 3, "output": 15})
        self.assertEqual(len(c["prices"]), 13)
        self.assertTrue(all(isinstance(p, str) for p in c["deepseek_key_paths"]))
        self.assertEqual(c, self.cfg)          # 与 load_config 结果一致（有无 PyYAML 都一样）

    def test_parser_comments_and_lists(self):
        c = uc.parse_simple_yaml("# 头注释\na: 1  # 尾注释\nb:\n  - x\n  - 'y z'\nc:\n  d: true\n")
        self.assertEqual(c, {"a": 1, "b": ["x", "y z"], "c": {"d": True}})


class ClaudeTest(Base):
    def test_ok_from_credentials_file(self):
        f = Fetch({uc.CLAUDE_URL: {"seven_day": {"utilization": 43.21, "resets_at": "2026-12-18T01:00:00Z"},
                                   "five_hour": {"utilization": 9}}})
        r = uc.claude_row(NOW, f, creds_path=self.claude_creds(), keychain=no_keychain)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["kind"], "weekly_pct")
        self.assertEqual(r["used_pct"], 43.2)
        self.assertEqual(r["resets_at"], "2026-12-17T17:00:00-08:00")
        self.assertIsNone(r["note"])
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_TOKEN}")

    def test_keychain_fallback(self):
        f = Fetch({uc.CLAUDE_URL: {"seven_day": {"utilization": 10, "resets_at": None}}})
        kc = lambda: json.dumps({"claudeAiOauth": {"accessToken": FAKE_TOKEN}})
        r = uc.claude_row(NOW, f, creds_path=os.path.join(self.dir, "missing.json"), keychain=kc)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["used_pct"], 10.0)

    def test_no_credentials_unavailable_without_fetch(self):
        f = Fetch({})
        r = uc.claude_row(NOW, f, creds_path=os.path.join(self.dir, "missing.json"), keychain=no_keychain)
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("钥匙串", r["note"])
        self.assertEqual(f.calls, [])

    def test_http_error(self):
        f = Fetch({uc.CLAUDE_URL: http_error(uc.CLAUDE_URL, 401)})
        r = uc.claude_row(NOW, f, creds_path=self.claude_creds(), keychain=no_keychain)
        self.assertEqual((r["status"], r["note"]), ("error", "HTTP 401"))
        self.assertIsNone(r["used_pct"])

    def test_missing_seven_day(self):
        r = uc.claude_row(NOW, Fetch({uc.CLAUDE_URL: {"five_hour": {}}}), creds_path=self.claude_creds(), keychain=no_keychain)
        self.assertEqual(r["status"], "unavailable")

    def test_keychain_read_passes_account(self):
        # 钥匙串里同一 service 有两条：Claude Code 自己写的（acct=登录用户）和第三方 app 留下的僵死条目。
        # 不带 -a 会读到僵死那条 → 401。必须带 -a 账号。
        seen = []

        class P:
            returncode, stdout = 0, '{"claudeAiOauth": {"accessToken": "test-token-placeholder"}}'

        def run(args, **kw):
            seen.append(args)
            return P()
        out = uc.keychain_read(account="test-user", run=run)
        self.assertIn("test-token-placeholder", out)
        self.assertEqual(seen[0][:2], ["security", "find-generic-password"])
        self.assertIn("-a", seen[0])
        self.assertEqual(seen[0][seen[0].index("-a") + 1], "test-user")
        self.assertEqual(seen[0][seen[0].index("-s") + 1], uc.CLAUDE_KEYCHAIN_SERVICE)

    def test_default_keychain_account_is_pwd_login_name(self):
        # 用 pwd 取登录名，不看 USER / LOGNAME（launchd 环境里可能被改）；可用环境变量显式覆盖
        import pwd
        want = pwd.getpwuid(os.getuid()).pw_name
        self.assertEqual(uc.keychain_account(env={"USER": "someone-else", "LOGNAME": "someone-else"}), want)
        self.assertEqual(uc.keychain_account(env={"USAGE_CLAUDE_KEYCHAIN_ACCOUNT": "test-user"}), "test-user")

    def test_expires_at_units_and_types(self):
        o = lambda v: {"accessToken": FAKE_TOKEN, "expiresAt": v}
        self.assertFalse(uc._expired({"accessToken": FAKE_TOKEN}, NOW))           # 没有字段 → 不算过期
        self.assertFalse(uc._expired(o("2026-12-15T10:00:00Z"), NOW))             # 字符串 → 不判断
        self.assertTrue(uc._expired(o(int(NOW.timestamp()) - 60), NOW))           # 秒
        self.assertFalse(uc._expired(o(int(NOW.timestamp()) + 3600), NOW))         # 秒，未过期（不能当毫秒判成 1970）
        self.assertTrue(uc._expired(o(self._ms(-1)), NOW))                        # 毫秒
        self.assertFalse(uc._expired(o(self._ms(1)), NOW))

    def _ms(self, delta_hours):
        return int((NOW.timestamp() + delta_hours * 3600) * 1000)

    def test_expired_token_unavailable_without_fetch(self):
        # 过期的令牌不去打接口，也不刷新（刷新会轮换 refresh token、需要写回，这里只读）
        p = self.write("claude.json", {"claudeAiOauth": {"accessToken": FAKE_TOKEN, "expiresAt": self._ms(-2)}})
        f = Fetch({})
        r = uc.claude_row(NOW, f, creds_path=p, keychain=no_keychain)
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("过期", r["note"])
        self.assertEqual(f.calls, [])

    def test_expired_file_falls_back_to_fresh_keychain(self):
        p = self.write("claude.json", {"claudeAiOauth": {"accessToken": "stale-placeholder", "expiresAt": self._ms(-2)}})
        kc = lambda: json.dumps({"claudeAiOauth": {"accessToken": FAKE_TOKEN, "expiresAt": self._ms(5)}})
        f = Fetch({uc.CLAUDE_URL: {"seven_day": {"utilization": 12, "resets_at": None}}})
        r = uc.claude_row(NOW, f, creds_path=p, keychain=kc)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_TOKEN}")


class CodexTest(Base):
    def test_picks_week_window(self):
        resp = {"rate_limit": {"primary_window": {"used_percent": 80, "limit_window_seconds": 18000, "reset_at": 1765900000},
                               "secondary_window": {"used_percent": 27.5, "limit_window_seconds": 604800, "reset_at": 1766300000}}}
        f = Fetch({uc.CODEX_URL: resp})
        r = uc.codex_row(NOW, f, auth_path=self.codex_auth())
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["used_pct"], 27.5)
        self.assertEqual(r["resets_at"], uc._iso(1766300000))
        self.assertEqual(f.calls[0][1]["ChatGPT-Account-Id"], FAKE_ACCOUNT)

    def test_no_week_window_unavailable(self):
        resp = {"rate_limit": {"primary_window": {"used_percent": 80, "limit_window_seconds": 18000}}}
        r = uc.codex_row(NOW, Fetch({uc.CODEX_URL: resp}), auth_path=self.codex_auth())
        self.assertEqual(r["status"], "unavailable")

    def test_no_auth_unavailable(self):
        f = Fetch({})
        r = uc.codex_row(NOW, f, auth_path=os.path.join(self.dir, "missing.json"))
        self.assertEqual(r["status"], "unavailable")
        self.assertEqual(f.calls, [])

    def test_monthly_window_is_not_weekly(self):
        # free 套餐只回一个 30 天窗口（放在 primary_window）；它不是周额度，不能当周额度显示
        resp = {"rate_limit": {"primary_window": {"used_percent": 0, "limit_window_seconds": 2592000, "reset_at": 1800066567},
                               "secondary_window": None}}
        r = uc.codex_row(NOW, Fetch({uc.CODEX_URL: resp}), auth_path=self.codex_auth())
        self.assertEqual(r["status"], "unavailable")
        self.assertIsNone(r["used_pct"])
        self.assertIsNone(r["resets_at"])
        self.assertIn("30 天", r["note"])

    def test_weekly_window_without_percent_note_is_not_contradictory(self):
        resp = {"rate_limit": {"secondary_window": {"used_percent": None, "limit_window_seconds": 604800}}}
        r = uc.codex_row(NOW, Fetch({uc.CODEX_URL: resp}), auth_path=self.codex_auth())
        self.assertEqual(r["status"], "unavailable")
        self.assertNotIn("没有周窗口", r["note"])

    def test_picks_weekly_even_when_monthly_present(self):
        resp = {"rate_limit": {"primary_window": {"used_percent": 3, "limit_window_seconds": 2592000, "reset_at": 1800066567},
                               "secondary_window": {"used_percent": 41, "limit_window_seconds": 604800, "reset_at": 1766300000}}}
        r = uc.codex_row(NOW, Fetch({uc.CODEX_URL: resp}), auth_path=self.codex_auth())
        self.assertEqual((r["status"], r["used_pct"]), ("ok", 41.0))
        self.assertEqual(r["resets_at"], uc._iso(1766300000))


class DeepSeekTest(Base):
    RESP = {"is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "110.50", "granted_balance": "0"}]}

    def test_env_key(self):
        f = Fetch({uc.DEEPSEEK_URL: self.RESP})
        r = uc.deepseek_row(NOW, {"deepseek_key_paths": []}, f, env={"DEEPSEEK_API_KEY": FAKE_KEY})
        self.assertEqual((r["status"], r["kind"], r["balance"], r["currency"]), ("ok", "balance", 110.5, "CNY"))
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_KEY}")

    def test_key_from_config_path_in_order(self):
        p1 = self.write("a.json", {"other": {}})
        p2 = self.write("b.json", {"models": {"providers": {"deepseek": {"apiKey": FAKE_KEY}}}})
        f = Fetch({uc.DEEPSEEK_URL: self.RESP})
        r = uc.deepseek_row(NOW, {"deepseek_key_paths": [p1, p2]}, f, env={})
        self.assertEqual(r["status"], "ok")
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_KEY}")

    def test_no_key_lists_locations(self):
        p = os.path.join(self.dir, "missing.json")
        r = uc.deepseek_row(NOW, {"deepseek_key_paths": [p]}, Fetch({}), env={})
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("DEEPSEEK_API_KEY", r["note"])
        self.assertIn(p, r["note"])

    def test_key_from_env_file(self):
        for i, line in enumerate((f"DEEPSEEK_API_KEY={FAKE_KEY}", f"export DEEPSEEK_API_KEY='{FAKE_KEY}'",
                                  f'DEEPSEEK_API_KEY="{FAKE_KEY}"  ')):
            p = self.write(f"c{i}/credentials.env", f"# 注释\nOTHER=1\nDEEPSEEK_MODEL=deepseek-chat\n{line}\n")
            f = Fetch({uc.DEEPSEEK_URL: self.RESP})
            r = uc.deepseek_row(NOW, {"deepseek_key_paths": [p]}, f, env={})
            self.assertEqual(r["status"], "ok", line)
            self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_KEY}")

    def test_env_file_without_key_moves_on(self):
        p1 = self.write("a/credentials.env", "DEEPSEEK_MODEL=deepseek-chat\nDEEPSEEK_API_KEY=\n")
        p2 = self.write("b/credentials.env", f"DEEPSEEK_API_KEY={FAKE_KEY}\n")
        f = Fetch({uc.DEEPSEEK_URL: self.RESP})
        r = uc.deepseek_row(NOW, {"deepseek_key_paths": [p1, p2]}, f, env={})
        self.assertEqual(r["status"], "ok")

    def test_key_from_claude_code_router_config(self):
        p = self.write("ccr.json", {"Providers": [{"name": "openrouter", "api_key": "other-placeholder"},
                                                  {"name": "deepseek", "api_key": FAKE_KEY}]})
        f = Fetch({uc.DEEPSEEK_URL: self.RESP})
        r = uc.deepseek_row(NOW, {"deepseek_key_paths": [p]}, f, env={})
        self.assertEqual(r["status"], "ok")
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_KEY}")

    def test_router_provider_name_must_be_exactly_deepseek(self):
        # siliconflow-deepseek 之类是别家托管的 DeepSeek 模型，它的 key 不能发给 api.deepseek.com
        p = self.write("ccr.json", {"Providers": [{"name": "siliconflow-deepseek", "api_key": "wrong-placeholder"},
                                                  {"name": "DeepSeek", "api_key": FAKE_KEY}]})
        f = Fetch({uc.DEEPSEEK_URL: self.RESP})
        uc.deepseek_row(NOW, {"deepseek_key_paths": [p]}, f, env={})
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_KEY}")

    def test_router_provider_with_other_host_skipped(self):
        p = self.write("ccr.json", {"Providers": [{"name": "deepseek", "api_base_url": "https://proxy.example.com/v1",
                                                   "api_key": "wrong-placeholder"}]})
        f = Fetch({})
        r = uc.deepseek_row(NOW, {"deepseek_key_paths": [p]}, f, env={})
        self.assertEqual(r["status"], "unavailable")
        self.assertEqual(f.calls, [])

    def test_section_key_must_be_exactly_deepseek(self):
        p = self.write("cfg.json", {"providers": {"openrouter-deepseek": {"apiKey": "wrong-placeholder"},
                                                  "deepseek": {"apiKey": FAKE_KEY}}})
        f = Fetch({uc.DEEPSEEK_URL: self.RESP})
        uc.deepseek_row(NOW, {"deepseek_key_paths": [p]}, f, env={})
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_KEY}")

    def test_env_var_reference_is_not_a_key(self):
        p = self.write("ccr.json", {"Providers": [{"name": "deepseek", "api_key": "$DEEPSEEK_API_KEY"}]})
        q = self.write("x/credentials.env", "DEEPSEEK_API_KEY=${OTHER}\n")
        f = Fetch({})
        r = uc.deepseek_row(NOW, {"deepseek_key_paths": [p, q]}, f, env={})
        self.assertEqual(r["status"], "unavailable")
        self.assertEqual(f.calls, [])

    def test_env_file_inline_comment_and_last_wins(self):
        p = self.write("y/credentials.env",
                       f"DEEPSEEK_API_KEY=placeholder-old\nDEEPSEEK_API_KEY={FAKE_KEY}  # 现在用的\n")
        f = Fetch({uc.DEEPSEEK_URL: self.RESP})
        uc.deepseek_row(NOW, {"deepseek_key_paths": [p]}, f, env={})
        self.assertEqual(f.calls[0][1]["Authorization"], f"Bearer {FAKE_KEY}")

    def test_configured_paths_are_current_locations(self):
        paths = self.cfg["deepseek_key_paths"]
        self.assertFalse(any(".openclaw" in p for p in paths))      # OpenClaw 已停用
        self.assertEqual(paths[0], "~/.config/investor-feeds/credentials.env")


class IsolationAndScrubTest(Base):
    def test_one_failure_only_affects_its_row(self):
        f = Fetch({uc.CLAUDE_URL: RuntimeError("boom"),
                   uc.CODEX_URL: {"rate_limit": {"w": {"used_percent": 5, "limit_window_seconds": 604800}}},
                   uc.DEEPSEEK_URL: DeepSeekTest.RESP})
        rows = uc.collect_credits(self.cfg, NOW, f,
                                  claude_kw={"creds_path": self.claude_creds(), "keychain": no_keychain},
                                  codex_kw={"auth_path": self.codex_auth()}, env={"DEEPSEEK_API_KEY": FAKE_KEY})
        self.assertEqual([r["id"] for r in rows], ["claude", "codex", "deepseek"])
        self.assertEqual([r["status"] for r in rows], ["error", "ok", "ok"])
        self.assertEqual(rows[0]["note"], "RuntimeError")
        for r in rows:
            self.assertEqual(set(r), {"id", "label", "kind", "used_pct", "resets_at", "balance", "currency", "status", "note", "as_of"})
            self.assertEqual(r["as_of"], "2026-12-15T09:30:00-08:00")

    def test_token_never_in_note(self):
        self.assertNotIn(FAKE_TOKEN, uc.scrub(f"failed with {FAKE_TOKEN} and Bearer {FAKE_KEY}", [FAKE_TOKEN]))
        self.assertNotIn(FAKE_KEY, uc.scrub(f"Authorization: Bearer {FAKE_KEY}", []))
        # 即使异常消息里带了令牌，note 里也只有类型名
        f = Fetch({uc.CLAUDE_URL: ValueError(f"bad token {FAKE_TOKEN}"), uc.CODEX_URL: ValueError(FAKE_TOKEN),
                   uc.DEEPSEEK_URL: ValueError(FAKE_KEY)})
        rows = uc.collect_credits(self.cfg, NOW, f,
                                  claude_kw={"creds_path": self.claude_creds(), "keychain": no_keychain},
                                  codex_kw={"auth_path": self.codex_auth()}, env={"DEEPSEEK_API_KEY": FAKE_KEY})
        blob = json.dumps(rows)
        self.assertNotIn(FAKE_TOKEN, blob)
        self.assertNotIn(FAKE_KEY, blob)
        self.assertNotIn(FAKE_ACCOUNT, blob)

    def test_quota_from_credits(self):
        ok = uc._row("claude", "weekly_pct", NOW, "ok", None, used_pct=43.2, resets_at="2026-12-17T17:00:00-08:00")
        q = uc.quota_from_credits([ok])
        self.assertEqual((q["seven_day_pct"], q["source"], q["five_hour_pct"]), (43.2, "oauth", None))
        bad = uc._row("claude", "weekly_pct", NOW, "error", "HTTP 401")
        q = uc.quota_from_credits([bad])
        self.assertEqual((q["seven_day_pct"], q["source"], q["five_hour_pct"]), (None, "none", None))


class PayoffTest(Base):
    def test_price_for(self):
        p = self.cfg["prices"]
        self.assertEqual(uc.price_for("opus-5-5", p)["input"], 4)
        self.assertEqual(uc.price_for("claude-opus-5-5[1m]", p)["input"], 4)
        self.assertEqual(uc.price_for("anthropic/claude-fable-5-2", p)["output"], 40)
        self.assertEqual(uc.price_for("fable-5-20260101", p)["input"], 10)
        self.assertEqual(uc.price_for("claude-sonnet-4.6", p)["input"], 3)
        self.assertIsNone(uc.price_for("deepseek-chat", p))
        self.assertIsNone(uc.price_for("<synthetic>", p))

    def test_token_cost_cache_rules(self):
        u = {"input_tokens": 1e6, "output_tokens": 1e6, "cache_creation_input_tokens": 1e6, "cache_read_input_tokens": 1e6}
        # opus-5-5：4 + 20 + 4×1.25 + 0.20（单列 cache 读价）
        self.assertAlmostEqual(uc.token_cost(u, self.cfg["prices"]["opus-5-5"], self.cfg), 29.2)
        # opus-4-6：5 + 25 + 5×1.25 + 5×0.1（没有单列价）
        self.assertAlmostEqual(uc.token_cost(u, self.cfg["prices"]["opus-4-6"], self.cfg), 36.75)

    def write_session(self, sid, lines):
        return self.write(os.path.join("projects", "p", f"{sid}.jsonl"), "\n".join(json.dumps(x) for x in lines) + "\n")

    def asst(self, mid, ts, model="claude-opus-5-5", sid="s-local", inp=1_000_000, out=0):
        return {"type": "assistant", "sessionId": sid, "requestId": "r-" + mid, "timestamp": ts,
                "message": {"id": mid, "model": model, "usage": {"input_tokens": inp, "output_tokens": out}}}

    def test_local_sessions_dedupe_exclude_month(self):
        self.write_session("s-local", [self.asst("m1", "2026-12-10T18:00:00Z"),
                                       self.asst("m1", "2026-12-10T18:00:01Z"),          # 流式重复行
                                       self.asst("m2", "2026-11-20T18:00:00Z"),          # 上个月
                                       self.asst("m3", "2026-12-11T18:00:00Z", model="<synthetic>"),
                                       {"type": "user", "message": {"content": "正文不读"}}])
        self.write_session("s-worker", [self.asst("w1", "2026-12-10T18:00:00Z", sid="s-worker")])
        projects = os.path.join(self.dir, "projects")
        got = uc.local_sessions_cost("2026-12-01", "2026-12-15", self.cfg, {"s-worker"}, projects)
        self.assertAlmostEqual(got, 4.0)

    def test_payoff(self):
        self.write_session("s-local", [self.asst("m1", "2026-12-10T18:00:00Z")])
        rows = [
            {"day": "2026-12-14", "source": "worker", "billing": "plan", "model": "opus-5-5", "cost_usd": 100.0, "session_id": "s-w"},
            {"day": "2026-12-14", "source": "worker", "billing": "api", "model": "opus-5-5", "cost_usd": 50.0, "session_id": "s-a"},
            {"day": "2026-11-30", "source": "worker", "billing": "plan", "model": "opus-5-5", "cost_usd": 999.0},
            {"day": "2026-12-13", "source": "hermes_main", "billing": "plan", "model": "opus-5-5", "cost_usd": 30.0},
            {"day": "2026-12-13", "source": "hermes_cron_other", "billing": "plan", "model": "deepseek-chat", "cost_usd": 7.0},
        ]
        p = uc.payoff(rows, dt.date(2026, 12, 15), self.cfg, NOW, projects=os.path.join(self.dir, "projects"))
        self.assertEqual(set(p), {"month", "fee_usd", "api_equiv_usd", "ratio", "status", "note", "as_of"})
        self.assertEqual((p["month"], p["fee_usd"], p["status"]), ("2026-12", 200.0, "ok"))
        self.assertEqual(p["api_equiv_usd"], 134.0)       # 100 worker + 30 Hermes Claude + 4 本地
        self.assertEqual(p["ratio"], 0.67)


class CollectUsageSchema2Test(unittest.TestCase):
    def test_since_date_covers_month_start(self):
        self.assertEqual(collect_usage.since_date(dt.date(2026, 12, 31)), "2026-12-01")
        self.assertEqual(collect_usage.since_date(dt.date(2026, 12, 15)), "2026-11-16")

    def test_build_schema2(self):
        credits = [uc._row("claude", "weekly_pct", NOW, "ok", None, used_pct=50.0, resets_at=None),
                   uc._row("codex", "weekly_pct", NOW, "unavailable", "没找到凭据：Codex auth 文件"),
                   uc._row("deepseek", "balance", NOW, "ok", None, balance=1.0, currency="CNY")]
        pay = {"month": "2026-12", "fee_usd": 200.0, "api_equiv_usd": 10.0, "ratio": 0.05, "status": "ok", "note": None, "as_of": None}
        u = collect_usage.build([], NOW.date(), NOW, credits=credits, payoff=pay)
        self.assertEqual(u["schema"], 2)
        self.assertEqual(u["credits"], credits)
        self.assertEqual(u["payoff"], pay)
        self.assertEqual(u["quota"]["seven_day_pct"], 50.0)
        self.assertIsNone(u["quota"]["five_hour_pct"])
        self.assertEqual(len(u["days"]), 30)


if __name__ == "__main__":
    unittest.main()
