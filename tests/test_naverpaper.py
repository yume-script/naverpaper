"""브라우저와 네이버 계정 없이 도는 단위 테스트.

  python -m unittest discover -s tests -v
"""
import json
import logging
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import naverpaper as nv  # noqa: E402
import naverpaper_mcp as m  # noqa: E402

try:
    import source_naverpaper as sp  # noqa: E402  (sqlalchemy, bs4 필요)
except ImportError:  # pragma: no cover
    sp = None

POSIX = os.name == "posix"


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self._umask = os.umask(0o022)

    def tearDown(self):
        os.umask(self._umask)
        self._tmp.cleanup()


class LoadConfigTest(TempDirTest):
    def _write(self, data):
        path = os.path.join(self.dir, "config.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)
        return path

    def test_minimal(self):
        cfg = nv.load_config(self._write({"accounts": [{"user_id": " abc ", "password": "pw"}], "data_dir": self.dir}))
        self.assertEqual(cfg["accounts"][0]["user_id"], "abc")
        self.assertTrue(cfg["accounts"][0]["keep_login"])
        self.assertEqual(cfg["discord_notify_mode"], "always")

    def test_empty_accounts(self):
        with self.assertRaises(ValueError):
            nv.load_config(self._write({"accounts": [{"user_id": ""}]}))

    def test_bad_webhook(self):
        with self.assertRaises(ValueError):
            nv.load_config(self._write({"accounts": [{"user_id": "a"}], "discord_webhook_url": "https://example.com/x"}))

    def test_gateway_key_appended(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NAVERPAPER_DISCORD_WEBHOOK", None)
            os.environ.pop("NAVERPAPER_DISCORD_GATEWAY_KEY", None)
            cfg = nv.load_config(
                self._write(
                    {
                        "accounts": [{"user_id": "a"}],
                        "discord_webhook_url": "https://script.google.com/macros/s/ABC/exec?parentId=1",
                        "discord_gateway_key": "k y",
                    }
                )
            )
        self.assertTrue(cfg["discord_webhook_url"].endswith("&key=k%20y"))


class ResolveAccountTest(unittest.TestCase):
    CFG = {"accounts": [{"user_id": "abc123"}, {"user_id": "abc999"}, {"user_id": "xyz1"}]}

    def test_full_id(self):
        self.assertEqual(m._resolve_account(self.CFG, "abc999")["user_id"], "abc999")

    def test_index(self):
        self.assertEqual(m._resolve_account(self.CFG, "3")["user_id"], "xyz1")
        self.assertIsNone(m._resolve_account(self.CFG, "4"))

    def test_unique_mask(self):
        self.assertEqual(m._resolve_account(self.CFG, "xyz•••")["user_id"], "xyz1")

    def test_ambiguous_mask_refused(self):
        self.assertIsNone(m._resolve_account(self.CFG, "abc•••"))


class ScrubTest(unittest.TestCase):
    CFG = {"accounts": [{"user_id": "myid01", "password": "secretpw"}]}

    def test_scrub(self):
        text = m._scrub("myid01 failed pw=secretpw NID_AUT=abcdef https://discord.com/api/webhooks/1/tok", self.CFG)
        self.assertNotIn("myid01", text)
        self.assertNotIn("secretpw", text)
        self.assertNotIn("abcdef", text)
        self.assertNotIn("/webhooks/1/tok", text)

    def test_clean_text(self):
        cfg = dict(self.CFG, discord_mask_ids=True)
        out = nv._clean_text("myid01 / secretpw", cfg)
        self.assertEqual(out, "myi••• / ***")


class LoginCauseTest(unittest.TestCase):
    def test_known(self):
        self.assertIn("캡차", nv.describe_login_cause("login failed reason=captcha")[0])

    def test_unknown(self):
        self.assertEqual(nv.describe_login_cause("???")[0], "원인을 알 수 없음")


class PointsReportTest(TempDirTest):
    def test_report(self):
        db = os.path.join(self.dir, "t.sqlite")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE run_history (id INTEGER PRIMARY KEY, started_at TEXT)")
        conn.execute(
            "CREATE TABLE run_account_summary (id INTEGER PRIMARY KEY, run_id INT, user_id TEXT, created_at TEXT, "
            "estimated_points INT, used_points INT, balance_after INT)"
        )
        now = datetime.now().isoformat(sep=" ")
        conn.execute("INSERT INTO run_history VALUES (1, ?)", (now,))
        conn.execute("INSERT INTO run_account_summary VALUES (1, 1, 'a', '2020-01-01 00:00:00', 10, 0, 100)")
        conn.execute("INSERT INTO run_account_summary VALUES (2, 1, 'a', ?, 5, 3, 102)", (now,))
        conn.execute("INSERT INTO run_account_summary VALUES (3, 1, 'gone', '2020-01-01 00:00:00', 0, 0, NULL)")
        conn.commit()
        conn.close()
        stats, _first, count = nv.points_report(db, ["a", "b"])
        self.assertEqual(count, 1)
        self.assertEqual(stats["a"]["all"], 15)
        self.assertEqual(stats["a"]["today"], 5)
        self.assertEqual(stats["a"]["used_all"], 3)
        self.assertEqual(stats["a"]["balance"], 102)
        self.assertIn("b", stats)
        self.assertNotIn("gone", stats)


@unittest.skipUnless(POSIX, "POSIX 권한 전용")
class PermissionTest(TempDirTest):
    def test_harden_existing(self):
        data = os.path.join(self.dir, "data")
        os.makedirs(os.path.join(data, "cookies"))
        path = os.path.join(data, "cookies", "old.json")
        open(path, "w").close()
        os.chmod(path, 0o644)
        nv.harden_data_dir(data)
        os.umask(0o022)
        self.assertEqual(_mode(path), 0o600)
        self.assertEqual(_mode(os.path.join(data, "cookies")), 0o700)
        self.assertEqual(_mode(data), 0o700)

    @unittest.skipIf(sp is None, "sqlalchemy/bs4 없음")
    def test_engine_writes_private(self):
        cookie_dir = os.path.join(self.dir, "cookies")
        sp.save_storage_state(cookie_dir, "u", {"cookies": [], "origins": []})
        sp.save_last_balance(cookie_dir, "u", 5)
        self.assertEqual(_mode(cookie_dir), 0o700)
        for name in os.listdir(cookie_dir):
            self.assertEqual(_mode(os.path.join(cookie_dir, name)), 0o600, name)
        self.assertEqual(sp.load_last_balance(cookie_dir, "u"), 5)


class BackupTest(TempDirTest):
    def test_prune(self):
        db = os.path.join(self.dir, "x.sqlite")
        open(db, "w").close()
        for i in range(7):
            open(f"{db}.bak-2020010{i}-000000", "w").close()
        backup = nv.backup_db(db, keep=5)
        left = sorted(p for p in os.listdir(self.dir) if ".bak-" in p)
        self.assertEqual(len(left), 5)
        self.assertIn(os.path.basename(backup), left)
        self.assertNotIn("x.sqlite.bak-20200100-000000", left)


class SharedLogHandlerTest(TempDirTest):
    def test_reopen_after_external_rotation(self):
        handler = nv.log_file_handler(self.dir)
        handler.setFormatter(logging.Formatter("%(message)s"))
        log = logging.getLogger("naverpaper.test.shared")
        log.handlers[:] = [handler]
        log.propagate = False
        try:
            log.warning("first")
            path = os.path.join(self.dir, "naverpaper.log")
            os.replace(path, path + ".1")  # 다른 프로세스가 순환한 상황
            log.warning("second")
            handler.flush()
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "second")
            with open(path + ".1", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "first")
        finally:
            handler.close()


class LoginTimerTest(unittest.TestCase):
    def setUp(self):
        self.closed = []
        self.released = []
        lock = types.SimpleNamespace(release=lambda: self.released.append(True))
        self.entry = {"lock": lock, "timer": threading.Timer(0, lambda: None), "timer_token": None, "attempts": 0, "busy": False}
        m._LOGIN.clear()
        m._LOGIN["u"] = self.entry
        fake_np = types.SimpleNamespace(close_login_session_sync=lambda uid: self.closed.append(uid))
        self._patch = mock.patch.object(m, "_np", return_value=fake_np)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self.entry["timer"].cancel()
        m._LOGIN.clear()

    def test_expire_skipped_while_busy(self):
        m._arm_timer("u", self.entry)
        token = self.entry["timer_token"]
        claimed, error = m._claim_login("u")
        self.assertIs(claimed, self.entry)
        self.assertEqual(error, "")
        m._login_expire("u", token)  # 제출 처리 중에 만료 타이머가 울림
        self.assertIn("u", m._LOGIN)
        self.assertEqual(self.closed, [])

    def test_second_claim_refused(self):
        m._claim_login("u")
        entry, error = m._claim_login("u")
        self.assertIsNone(entry)
        self.assertTrue(error)

    def test_stale_token_ignored(self):
        m._arm_timer("u", self.entry)
        old = self.entry["timer_token"]
        m._arm_timer("u", self.entry)
        m._login_expire("u", old)
        self.assertIn("u", m._LOGIN)

    def test_expire_when_idle(self):
        m._arm_timer("u", self.entry)
        m._login_expire("u", self.entry["timer_token"])
        self.assertNotIn("u", m._LOGIN)
        self.assertEqual(self.closed, ["u"])
        self.assertEqual(self.released, [True])


class RunSetupFailureTest(TempDirTest):
    def test_setup_failure_alerts_and_clears_state(self):
        cfg = {
            "accounts": [{"user_id": "abc123", "password": "pw12345", "nid_aut": "", "nid_ses": "", "nid_jst": ""}],
            "data_dir": self.dir,
            "discord_webhook_url": "",
            "discord_mask_ids": True,
            "stall_alert_minutes": 15,
            "max_run_minutes": 60,
        }

        def boom(**_kwargs):
            raise RuntimeError("setup failed")

        fake_np = types.SimpleNamespace(configure_browser=None, configure_pincrux=boom)
        crashes = []
        with mock.patch.object(nv, "notify_crash", lambda *a, **k: crashes.append(a)), mock.patch.object(nv.logger, "exception"):
            with self.assertRaises(RuntimeError):
                nv.cmd_run(fake_np, cfg, None)
        self.assertEqual(len(crashes), 1)
        self.assertFalse(os.path.exists(nv.run_state_path(cfg)))


@unittest.skipIf(sp is None, "sqlalchemy/bs4 없음")
class PincruxSkipTest(unittest.TestCase):
    class FakePage:
        def __init__(self, final_url=""):
            self.url = "about:blank"
            self.final_url = final_url
            self.visited = []

        async def goto(self, url, **_kwargs):
            self.visited.append(url)
            self.url = self.final_url or url

        async def wait_for_load_state(self, *_args, **_kwargs):
            return None

    def setUp(self):
        self._saved = sp.PINCRUX_LIVE_ENABLED
        sp.configure_pincrux(live_enabled=False)
        self.logs = []

    def tearDown(self):
        sp.configure_pincrux(live_enabled=self._saved)

    def _visit(self, page, link):
        import asyncio

        return asyncio.run(sp.visit_campaign_url(page, link, None, "u", self.logs.append, set()))

    def test_direct_live_link_not_opened(self):
        page = self.FakePage()
        detail = self._visit(page, "https://nsl.pincrux.com/live-view.html?bno=1")
        self.assertEqual(detail.status, "skipped")
        self.assertEqual(detail.message, sp.PINCRUX_DISABLED_MESSAGE)
        self.assertEqual(page.visited, [])

    def test_redirect_to_live_skipped(self):
        page = self.FakePage(final_url="https://nsl.pincrux.com/note.html?x=1")
        with mock.patch.object(sp, "wait_for_pincrux_source_redirect", mock.AsyncMock()):
            detail = self._visit(page, "https://external-token.pay.naver.com/abc")
        self.assertEqual(detail.status, "skipped")
        self.assertEqual(detail.message, sp.PINCRUX_DISABLED_MESSAGE)

    def test_counts(self):
        details = [
            sp.DetailResult(status="visited"),
            sp.DetailResult(status=sp.UNCONFIRMED),
            sp.DetailResult(status=sp.UNCONFIRMED),
            sp.DetailResult(status="skipped", message=sp.PINCRUX_DISABLED_MESSAGE),
            sp.DetailResult(status="skipped", message="excluded reward URL"),
        ]
        self.assertEqual(sp.count_unconfirmed(details), 2)
        self.assertEqual(sp.count_pincrux_skipped(details), 1)


class PincruxNotesTest(unittest.TestCase):
    def test_notes(self):
        ar = types.SimpleNamespace(user_id="abc123", unconfirmed_url_count=3, pincrux_skipped_count=2)
        result = types.SimpleNamespace(account_results=[ar])
        notes = nv.pincrux_notes(result, {"discord_mask_ids": True})
        self.assertEqual(len(notes), 2)
        self.assertIn("3건", notes[0])
        self.assertIn("2건", notes[1])
        self.assertNotIn("abc123", " ".join(notes))

    def test_no_notes(self):
        ar = types.SimpleNamespace(user_id="a", unconfirmed_url_count=0, pincrux_skipped_count=0)
        self.assertEqual(nv.pincrux_notes(types.SimpleNamespace(account_results=[ar]), {}), [])

    def test_config_default_skips(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"accounts": [{"user_id": "a"}], "data_dir": d}, f)
            self.assertFalse(nv.load_config(path)["pincrux_live_enabled"])

    def test_apply_settings_old_engine(self):
        calls = []

        def old_configure(click=None, wait_seconds=None, diagnostic=None):
            calls.append((click, wait_seconds, diagnostic))

        fake = types.SimpleNamespace(configure_browser=None, configure_pincrux=old_configure)
        nv.apply_engine_settings(fake, {"pincrux_live_enabled": False})
        self.assertEqual(len(calls), 1)

    def test_notes_with_blocked(self):
        ar = types.SimpleNamespace(user_id="abc123", unconfirmed_url_count=3, pincrux_skipped_count=0, pincrux_blocked_count=1)
        result = types.SimpleNamespace(account_results=[ar])
        notes = nv.pincrux_notes(result, {"discord_mask_ids": True})
        self.assertEqual(len(notes), 2)
        self.assertIn("차단(blacklist)", notes[0])
        self.assertIn("2건", notes[1])

    def test_notes_all_blocked(self):
        ar = types.SimpleNamespace(user_id="abc123", unconfirmed_url_count=2, pincrux_skipped_count=0, pincrux_blocked_count=2)
        result = types.SimpleNamespace(account_results=[ar])
        notes = nv.pincrux_notes(result, {"discord_mask_ids": True})
        self.assertEqual(len(notes), 1)
        self.assertIn("차단(blacklist)", notes[0])


