from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.event_bus import EventBus, infer_event_category


class TestEventBus(unittest.TestCase):
    def test_publish_reload_since_and_trim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "events.jsonl"
            bus = EventBus(path, max_keep=10, trim_threshold=15)
            self.assertEqual(bus.latest_id(), 0)

            e1 = bus.publish(
                "[重点·盘面] -阿狼- #2601",
                "170 今天抗跌",
                group="NGA-Alang",
                level="timeSensitive",
                channels=["bark"],
            )
            e2 = bus.publish(
                "[高抛区] 科创半导体ETF 触及 0.831",
                "建议观察减仓",
                group="Sentinel",
                symbol="sh588170",
                ai_brief="AI认为上方有抛压",
            )
            e3 = bus.publish(
                "[两市量能] ↗缩转放",
                "近5分放量",
                category="volume",
            )
            self.assertEqual(e1["category"], "alang")
            self.assertEqual(e1["level"], "urgent")
            self.assertEqual(e2["category"], "sentinel")
            self.assertEqual(e3["category"], "volume")
            self.assertEqual(bus.latest_id(), 3)

            # 增量过滤
            inc = bus.since(since_id=1, categories={"sentinel", "volume"})
            self.assertEqual([x["id"] for x in inc], [2, 3])

            # 重启恢复保留自增 ID
            bus2 = EventBus(path, max_keep=10, trim_threshold=15)
            self.assertEqual(bus2.latest_id(), 3)

            # 触发自动裁剪（max_keep=50, trim_threshold=70 -> 第 70 条时裁剪为 50 条）
            bus3 = EventBus(Path(td) / "trim.jsonl", max_keep=50, trim_threshold=70)
            for i in range(70):
                bus3.publish(f"ev-{i}", f"body-{i}", category="system")
            recent = bus3.recent(limit=100)
            self.assertEqual(len(recent), 50)
            self.assertEqual(recent[0]["title"], "ev-69")
            self.assertEqual(recent[-1]["title"], "ev-20")

    def test_infer_category(self) -> None:
        self.assertEqual(infer_event_category(group="Screener", title="[缩量双跌停·12-22] 符合 1 只"), "screener")
        self.assertEqual(infer_event_category(group="NightlyReview", title="晚间复盘"), "nightly")
        self.assertEqual(infer_event_category(group="CrowdDigest", title="全楼简报"), "crowd")


if __name__ == "__main__":
    unittest.main()
