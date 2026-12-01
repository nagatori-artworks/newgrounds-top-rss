import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import generate as g


def sample(kind="daily", date="Tue, 01 Dec 2026 00:01:05 -0500", count=5):
    items = "".join(f"<item><title>{i+1}. Title &amp; {i}</title><link>https://www.newgrounds.com/portal/view/{1065305+i}</link></item>" for i in range(count))
    return f"<rss version='2.0'><channel><lastBuildDate>{date}</lastBuildDate>{items}</channel></rss>".encode()


class GeneratorTests(unittest.TestCase):
    def test_parse_and_rank(self):
        snap = g.parse_feed(sample(), 5)
        self.assertEqual(snap["date"], "2026-12-01")
        self.assertEqual(snap["items"][0]["title"], "Title & 0")
        with self.assertRaises(ValueError):
            g.parse_feed(sample(count=4), 5)

    def test_image_candidates(self):
        self.assertEqual(g.image_candidates("1065305")[0], "https://picon.ngfiles.com/1065000/flash_1065305_card_fallback.jpg")
        self.assertTrue(g.image_candidates("1065305")[1].endswith("_card.png"))

    def test_preserve_previous_and_ignore_rebuild(self):
        old = g.parse_feed(sample(), 5)
        earlier = g.parse_feed(sample(date="Mon, 30 Nov 2026 00:01:05 -0500"), 5)
        self.assertEqual(g.merge_snapshot(old, earlier), old)
        rebuilt = g.parse_feed(sample(date="Tue, 01 Dec 2026 00:02:00 -0500"), 5)
        self.assertEqual(g.merge_snapshot(old, rebuilt), old)

    def test_render_duplicate_across_rankings(self):
        state = {"rankings":{"daily":[g.parse_feed(sample(),5)],
                             "weekly":[g.parse_feed(sample(count=10),10)]},
                 "images":{"1065305":g.image_candidates("1065305")[0]},
                 "updated_at":"2026-12-01T05:30:00+00:00"}
        xml = g.render(state)
        items = ET.fromstring(xml).findall("./channel/item")
        self.assertEqual(len(items),15)
        same = [x for x in items if x.findtext("link").endswith("/1065305")]
        self.assertEqual(len(same),2)
        self.assertNotEqual(same[0].findtext("guid"),same[1].findtext("guid"))
        self.assertTrue(all(x.find(f"{{{g.MEDIA}}}thumbnail") is not None for x in same))
        self.assertIn("<img src=", same[0].findtext("description"))
        self.assertEqual(len({x.findtext("guid") for x in items}),15)
        self.assertEqual(xml,g.render(state))

    def test_history_limits_and_order(self):
        start = datetime(2026, 10, 1, tzinfo=timezone.utc)
        state = {"rankings": {}, "images": {}, "updated_at": start.isoformat()}
        for kind, count, spacing, periods in (("daily",5,1,10),("weekly",10,7,5)):
            history = []
            for i in range(periods):
                snap = g.parse_feed(sample(count=count, date=format_datetime(start + timedelta(days=i*spacing))),count)
                history = g.merge_history(kind,history,snap)
            state["rankings"][kind] = history
            self.assertEqual(len(history),g.HISTORY_LIMITS[kind])
            self.assertEqual(history[0]["date"],(start+timedelta(days=(periods-1)*spacing)).date().isoformat())
            self.assertEqual(history[-1]["date"],(start+timedelta(days=(periods-g.HISTORY_LIMITS[kind])*spacing)).date().isoformat())
        items=ET.fromstring(g.render(state)).findall("./channel/item")
        self.assertEqual(len(items),70)
        self.assertEqual(len({i.findtext("guid") for i in items}),70)
        self.assertEqual(sum(i.findtext("category")=="Daily" for i in items),40)
        self.assertEqual(sum(i.findtext("category")=="Weekly" for i in items),30)
        self.assertEqual(len([i for i in items if i.findtext("link").endswith("/1065305")]),11)

    def test_history_same_date_and_stale_response(self):
        first = g.parse_feed(sample(date="Mon, 30 Nov 2026 00:01:05 -0500"),5)
        latest = g.parse_feed(sample(),5)
        history = g.merge_history("daily",[first],latest)
        regenerated = g.parse_feed(sample(date="Tue, 01 Dec 2026 00:02:00 -0500"),5)
        self.assertEqual(g.merge_history("daily",history,regenerated),history)
        corrected = g.parse_feed(sample(date="Tue, 01 Dec 2026 00:03:00 -0500").replace(b"Title &amp; 0",b"Corrected"),5)
        updated = g.merge_history("daily",history,corrected)
        self.assertEqual(len(updated),2)
        self.assertEqual(updated[0]["items"][0]["title"],"Corrected")
        self.assertEqual(updated[1],first)
        self.assertEqual(g.merge_history("daily",updated,first),updated)
        self.assertEqual(g.merge_history("daily",updated,latest),updated)

    def test_migrate_legacy_state_and_run_independently(self):
        daily=g.parse_feed(sample(),5)
        weekly=g.parse_feed(sample(count=10,date="Wed, 25 Nov 2026 00:00:11 -0500"),10)
        images={w["id"]:g.image_candidates(w["id"])[0] for snap in (daily,weekly) for w in snap["items"]}
        legacy={"rankings":{"daily":daily,"weekly":weekly},"images":images,"updated_at":"2026-12-01T05:30:00+00:00"}
        normalized=dict(legacy,rankings=g.normalize_rankings(legacy["rankings"]))
        self.assertEqual(normalized["rankings"],{"daily":[daily],"weekly":[weekly]})
        self.assertEqual(g.normalize_rankings(normalized["rankings"]),normalized["rankings"])
        class FakeClient:
            def __init__(self, weekly_data):
                self.weekly_data=weekly_data
                self.paused=set()
            def get(self,url,**kwargs):
                if url==g.SOURCES["daily"][0]:
                    return 503,b"",""
                if url==g.SOURCES["weekly"][0]:
                    return 200,self.weekly_data,"text/xml"
                raise AssertionError("Cached thumbnails must not be fetched again")
        with TemporaryDirectory() as folder:
            root=Path(folder)
            state_path=root/"state.json"
            site=root/"site"
            feed=site/"feed.xml"
            state_path.write_text(json.dumps(legacy),encoding="utf-8")
            same_data=sample(count=10,date="Wed, 25 Nov 2026 00:00:11 -0500")
            new_data=sample(count=10,date="Wed, 02 Dec 2026 00:00:11 -0500")
            with patch.multiple(g,STATE=state_path,SITE=site,FEED=feed):
                with patch.object(g,"Client",return_value=FakeClient(same_data)):
                    g.run()
                self.assertEqual(json.loads(state_path.read_text()),normalized)
                self.assertEqual(feed.read_bytes(),g.render(normalized))
                with patch.object(g,"Client",return_value=FakeClient(new_data)):
                    g.run()
                after=json.loads(state_path.read_text())
                self.assertEqual(after["rankings"]["daily"],[daily])
                self.assertEqual(len(after["rankings"]["weekly"]),2)
                self.assertEqual(after["rankings"]["weekly"][1],weekly)
                self.assertEqual(after["images"],images)
                self.assertEqual(len(ET.fromstring(feed.read_bytes()).findall("./channel/item")),25)
                before_bytes=feed.read_bytes()
                before_state=state_path.read_bytes()
                with patch.object(g,"Client",return_value=FakeClient(new_data)):
                    g.run()
                self.assertEqual(feed.read_bytes(),before_bytes)
                self.assertEqual(state_path.read_bytes(),before_state)

    def test_fallback_only_on_missing(self):
        class Client:
            def __init__(self,status):
                self.status=status
                self.calls=[]
            def get(self,url,**kwargs):
                self.calls.append(url)
                if len(self.calls)==1:
                    return self.status,b"",""
                return 206,b"\x89PNG\r\n\x1a\nextra","image/png"
        client=Client(404)
        self.assertTrue(g.resolve_image(client,"1065305",lambda _:True).endswith(".png"))
        self.assertEqual(len(client.calls),2)
        client=Client(403)
        self.assertIsNone(g.resolve_image(client,"1065305",lambda _:True))
        self.assertEqual(len(client.calls),1)

if __name__=="__main__":
    unittest.main()