@unittest.skipIf(sp is None, "sqlalchemy/bs4 없음")
class PincruxPostbackTest(unittest.TestCase):
    def test_parse_postback_ok(self):
        self.assertEqual(sp.parse_pincrux_postback('{"status":"00","point":"1"}'), ("ok", "point=1"))
        self.assertEqual(sp.parse_pincrux_postback('{"status":" 00 "}'), ("ok", "ok"))

    def test_parse_postback_blocked(self):
        self.assertEqual(
            sp.parse_pincrux_postback('{"code":"12","msg":"blacklist 처리 되었습니다."}'),
            ("blocked", "12: blacklist 처리 되었습니다."),
        )
        self.assertEqual(
            sp.parse_pincrux_postback('{"code":"99","msg":"User is in BlackList"}'),
            ("blocked", "99: User is in BlackList"),
        )

    def test_parse_postback_rejected(self):
        self.assertEqual(
            sp.parse_pincrux_postback('{"code":"03","msg":"캠페인 정보가 올바르지 않습니다."}'),
            ("rejected", "03: 캠페인 정보가 올바르지 않습니다."),
        )

    def test_parse_postback_unknown(self):
        self.assertEqual(sp.parse_pincrux_postback(""), ("unknown", ""))
        self.assertEqual(sp.parse_pincrux_postback("invalid json"), ("unknown", ""))
        self.assertEqual(sp.parse_pincrux_postback("[]"), ("unknown", ""))

    def test_watcher_url_filter(self):
        listeners = {}
        fake_context = types.SimpleNamespace(
            on=lambda event, fn: listeners.setdefault(event, []).append(fn),
            remove_listener=lambda event, fn: listeners[event].remove(fn),
        )
        watcher = sp.PincruxPostbackWatcher(fake_context)
        try:
            handler = listeners["response"][0]
            handler(types.SimpleNamespace(url="https://nsl.pincrux.com/api/postback.pin"))
            handler(types.SimpleNamespace(url="https://other.com/api/postback.pin"))
            handler(types.SimpleNamespace(url="https://nsl.pincrux.com/other.html"))
            self.assertEqual(len(watcher._responses), 1)
            self.assertEqual(watcher._responses[0].url, "https://nsl.pincrux.com/api/postback.pin")
        finally:
            watcher.close()

    def test_short_live_stops_on_blocked(self):
        import asyncio

        rows = [
            {"href": "https://nsl.pincrux.com/note.html?bno=1", "seconds": 1},
            {"href": "https://nsl.pincrux.com/note.html?bno=2", "seconds": 1},
        ]

        class FakeContext:
            def __init__(self):
                self.pages = []

            def on(self, *_args, **_kwargs):
                pass

            def remove_listener(self, *_args, **_kwargs):
                pass

            async def new_page(self):
                page = FakePage()
                self.pages.append(page)
                return page

        class FakePage:
            def __init__(self):
                self.context = FakeContext()
                self.url = "https://nsl.pincrux.com/shopping-live"

            async def goto(self, *_args, **_kwargs):
                pass

            async def wait_for_load_state(self, *_args, **_kwargs):
                pass

            async def bring_to_front(self):
                pass

            async def close(self):
                pass

        page = FakePage()

        with mock.patch.object(sp, "expand_pincrux_live_more", mock.AsyncMock()), \
             mock.patch.object(sp, "collect_pincrux_short_live_rows", mock.AsyncMock(return_value=rows)), \
             mock.patch.object(sp, "follow_pincrux_note_reward_button", mock.AsyncMock(side_effect=lambda p, s: p)), \
             mock.patch.object(sp, "wait_for_dwell_ready", mock.AsyncMock(return_value=0.0)), \
             mock.patch.object(sp, "pincrux_completion_text_present", mock.AsyncMock(return_value=False)), \
             mock.patch.object(sp, "pincrux_dwell", mock.AsyncMock(return_value=1.0)), \
             mock.patch.object(sp, "pincrux_confirm_completion", mock.AsyncMock(return_value="blocked")):
            visited, confirmed, blocked = asyncio.run(sp.handle_pincrux_short_live_cards(page, "u", lambda _m: None))

        self.assertEqual(visited, 1)
        self.assertEqual(confirmed, 0)
        self.assertTrue(blocked)


if __name__ == "__main__":
    unittest.main()
