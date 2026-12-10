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
        p_hot = mk(1011, 156811, 22222, "神评哥", "海外链融资盘没出清，先看国产半导体设备", score=10)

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


if __name__ == "__main__":
    unittest.main()
