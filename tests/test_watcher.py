import json
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watcher  # noqa: E402


class TestNgaWatcher(unittest.TestCase):
    def test_parse_nga_lite_js_with_quote_and_gb18030(self) -> None:
        raw_payload = {
            "data": {
                "__PAGE": 119,
                "__ROWS": 2367,
                "__R__ROWS_PAGE": 20,
                "__T": {"subject": "自立自强，科学技术打头阵----救赎版"},
                "__U": {"150058": {"username": "-阿狼-"}},
                "__R": {
                    "0": {
                        "pid": 889645268,
                        "lou": 2363,
                        "authorid": 150058,
                        "postdate": "2026-12-02 14:14",
                        "postdatetimestamp": 1796192040,
                        "content": (
                            "[quote][pid=889644999,47288722,7194]Reply[/pid] "
                            "[b]Post by [uid=12345]phanche[/uid] (2026-12-02 14:11):[/b]<br/><br/>"
                            "哪个？！哪个？！[/quote]<br/><br/>"
                            "。。。克莱不就是么\t你看看是不是完全符合条件。[img]./mon_202612/02/test.png[/img][s:ac:哭]"
                        ),
                        "score": 19,
                    },
                    "1": {
                        "pid": 889647733,
                        "lou": 2366,
                        "authorid": 150058,
                        "postdate": "2026-12-02 14:34",
                        "postdatetimestamp": 1796193240,
                        "content": (
                            "[quote][pid=889647475,47288722,7195]Reply[/pid] "
                            "[b]Post by [uid=67313534]管住手，单调狼头[/uid] (2026-12-02 14:31):[/b]<br/><br/>"
                            "狼大可以说说170昨天是二买位置吗？[/quote]<br/><br/>不是"
                        ),
                        "score": 30,
                    },
                },
            }
        }
        # 模拟 NGA lite=js 响应（带字面制表符与 GB18030 编码）
        js_text = "window.script_muti_get_var_store=" + json.dumps(raw_payload, ensure_ascii=False) + ";"
        raw_bytes = js_text.encode("gb18030")

        res = watcher.parse_nga_lite_js(raw_bytes, tid=47288722, target_author_id=150058)
        self.assertEqual(res.current_page, 119)
        self.assertEqual(res.total_rows, 2367)
        self.assertEqual(len(res.posts), 2)

        p0, p1 = res.posts
        self.assertEqual(p0.author_name, "-阿狼-")
        self.assertEqual(p0.quote_author, "phanche")
        self.assertEqual(p0.image_count, 1)
        self.assertEqual(p0.image_urls, ["https://img.nga.cn/attachments/mon_202612/02/test.png"])
        self.assertIn("[图片]", p0.body_text)
        self.assertIn("[哭]", p0.body_text)

        self.assertEqual(p1.pid, 889647733)
        self.assertEqual(p1.quote_author, "管住手，单调狼头")
        self.assertEqual(p1.quote_text, "狼大可以说说170昨天是二买位置吗？")
        self.assertEqual(p1.body_text, "不是")
        self.assertEqual(p1.category, "盘面")
        self.assertTrue(p1.is_urgent)

        title, body = watcher.format_post_message(p1)
        self.assertIn("[重点·盘面] -阿狼- #2366", title)
        self.assertIn("狼大可以说说170昨天是二买位置吗？", body)
        self.assertIn("不是", body)

    def test_classify_post_market_vs_chat(self) -> None:
        # 纯聊综艺/追剧 -> 闲聊
        self.assertEqual(
            watcher.classify_post("实在没有剧看了 现发4也攒够了 决定今晚看完", ""),
            "闲聊",
        )
        # 用追剧比喻国算走势（同时命中盘面词）-> 盘面优先
        self.assertEqual(
            watcher.classify_post("国算这种走势 之前我用今天是太阳雨举例过", ""),
            "盘面",
        )
        # 简短回复但引用里包含 170/二买 -> 盘面
        self.assertEqual(
            watcher.classify_post("不是", "狼大可以说说170昨天是二买位置吗？"),
            "盘面",
        )

    def test_detect_auth_and_rate_limit_errors(self) -> None:
        guest_html = "<!DOCTYPE html><html><body>访客不能直接访问，请登录</body></html>".encode("gb18030")
        with self.assertRaises(watcher.NgaAuthOrLimitError) as ctx:
            watcher.parse_nga_lite_js(guest_html, tid=47288722, target_author_id=150058)
        self.assertTrue(ctx.exception.requires_pause)

        busy_js = (
            'window.script_muti_get_var_store={"error":{"0":"服务器忙,请稍后重试"}}'
        ).encode("gb18030")
        with self.assertRaises(watcher.NgaAuthOrLimitError) as ctx2:
            watcher.parse_nga_lite_js(busy_js, tid=47288722, target_author_id=150058)
        self.assertFalse(ctx2.exception.requires_pause)

    def test_parse_nga_html_complete_page(self) -> None:
        sample_html = (
            "<!DOCTYPE html><html><head><title>在 - 自立自强，科学技术打头阵----救赎版 - 中的回复 NGA玩家社区</title></head>"
            "<body><script>"
            "__PAGE = {0:'/read.php?tid=47288722&authorid=150058&opt=262144',1:119,2:119,3:20}\n"
            'commonui.userInfo.setAll({"150058":{"uid":150058,"username":"-阿狼-"}})\n'
            "</script>"
            "<table class='forumbox postbox'><tr id='post1strow2368' class='postrow row2'>"
            "<td class='c1'><a href='nuke.php?func=ucp&uid=150058' id='postauthor2368'></a></td>"
            "<td class='c2' id='postcontainer2368'><a id='pid889648330Anchor'></a><a name='l2368'></a>"
            "<div id='postInfo2368'><span id='postdate2368'>2026-12-02 14:38</span></div>"
            "<span id='postcontent2368' class='postcontent ubbcode'>"
            "[quote][pid=889647965,47288722,7196]Reply[/pid] [b]Post by [uid=67177520]Amam2haruna[/uid] (2026-12-02 14:35):[/b]"
            "<br/><br/>狼大可以说下为什么安集走的那么弱呢[/quote]<br/>不行</span>"
            "</td></tr></table></body></html>"
        ).encode("gb18030")

        res = watcher.parse_nga_html(sample_html, tid=47288722, target_author_id=150058)
        self.assertEqual(res.current_page, 119)
        self.assertEqual(len(res.posts), 1)
        p = res.posts[0]
        self.assertEqual(p.pid, 889648330)
        self.assertEqual(p.lou, 2368)
        self.assertEqual(p.author_name, "-阿狼-")
        self.assertEqual(p.quote_author, "Amam2haruna")
        self.assertIn("安集", p.quote_text)
        self.assertEqual(p.body_text, "不行")
        self.assertEqual(p.post_date, "2026-12-02 14:38")

    def test_cookie_config_validation(self) -> None:
        self.assertFalse(watcher.is_cookie_configured(""))
        self.assertFalse(watcher.is_cookie_configured("ngaPassportUid=你的UID; ngaPassportCid=你的CID"))
        self.assertFalse(watcher.is_cookie_configured("ngaPassportUid=12345"))
        self.assertTrue(watcher.is_cookie_configured("ngaPassportUid=12345; ngaPassportCid=abcdef123456"))

        uid, cid = watcher.extract_uid_cid("lastvisit=1; ngaPassportUid=12345678; ngaPassportCid=abc123")
        self.assertEqual((uid, cid), ("12345678", "abc123"))
        rebuilt = watcher.build_cookie_string("999", "xyz", extra_cookie="lastvisit=1; ngaPassportUid=old")
        self.assertEqual(rebuilt, "ngaPassportUid=999; ngaPassportCid=xyz; lastvisit=1")

    def test_load_config_autocreate_and_gui_import(self) -> None:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            pass
        else:
            import gui  # noqa: F401

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "config.json"
            cfg = watcher.load_config(cfg_path)
            self.assertTrue(cfg_path.exists())
            self.assertEqual(cfg["tid"], 47288722)
            self.assertEqual(cfg["author_id"], 150058)
            self.assertTrue(cfg["notify"]["sound_alert"])

    def test_trading_time_detection(self) -> None:
        # 2026-12-02 为周三
        self.assertTrue(watcher.is_a_share_trading_time(datetime(2026, 12, 2, 9, 30, tzinfo=watcher.BEIJING_TZ)))
        self.assertFalse(watcher.is_a_share_trading_time(datetime(2026, 12, 2, 12, 0, tzinfo=watcher.BEIJING_TZ)))
        self.assertTrue(watcher.is_a_share_trading_time(datetime(2026, 12, 2, 14, 30, tzinfo=watcher.BEIJING_TZ)))
        self.assertFalse(watcher.is_a_share_trading_time(datetime(2026, 12, 2, 20, 0, tzinfo=watcher.BEIJING_TZ)))
        # 2026-12-05 为周六
        self.assertFalse(watcher.is_a_share_trading_time(datetime(2026, 12, 5, 10, 0, tzinfo=watcher.BEIJING_TZ)))

    def test_a_holiday_is_watched_like_a_weekend(self) -> None:
        trading_dt = datetime(2026, 12, 4, 14, 15, tzinfo=watcher.BEIJING_TZ)
        with patch.object(watcher.core_market_data, "is_market_holiday", return_value=True) as asked:
            self.assertFalse(watcher.is_a_share_trading_time(trading_dt))
            self.assertTrue(300 <= watcher.compute_next_sleep_seconds(watcher.default_config(), trading_dt) <= 600)
            asked.reset_mock()
            self.assertFalse(watcher.is_a_share_trading_time(trading_dt.replace(hour=20)))
            asked.assert_not_called()

    def test_no_digest_on_a_holiday(self) -> None:
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["features"]["attach_market_quote"] = False
        cfg["crowd"]["digest_times"] = ["10:30"]
        post = watcher.NgaPost(
            tid=47288722, pid=1000, lou=156800, author_id=11111, author_name="路人甲",
            post_date="2026-12-10 09:58", timestamp=1000, raw_content="缩量阴跌", body_text="缩量阴跌不敢买半导体",
            score=2, category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=1000&to=1",
        )
        for holiday, pushes in ((True, 0), (False, 1)):
            with (
                self.subTest(holiday=holiday),
                tempfile.TemporaryDirectory() as tmpdir,
                patch.object(watcher.core_market_data, "is_market_holiday", return_value=holiday),
                patch.object(watcher, "fetch_full_thread_recent", return_value=(7842, [post])),
                patch.object(watcher, "send_notifications", return_value=["bark"]) as send,
            ):
                state = watcher.load_state(Path(tmpdir) / "state.json")
                for clock in ((10, 0), (10, 32)):  # 头一次只建基线
                    now_ts = datetime(2026, 12, 10, *clock, tzinfo=watcher.BEIJING_TZ).timestamp()
                    watcher.check_crowd_once(cfg, state, Path(tmpdir) / "crowd_posts.jsonl", watcher.setup_logging(), now_ts=now_ts)
                self.assertEqual(send.call_count, pushes)
                self.assertEqual(state["crowd_sent_digests"], ["2026-12-10 10:30"] * pushes)

    def test_check_once_baseline_cross_page_and_mute_chat(self) -> None:
        logger = watcher.setup_logging()
        cfg = {
            "tid": 47288722,
            "author_id": 150058,
            "nga_cookie": "dummy=1",
            "mute_chat_push": True,
            "notify": {"windows_toast": False},
        }
        p_old = watcher.NgaPost(
            tid=47288722, pid=100, lou=2359, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-02 11:46", timestamp=100, raw_content="旧帖",
            body_text="旧帖", category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=100&to=1",
        )
        p_prev_new = watcher.NgaPost(
            tid=47288722, pid=101, lou=2360, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-02 13:31", timestamp=101, raw_content="放量突破",
            body_text="放量突破", category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=101&to=1",
        )
        p_chat = watcher.NgaPost(
            tid=47288722, pid=102, lou=2361, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-02 14:00", timestamp=102, raw_content="今晚看现发4",
            body_text="今晚看现发4", category="闲聊", url="https://bbs.nga.cn/read.php?tid=47288722&pid=102&to=1",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / "archive.md"
            state = {"last_pid": 0, "seen_pids": []}

            # 1) 首次运行仅建基线，不刷屏
            with patch.object(
                watcher,
                "fetch_nga_page",
                return_value=watcher.PageResult(47288722, "t", 118, 2360, 20, [p_old]),
            ):
                new_posts = watcher.check_once(cfg, state, archive, logger)
            self.assertEqual(new_posts, [])
            self.assertEqual(state["last_pid"], 100)

            # 2) 跨页新增：末页第 119 页只有 pid=102，需自动补抓第 118 页拿回 pid=101
            def fake_fetch(*, page, **kwargs):
                if page == "e":
                    return watcher.PageResult(47288722, "t", 119, 2362, 20, [p_chat])
                if page == 118:
                    return watcher.PageResult(47288722, "t", 118, 2362, 20, [p_old, p_prev_new])
                raise AssertionError(f"unexpected page {page}")

            pushed_titles: list[str] = []

            def fake_notify(title, body, url, notify_cfg, log, **kwargs):
                pushed_titles.append(title)
                return ["mock"]

            with (
                patch.object(watcher, "fetch_nga_page", side_effect=fake_fetch),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
                patch.object(watcher.time, "sleep", return_value=None),
            ):
                new_posts = watcher.check_once(cfg, state, archive, logger)

            self.assertEqual([p.pid for p in new_posts], [101, 102])
            # 只有 [盘面] 帖子推送，[闲聊] 被静音但写入归档
            self.assertEqual(len(pushed_titles), 1)
            self.assertIn("2360", pushed_titles[0])
            archive_text = archive.read_text(encoding="utf-8")
            self.assertIn("放量突破", archive_text)
            self.assertIn("今晚看现发4", archive_text)
            self.assertEqual(state["last_pid"], 102)

    def test_out_of_order_audit_delayed_post_not_dropped(self) -> None:
        """验证 NGA 卡审帖子晚于新帖放行（pid < last_pid）时仍能补抓推送，绝不漏帖。"""
        logger = watcher.setup_logging()
        cfg = {
            "tid": 47288722,
            "author_id": 150058,
            "nga_cookie": "dummy=1",
            "mute_chat_push": True,
            "notify": {"windows_toast": False},
        }
        p_base = watcher.NgaPost(
            tid=47288722, pid=100, lou=2415, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-04 14:03", timestamp=100, raw_content="基线",
            body_text="基线", category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=100&to=1",
        )
        p_delayed = watcher.NgaPost(
            tid=47288722, pid=105, lou=2416, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-04 14:14", timestamp=105, raw_content="卡审延迟放行帖",
            body_text="卡审延迟放行帖", category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=105&to=1",
        )
        p_newer = watcher.NgaPost(
            tid=47288722, pid=110, lou=2417, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-04 14:16", timestamp=110, raw_content="先过审的新帖",
            body_text="先过审的新帖", category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=110&to=1",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / "archive.md"
            state = {"last_pid": 0, "seen_pids": []}

            with patch.object(
                watcher,
                "fetch_nga_page",
                return_value=watcher.PageResult(47288722, "t", 121, 2415, 20, [p_base]),
            ):
                watcher.check_once(cfg, state, archive, logger)
            self.assertEqual(state["baseline_pid"], 100)

            # 第 1 轮：pid=105 卡审未显示，但 pid=110 先过审
            with (
                patch.object(
                    watcher,
                    "fetch_nga_page",
                    return_value=watcher.PageResult(47288722, "t", 121, 2416, 20, [p_base, p_newer]),
                ),
                patch.object(watcher, "send_notifications", return_value=["mock"]),
            ):
                got1 = watcher.check_once(cfg, state, archive, logger)
            self.assertEqual([p.pid for p in got1], [110])
            self.assertEqual(state["last_pid"], 110)

            # 第 2 轮：pid=105 审核放行出现（105 < last_pid 110）-> 必须补推！
            with (
                patch.object(
                    watcher,
                    "fetch_nga_page",
                    return_value=watcher.PageResult(47288722, "t", 121, 2417, 20, [p_base, p_delayed, p_newer]),
                ),
                patch.object(watcher, "send_notifications", return_value=["mock"]),
            ):
                got2 = watcher.check_once(cfg, state, archive, logger)
            self.assertEqual([p.pid for p in got2], [105])
            self.assertEqual(state["last_pid"], 110)

    def test_burst_mode_polling_speedup(self) -> None:
        cfg = watcher.default_config()
        trading_dt = datetime(2026, 12, 4, 14, 15, tzinfo=watcher.BEIJING_TZ)
        # 刚抓到新帖 -> 爆发跟盯模式 (10~15s)
        burst_state = {"last_new_post_ts": 1000.0}
        self.assertTrue(watcher.is_burst_mode_active(cfg, trading_dt, state=burst_state, now_ts=1060.0))
        sec_burst = watcher.compute_next_sleep_seconds(cfg, trading_dt, state=burst_state, now_ts=1060.0)
        self.assertTrue(10 <= sec_burst <= 15)
        # 超过 3 分钟 -> 恢复常规交易时段高频 (18~28s)
        self.assertFalse(watcher.is_burst_mode_active(cfg, trading_dt, state=burst_state, now_ts=1300.0))
        sec_normal = watcher.compute_next_sleep_seconds(cfg, trading_dt, state=burst_state, now_ts=1300.0)
        self.assertTrue(18 <= sec_normal <= 28)

    def test_image_url_extraction_and_bark_rich_payload(self) -> None:
        raw = "[quote]Post by [uid=1]foo[/uid] (2026-12-10 09:30):<br/>[img]./mon_202612/01/quote.png[/img][/quote]588170 放量拉升[img]./mon_202612/10/chart.png[/img]"
        qa, qt, body, imgs = watcher.extract_quote_body_and_images(raw)
        self.assertEqual(qa, "foo")
        self.assertEqual(imgs, ["https://img.nga.cn/attachments/mon_202612/10/chart.png"])
        self.assertTrue(watcher.is_urgent_post(body, qt, category="盘面"))

        captured: list[dict] = []

        def fake_post(url: str, payload: dict, timeout: int = 10) -> None:
            captured.append(payload)

        logger = watcher.setup_logging()
        with patch.object(watcher, "_http_post_json", side_effect=fake_post):
            sent = watcher.send_notifications(
                "[重点·盘面] -阿狼- #2600 (09:35)",
                "588170 放量拉升",
                "https://bbs.nga.cn/read.php?tid=47288722&pid=999&to=1",
                {"bark_url": "https://api.day.app/demo", "bark_urgent_sound": "bell"},
                logger,
                image_url=imgs[0],
                level="timeSensitive",
            )
        self.assertEqual(sent, ["bark"])
        self.assertEqual(captured[0]["image"], "https://img.nga.cn/attachments/mon_202612/10/chart.png")
        self.assertEqual(captured[0]["level"], "timeSensitive")
        self.assertEqual(captured[0]["sound"], "bell")
        self.assertEqual(captured[0]["isArchive"], 1)

    def test_edit_detection_triggers_only_on_change(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["features"]["attach_market_quote"] = False
        cfg["features"]["check_new_thread"] = False

        p_v1 = watcher.NgaPost(
            tid=47288722, pid=500, lou=2600, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-10 10:00", timestamp=500, raw_content="先看量能",
            body_text="先看量能", category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=500&to=1",
        )
        p_v2 = watcher.NgaPost(
            tid=47288722, pid=500, lou=2600, author_id=150058, author_name="-阿狼-",
            post_date="2026-12-10 10:00", timestamp=500, raw_content="先看量能，补一句：放量过前高才算二买",
            body_text="先看量能，补一句：放量过前高才算二买", category="盘面",
            url="https://bbs.nga.cn/read.php?tid=47288722&pid=500&to=1",
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / "archive.md"
            # 模拟旧版升级来的 state（已有 seen_pids 但没有 post_hashes）-> 首次记录指纹，不误报编辑
            state = {"last_pid": 500, "baseline_pid": 500, "seen_pids": [500], "post_hashes": {}}
            with patch.object(watcher, "fetch_nga_page", return_value=watcher.PageResult(47288722, "t", 130, 2600, 20, [p_v1])):
                got0 = watcher.check_once(cfg, state, archive, logger)
            self.assertEqual(got0, [])
            self.assertIn("500", state["post_hashes"])

            # 原楼内容被二次编辑 -> 必须触发 [补充编辑] 推送
            pushed: list[str] = []

            def fake_notify(title, body, url, notify_cfg, log, **kwargs):
                pushed.append(title)
                return ["mock"]

            with (
                patch.object(watcher, "fetch_nga_page", return_value=watcher.PageResult(47288722, "t", 130, 2600, 20, [p_v2])),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                got1 = watcher.check_once(cfg, state, archive, logger)
            self.assertEqual(len(got1), 1)
            self.assertTrue(got1[0].is_edited)
            self.assertEqual(len(pushed), 1)
            self.assertIn("补充编辑", pushed[0])

    def test_batch_merge_and_market_snapshot_attachment(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["features"]["attach_market_quote"] = True
        cfg["features"]["check_new_thread"] = False
        cfg["features"]["batch_merge_threshold"] = 3

        def mk_post(pid: int, lou: int, body: str) -> watcher.NgaPost:
            return watcher.NgaPost(
                tid=47288722, pid=pid, lou=lou, author_id=150058, author_name="-阿狼-",
                post_date="2026-12-10 14:05", timestamp=pid, raw_content=body,
                body_text=body, category="盘面",
                url=f"https://bbs.nga.cn/read.php?tid=47288722&pid={pid}&to=1",
            )

        posts = [
            mk_post(601, 2601, "看量能"),
            mk_post(602, 2602, "170 今天抗跌"),
            mk_post(603, 2603, "别乱动"),
        ]
        pushed: list[tuple[str, str, dict]] = []

        def fake_notify(title, body, url, notify_cfg, log, **kwargs):
            pushed.append((title, body, kwargs))
            return ["bark"]

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / "archive.md"
            state = {"last_pid": 600, "baseline_pid": 600, "seen_pids": [600], "post_hashes": {}}
            with (
                patch.object(watcher, "fetch_nga_page", return_value=watcher.PageResult(47288722, "t", 130, 2603, 20, posts)),
                patch.object(watcher, "fetch_market_snapshot", return_value="科创50 +0.52% | 588170 0.812(+1.37%) | 两市 1.52万亿"),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                got = watcher.check_once(cfg, state, archive, logger)
            self.assertEqual(len(got), 3)
            # 3 条合并为 1 条汇总推送，且含重点词 170 触发 timeSensitive + 附带行情
            self.assertEqual(len(pushed), 1)
            self.assertIn("重点汇总", pushed[0][0])
            self.assertIn("588170 0.812(+1.37%)", pushed[0][1])
            self.assertEqual(pushed[0][2].get("level"), "timeSensitive")
            # JSONL 持久化保留全部 3 条明细
            saved = watcher.load_recent_posts_jsonl(Path(tmpdir) / "recent_posts.jsonl")
            self.assertEqual(len(saved), 3)

    def test_error_backoff_and_failure_tracker_alert_recovery(self) -> None:
        # 交易时段前两次 6s/12s 快重试，上限 90s
        self.assertEqual(watcher.compute_error_backoff_seconds(1, is_trading=True), 6)
        self.assertEqual(watcher.compute_error_backoff_seconds(2, is_trading=True), 12)
        self.assertEqual(watcher.compute_error_backoff_seconds(10, is_trading=True), 90)
        self.assertEqual(watcher.compute_error_backoff_seconds(1, is_trading=False), 15)

        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["features"]["error_alert_threshold"] = 3
        tracker = watcher.FailureTracker()
        alerts: list[str] = []

        def fake_notify(title, body, url, notify_cfg, log, **kwargs):
            alerts.append(title)
            return ["bark"]

        with patch.object(watcher, "send_notifications", side_effect=fake_notify):
            tracker.record_error("SSL EOF", cfg, logger)
            tracker.record_error("SSL EOF", cfg, logger)
            self.assertEqual(alerts, [])
            tracker.record_error("SSL EOF", cfg, logger)
            self.assertEqual(len(alerts), 1)
            self.assertIn("告警", alerts[0])
            # 第 4 次失败不重复刷告警
            tracker.record_error("SSL EOF", cfg, logger)
            self.assertEqual(len(alerts), 1)
            # 恢复后自动推一条恢复通知
            tracker.record_success(cfg, logger)
            self.assertEqual(len(alerts), 2)
            self.assertIn("恢复", alerts[1])

    def test_new_thread_auto_discovery_and_dedup(self) -> None:
        sample_html = (
            "<html><body>"
            "<a href='/read.php?tid=47288722' id='t_tt1_0' class='topic'>自立自强，科学技术打头阵----救赎版</a>"
            "<a href='/read.php?tid=47999999' id='t_tt1_1' class='topic'>2027 新主帖：国产替代新周期</a>"
            "</body></html>"
        ).encode("gb18030")
        parsed = watcher.parse_author_threads_html(sample_html)
        self.assertEqual(parsed[0], (47999999, "2027 新主帖：国产替代新周期"))

        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        state: dict = {"last_thread_check_ts": 0.0, "notified_new_tids": []}
        alerts: list[str] = []

        def fake_notify(title, body, url, notify_cfg, log, **kwargs):
            alerts.append(title)
            return ["bark"]

        t0 = datetime(2026, 12, 10, 10, 0, tzinfo=watcher.BEIJING_TZ).timestamp()
        with (
            patch.object(watcher, "fetch_author_threads", return_value=parsed),
            patch.object(watcher, "send_notifications", side_effect=fake_notify),
        ):
            found1 = watcher.maybe_check_new_thread(cfg, state, logger, now_ts=t0)
            # 10 分钟后仍在冷却期内，不重复查
            found2 = watcher.maybe_check_new_thread(cfg, state, logger, now_ts=t0 + 600)
            # 40 分钟后冷却结束，但该 tid 已通知过，不再重复推
            found3 = watcher.maybe_check_new_thread(cfg, state, logger, now_ts=t0 + 2400)
        self.assertEqual(len(found1), 1)
        self.assertEqual(found2, [])
        self.assertEqual(found3, [])
        self.assertEqual(len(alerts), 1)
        self.assertIn("47999999", alerts[0])

    def test_serverchan_max_v3_and_turbo_requests(self) -> None:
        self.assertEqual(
            watcher.build_serverchan_url("scx-1024-mySecretToken24"),
            "https://1024.max.ft07.com/v1/send",
        )
        self.assertEqual(
            watcher.build_serverchan_url("SCT123456abcdef"),
            "https://sctapi.ftqq.com/SCT123456abcdef.send",
        )
        self.assertEqual(
            watcher.build_serverchan_url("sctp9876tXYZ123"),
            "https://9876.push.ft07.com/send/sctp9876tXYZ123.send",
        )
        self.assertEqual(
            watcher.build_serverchan_url("https://1024.max.ft07.com/scx-1024-abc.send"),
            "https://1024.max.ft07.com/scx-1024-abc.send",
        )

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"code":0,"message":"success"}'

        captured_reqs: list = []

        def fake_urlopen(req, timeout=10):
            captured_reqs.append(req)
            return _FakeResp()

        logger = watcher.setup_logging()
        # 1) 验证 Server酱·Max: /v1/send + Bearer 鉴权 + JSON body + 图片 Markdown + 重点标签
        with patch.object(watcher.urllib_request, "urlopen", side_effect=fake_urlopen):
            sent = watcher.send_notifications(
                "[重点·盘面] -阿狼- #2605 (10:05)",
                "588170 放量突破\n行情：科创50 +1.11%",
                "https://bbs.nga.cn/read.php?tid=47288722&pid=1&to=1",
                {"serverchan_sendkey": "scx-1024-mySecretToken24"},
                logger,
                image_url="https://img.nga.cn/attachments/mon_202612/10/test.png",
                level="timeSensitive",
            )
        self.assertEqual(sent, ["serverchan"])
        req_max = captured_reqs[0]
        self.assertEqual(req_max.full_url, "https://1024.max.ft07.com/v1/send")
        self.assertEqual(req_max.get_header("Authorization"), "Bearer scx-1024-mySecretToken24")
        self.assertIn("application/json", req_max.get_header("Content-type"))
        body_json = json.loads(req_max.data.decode("utf-8"))
        self.assertIn("img.nga.cn", body_json["desp"])
        self.assertEqual(body_json["tags"], "重点|NGA")

        # 2) 验证 Server酱³ (sctp...) 也走 JSON 且命中正确子域名
        captured_reqs.clear()
        with patch.object(watcher.urllib_request, "urlopen", side_effect=fake_urlopen):
            sent_v3 = watcher.send_notifications(
                "[盘面] -阿狼- #2606 (10:10)",
                "缩量震荡",
                "https://bbs.nga.cn/read.php?tid=47288722&pid=2&to=1",
                {"serverchan_sendkey": "sctp9876tXYZ123"},
                logger,
            )
        self.assertEqual(sent_v3, ["serverchan"])
        self.assertEqual(captured_reqs[0].full_url, "https://9876.push.ft07.com/send/sctp9876tXYZ123.send")

    def test_parse_nga_html_extracts_score_from_postarg(self) -> None:
        sample_html = (
            "<!DOCTYPE html><html><head><title>救赎版 NGA玩家社区</title></head><body>"
            "<script>__PAGE = {0:'/read.php?tid=47288722',1:7840,2:7840,3:20}\n"
            'commonui.userInfo.setAll({"21209382":{"uid":21209382,"username":"老哥A"}})</script>'
            "<table class='forumbox postbox'><tr id='post1strow156783' class='postrow row1'>"
            "<td class='c1'><a href='nuke.php?func=ucp&uid=21209382'></a></td>"
            "<td class='c2'><a id='pid890433990Anchor'></a>"
            "<div id='postInfo156783'><span id='postdate156783'>2026-12-10 09:36</span></div>"
            "<span id='postcontent156783'>问题是拔网线的130E不能作数吧</span>"
            "</td></tr></table><script>"
            "commonui.postArg.proc( 156783, $('postcontainer156783'),$('postsubject156783'),"
            "$('postcontent156783'),$('postsign156783'),$('posterinfo156783'),$('postInfo156783'),"
            "$('postBtnPos156783'), null,null,890433990,0, null,'21209382',1796866616,'0,12,0','33','','','8 Android','',null,0 )"
            "</script></body></html>"
        ).encode("gb18030")
        res = watcher.parse_nga_html(sample_html, tid=47288722, target_author_id=0)
        self.assertEqual(len(res.posts), 1)
        self.assertEqual(res.posts[0].score, 12)
        self.assertEqual(res.posts[0].author_name, "老哥A")

    def test_crowd_observation_watch_authors_high_score_and_digest(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["features"]["attach_market_quote"] = False
        cfg["crowd"]["watch_authors"] = [67373702]
        cfg["crowd"]["watch_author_names"] = {"67373702": "牢宫"}
        cfg["crowd"]["high_score_threshold"] = 8
        cfg["crowd"]["high_score_min_chars"] = 35
        cfg["crowd"]["digest_times"] = ["10:30"]

        def mk(pid: int, lou: int, uid: int, name: str, body: str, score: int = 0) -> watcher.NgaPost:
            return watcher.NgaPost(
                tid=47288722, pid=pid, lou=lou, author_id=uid, author_name=name,
                post_date="2026-12-10 10:28", timestamp=pid, raw_content=body,
                body_text=body, score=score, category="盘面",
                url=f"https://bbs.nga.cn/read.php?tid=47288722&pid={pid}&to=1",
            )

        p_init = mk(1000, 156800, 11111, "路人甲", "缩量阴跌不敢买半导体", score=2)
        p_watch = mk(1010, 156810, 67373702, "牢宫", "170 今天抗跌，看 10:30 能不能补量", score=3)
        p_hot = mk(
            1011, 156811, 22222, "神评哥",
            "海外链融资盘还没自然洗清，今天缩量反抽很难一口气冲过去，先看国产半导体设备承接力度再说",
            score=10,
        )

        pushed: list[tuple[str, str, dict]] = []

        def fake_notify(title, body, url, notify_cfg, log, **kwargs):
            pushed.append((title, body, kwargs))
            return ["bark", "serverchan"]

        t_init = datetime(2026, 12, 10, 10, 0, tzinfo=watcher.BEIJING_TZ).timestamp()
        t_digest = datetime(2026, 12, 10, 10, 32, tzinfo=watcher.BEIJING_TZ).timestamp()

        with tempfile.TemporaryDirectory() as tmpdir:
            crowd_jsonl = Path(tmpdir) / "crowd_posts.jsonl"
            state = watcher.load_state(Path(tmpdir) / "state.json")

            # 1) 首次初始化全楼只建基线，不推送
            with (
                patch.object(watcher, "fetch_full_thread_recent", return_value=(7842, [p_init])),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                posts0, summary0 = watcher.check_crowd_once(cfg, state, crowd_jsonl, logger, now_ts=t_init)
            self.assertEqual(len(posts0), 1)
            self.assertEqual(pushed, [])
            self.assertTrue(state["crowd_initialized"])

            # 2) 10:32 再次巡检：应分别推 1 条副观察、1 条全楼高赞、1 条 10:30 定时简报
            with (
                patch.object(watcher, "fetch_full_thread_recent", return_value=(7842, [p_init, p_watch, p_hot])),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                posts1, summary1 = watcher.check_crowd_once(cfg, state, crowd_jsonl, logger, now_ts=t_digest)
            self.assertEqual(len(posts1), 3)
            self.assertTrue(any(t["topic"] == "半导体/170" for t in summary1["hot_topics"]))
            titles = [t for t, _, _ in pushed]
            self.assertTrue(any("观察·牢宫" in t for t in titles))
            self.assertTrue(any("全楼高赞 👍10" in t for t in titles))
            self.assertTrue(any("全楼观察简报 10:30" in t for t in titles))
            self.assertEqual(len(pushed), 3)

            # 3) 2 分钟后再检查相同内容：绝不重复推送
            with (
                patch.object(watcher, "fetch_full_thread_recent", return_value=(7842, [p_init, p_watch, p_hot])),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                watcher.check_crowd_once(cfg, state, crowd_jsonl, logger, now_ts=t_digest + 120)
            self.assertEqual(len(pushed), 3)

    def test_crowd_high_score_quality_filter_and_batch_merge(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["features"]["attach_market_quote"] = False
        cfg["crowd"]["high_score_threshold"] = 12
        cfg["crowd"]["high_score_min_chars"] = 35
        cfg["crowd"]["high_score_require_market"] = True
        cfg["crowd"]["digest_enabled"] = False

        def mk(pid: int, lou: int, uid: int, name: str, body: str, score: int, cat: str = "盘面", img_cnt: int = 0) -> watcher.NgaPost:
            return watcher.NgaPost(
                tid=47288722, pid=pid, lou=lou, author_id=uid, author_name=name,
                post_date="2026-12-10 13:30", timestamp=pid, raw_content=body,
                body_text=body, image_count=img_cnt,
                image_urls=["https://img.nga.cn/attachments/mon_202612/10/a.jpg"] if img_cnt else [],
                score=score, category=cat,
                url=f"https://bbs.nga.cn/read.php?tid=47288722&pid={pid}&to=1",
            )

        p_short_joke = mk(2001, 158300, 30001, "段子手", "笑死，追高今天又挨十个点", score=15)
        p_chat_long = mk(2002, 158301, 30002, "剧粉", "现发4这期节目笑到抽搐，编剧节奏太稳了完全不需要动脑子看了一整晚", score=18, cat="闲聊")
        p_anon_troll = mk(2005, 158304, 0, "UID0", "没事儿干，开串！你们这170什么东西啊追进来就亏十五个点割了割了", score=22)
        p_meme_img = mk(2006, 158305, 30005, "图哥粉", "我知道有一个人在铁盒 [图片]", score=19, img_cnt=1)
        p_emoji_pad = mk(2007, 158306, 30006, "诗人", "开灵车我也认[怕][喘][上][心][哭笑][狗头][doge]170冲啊冲啊冲啊[喘][喘]", score=18)
        p_good1 = mk(2003, 158302, 30003, "理性派A", "今天588170摸到7.21大级别右肩套牢区才出现放量长上影，重点观察明天回踩缩量承接情况", score=14)
        p_good2 = mk(2004, 158303, 30004, "理性派B", "大光昨天缩量是拔网线导致，今天半日放量拉不上去就是明证，没自然软着陆前半导体难单边", score=16)
        p_good_chart = mk(2008, 158307, 30007, "技术党", "588170六十分钟均线收敛结构非常标准，附支撑位对比图给兄弟们参考", score=15, img_cnt=1)
        p_watch_dup = mk(2009, 158308, 67374580, "zippo579", "当月中证1000贴水被打成升水，资金确实在切小票，观察588170缩量承接情况再做判断", score=20)
        cfg["crowd"]["watch_authors"] = [67374580]
        cfg["crowd"]["watch_author_names"] = {"67374580": "zippo579"}

        pushed: list[tuple[str, str, dict]] = []

        def fake_notify(title, body, url, notify_cfg, log, **kwargs):
            pushed.append((title, body, kwargs))
            return ["bark"]

        t0 = datetime(2026, 12, 10, 13, 30, tzinfo=watcher.BEIJING_TZ).timestamp()
        with tempfile.TemporaryDirectory() as tmpdir:
            crowd_jsonl = Path(tmpdir) / "crowd_posts.jsonl"
            state = {
                "crowd_initialized": True,
                "crowd_baseline_pid": 2000,
                "crowd_pushed_watch_pids": [],
                "crowd_pushed_hot_pids": [],
                "crowd_sent_digests": [],
            }
            with (
                patch.object(
                    watcher,
                    "fetch_full_thread_recent",
                    return_value=(7915, [p_short_joke, p_chat_long, p_anon_troll, p_meme_img, p_emoji_pad, p_good1, p_good2, p_good_chart, p_watch_dup]),
                ),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                cached, _ = watcher.check_crowd_once(cfg, state, crowd_jsonl, logger, now_ts=t0, force=True)

            # 9条都进入网页全楼缓存；副观察 zippo579 单推1条且不再进高赞汇总；高赞汇总仅推3条真干货
            self.assertEqual(len(cached), 9)
            self.assertEqual(len(pushed), 2)
            self.assertIn("观察·zippo579", pushed[0][0])
            self.assertIn("全楼高赞汇总 (3条)", pushed[1][0])
            self.assertIn("理性派A", pushed[1][1])
            self.assertIn("理性派B", pushed[1][1])
            self.assertIn("技术党", pushed[1][1])
            for noise_name in ("段子手", "剧粉", "UID0", "图哥粉", "诗人", "zippo579"):
                self.assertNotIn(noise_name, pushed[1][1])

    def test_fetch_full_thread_recent_partial_fallback(self) -> None:
        p_last = watcher.NgaPost(
            tid=47288722, pid=3002, lou=159001, author_id=12345, author_name="楼友A",
            post_date="2026-12-10 14:50", timestamp=3002, raw_content="末页数据正常",
            body_text="末页数据正常", category="盘面",
            url="https://bbs.nga.cn/read.php?tid=47288722&pid=3002&to=1",
        )

        def fake_fetch(*, page, **kwargs):
            if page == "e":
                return watcher.PageResult(47288722, "t", 7950, 159001, 20, [p_last])
            raise watcher.NgaFetchError("NGA 页面未包含任何帖子内容，稍后重试。")

        with (
            patch.object(watcher, "fetch_nga_page", side_effect=fake_fetch),
            patch.object(watcher.time, "sleep", return_value=None),
        ):
            cur_p, posts = watcher.fetch_full_thread_recent(tid=47288722, cookie="dummy=1", pages=2)
        self.assertEqual(cur_p, 7950)
        self.assertEqual([p.pid for p in posts], [3002])

    def test_ai_crowd_digest_success_and_fallback(self) -> None:
        logger = watcher.setup_logging()
        cfg = watcher.default_config()
        cfg["notify"] = {"windows_toast": False}
        cfg["features"]["attach_market_quote"] = False
        cfg["crowd"]["push_high_score"] = False
        cfg["crowd"]["digest_times"] = ["15:08"]
        cfg["ai"] = {
            "enabled": True,
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "sk-test-123456",
            "model": "deepseek-chat",
            "timeout_sec": 20,
            "use_in_digest": True,
            "custom_prompt": "重点看588170",
        }

        p_crowd = watcher.NgaPost(
            tid=47288722, pid=4001, lou=159100, author_id=55555, author_name="楼友X",
            post_date="2026-12-10 15:05", timestamp=4001, raw_content="170收红其实算抗跌了，别被长上影吓出去",
            body_text="170收红其实算抗跌了，别被长上影吓出去", score=8, category="盘面",
            url="https://bbs.nga.cn/read.php?tid=47288722&pid=4001&to=1",
        )

        captured_reqs: list = []

        class _FakeAiResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "choices": [{
                        "finish_reason": "stop",
                        "message": {
                            "reasoning_content": "先分析楼友正反情绪与关键位...",
                            "content": "情绪温度：52分 - 分歧回温\n核心分歧与线索：关注170长上影承接",
                        },
                    }]
                }).encode("utf-8")

        def fake_urlopen(req, timeout=20):
            captured_reqs.append(req)
            return _FakeAiResp()

        pushed: list[tuple[str, str]] = []

        def fake_notify(title, body, url, notify_cfg, log, **kwargs):
            pushed.append((title, body))
            return ["bark"]

        t_slot = datetime(2026, 12, 10, 15, 10, tzinfo=watcher.BEIJING_TZ).timestamp()
        with tempfile.TemporaryDirectory() as tmpdir:
            crowd_jsonl = Path(tmpdir) / "crowd_posts.jsonl"
            state = {
                "crowd_initialized": True,
                "crowd_baseline_pid": 4000,
                "crowd_pushed_watch_pids": [],
                "crowd_pushed_hot_pids": [],
                "crowd_sent_digests": [],
            }
            # 1) AI 正常返回 -> 发 [AI全楼简报 15:08] 并持久化 latest_ai_summary.json
            with (
                patch.object(watcher, "fetch_full_thread_recent", return_value=(7955, [p_crowd])),
                patch.object(watcher.urllib_request, "urlopen", side_effect=fake_urlopen),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                watcher.check_crowd_once(cfg, state, crowd_jsonl, logger, now_ts=t_slot, force=True)

            self.assertEqual(len(captured_reqs), 1)
            self.assertEqual(captured_reqs[0].full_url, "https://api.deepseek.com/v1/chat/completions")
            self.assertEqual(captured_reqs[0].get_header("Authorization"), "Bearer sk-test-123456")
            req_payload = json.loads(captured_reqs[0].data.decode("utf-8"))
            self.assertGreaterEqual(req_payload.get("max_tokens", 0), 4096)
            self.assertEqual(len(pushed), 1)
            self.assertIn("AI全楼简报 15:08", pushed[0][0])
            self.assertIn("分歧回温", pushed[0][1])
            saved_ai = watcher.load_latest_ai_summary(Path(tmpdir) / "latest_ai_summary.json")
            self.assertEqual(saved_ai.get("model"), "deepseek-chat")

            # 2) AI 接口异常时自动降级为规则简报，不抛异常
            state["crowd_sent_digests"] = []
            pushed.clear()
            with (
                patch.object(watcher, "fetch_full_thread_recent", return_value=(7955, [p_crowd])),
                patch.object(watcher.urllib_request, "urlopen", side_effect=TimeoutError("ai timeout")),
                patch.object(watcher, "send_notifications", side_effect=fake_notify),
            ):
                watcher.check_crowd_once(cfg, state, crowd_jsonl, logger, now_ts=t_slot, force=True)
            self.assertEqual(len(pushed), 1)
            self.assertIn("全楼观察简报 15:08", pushed[0][0])

    def test_bark_truncates_oversized_body_while_serverchan_keeps_full(self) -> None:
        logger = watcher.setup_logging()
        long_body = ("盘后复盘剧本内容测试行1234567890\n") * 150
        self.assertGreater(len(long_body.encode("utf-8")), 4000)

        bark_payloads: list[dict] = []
        sc_bodies: list[str] = []

        def fake_post(url, payload, timeout=10):
            bark_payloads.append(payload)

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"code":0}'

        def fake_urlopen(req, timeout=10):
            from urllib import parse as _up
            sc_bodies.append(_up.unquote_plus(req.data.decode("utf-8")))
            return _FakeResp()

        ncfg = {
            "windows_toast": False,
            "bark_url": "https://api.day.app/demo",
            "serverchan_sendkey": "SCT123456",
        }
        with (
            patch.object(watcher, "_http_post_json", side_effect=fake_post),
            patch.object(watcher.urllib_request, "urlopen", side_effect=fake_urlopen),
        ):
            sent = watcher.send_notifications("[盘后复盘剧本]", long_body, "https://bbs.nga.cn", ncfg, logger, group="NGA-Nightly")

        self.assertEqual(sent, ["bark", "serverchan"])
        self.assertEqual(len(bark_payloads), 1)
        self.assertLessEqual(len(bark_payloads[0]["body"].encode("utf-8")), 3400)
        self.assertIn("完整剧本请打开 Web 后台查看", bark_payloads[0]["body"])
        self.assertEqual(len(sc_bodies), 1)
        self.assertIn("盘后复盘剧本内容测试行", sc_bodies[0])
        self.assertGreater(len(sc_bodies[0].encode("utf-8")), 4000)
        self.assertNotIn("完整剧本请打开 Web 后台查看", sc_bodies[0])

    def test_parse_nga_html_balanced_postcontent_no_tail_leak(self) -> None:
        """回归测试：postcontent 后紧跟外层 </span> + 附件/脚本/分页栏时绝不向后吞掉页面代码。"""
        sample_html = (
            "<html><head><title>测试主帖 NGA玩家社区</title></head><body>"
            "<script>__PAGE = {0:'/read.php?tid=47288722',1:141,2:141,3:20};"
            "commonui.userInfo.setAll({\"150058\":{\"uid\":150058,\"username\":\"-阿狼-\"}})</script>"
            "<table><tr id='post1strow2807'>"
            "<a href='nuke.php?func=ucp&uid=150058'>-阿狼-</a>"
            "<a id='pid891633682Anchor'></a>"
            "<span id='postdate2807'>2026-12-22 15:01</span>"
            "<span id='postcontentandsubject2807'>"
            "<span id='postcontent2807' class='postcontent ubbcode'>呐 收盘了 <span class='silver'>注</span> [img]./a.jpg[/img]</span>"
            "</span><h4 class='silver subtitle postbodysubtitle'>附件</h4><span id='postattach2807'>附件区</span>"
            "<div id='postsign2807' class='x'></div></td></tr>"
            "<tr id='post1strow2810'>"
            "<a href='nuke.php?func=ucp&uid=150058'>-阿狼-</a>"
            "<a id='pid891634919Anchor'></a>"
            "<span id='postdate2810'>2026-12-22 15:11</span>"
            "<span id='postcontentandsubject2810'>"
            "<span id='postcontent2810' class='postcontent ubbcode'>只做好我最擅长的方向。</span>"
            "</span>\t<div class='clear'></div><div id='postsign2810'></div></td></tr></table>"
            "<script>commonui.postArg.proc(2810)</script>"
            "<span id='pageBtnHere' class='x'></span>"
            "</body></html>"
        ).encode("gb18030")

        res = watcher.parse_nga_html(sample_html, tid=47288722, target_author_id=150058)
        self.assertEqual(len(res.posts), 2)
        by_lou = {p.lou: p for p in res.posts}
        self.assertNotIn("postattach", by_lou[2807].body_text)
        self.assertNotIn("</span>", by_lou[2807].body_text)
        self.assertIn("呐 收盘了", by_lou[2807].body_text)
        self.assertEqual(by_lou[2810].body_text, "只做好我最擅长的方向。")
        self.assertNotIn("pageBtnHere", by_lou[2810].body_text)
        self.assertNotIn("postArg.proc", by_lou[2810].body_text)

    def test_append_recent_posts_jsonl_dedups_edited_pid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "recent_posts.jsonl"
            p1 = watcher.NgaPost(
                tid=47288722, pid=891634919, lou=2810, author_id=150058, author_name="-阿狼-",
                post_date="2026-12-22 15:11", timestamp=1797923460, raw_content="初版",
                quote_author="", quote_text="", body_text="初版内容", image_count=0,
                image_urls=[], category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=891634919&to=1",
            )
            p1_edit = watcher.NgaPost(
                tid=47288722, pid=891634919, lou=2810, author_id=150058, author_name="-阿狼-",
                post_date="2026-12-22 15:11", timestamp=1797923460, raw_content="编辑版",
                quote_author="", quote_text="", body_text="编辑后完整内容", image_count=0,
                image_urls=[], category="盘面", url="https://bbs.nga.cn/read.php?tid=47288722&pid=891634919&to=1",
                is_edited=True,
            )
            watcher.append_recent_posts_jsonl(jpath, [p1])
            watcher.append_recent_posts_jsonl(jpath, [p1_edit])
            loaded = watcher.load_recent_posts_jsonl(jpath, limit=20)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["body_text"], "编辑后完整内容")
            self.assertTrue(loaded[0]["is_edited"])


if __name__ == "__main__":
    unittest.main()
