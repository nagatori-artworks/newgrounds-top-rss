import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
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
        state = {"rankings":{"daily":g.parse_feed(sample(),5),
                             "weekly":g.parse_feed(sample(count=10),10)},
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
