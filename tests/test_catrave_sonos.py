#!/usr/bin/env python3
"""Offline tests: no network, no YouTube. Run: python3 -m unittest discover tests"""
import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import catrave_sonos as cs  # noqa: E402

SELECTOR_URL = (
    "https://thecatrave.com/selector?mode=all"
    "&genre=electro&genre=techno&genre=house"
    "&skipChannel=NTS+Radio&skipChannel=Cercle#PX96FoT8yW4"
)

FIXTURE = [
    {"videoId": "PX96FoT8yW4", "title": "Opening Set", "channel": "Boiler Room",
     "genres": ["techno", "house"], "views": 5_000_000, "likes": 40_000,
     "duration": 3600, "year": 2024},
    {"id": "aaaaaaaaaaa", "title": "Electro Hour", "channelName": "HÖR",
     "genre": "electro, experimental", "viewCount": "1.2M", "duration": "1:02:03"},
    {"video_id": "bbbbbbbbbbb", "title": "Skipped Channel Set", "channel": "NTS Radio",
     "genres": ["house"], "views": 9_000_000},
    {"videoId": "ccccccccccc", "title": "Wrong Genre", "channel": "Boiler Room",
     "genres": ["drum and bass"], "views": 9_000_000},
    {"videoId": "ddddddddddd", "title": "Untagged", "channel": "Boiler Room",
     "views": 9_000_000},
    {"url": "https://www.youtube.com/watch?v=eeeeeeeeeee", "title": "House Party",
     "author": "Mixmag", "tags": ["house"], "views": 100},
    {"title": "Not a set at all"},
]


class FilterTests(unittest.TestCase):
    def test_parse_selector_url(self):
        f = cs.parse_selector_url(SELECTOR_URL.replace("mode=all", "mode=popular"))
        self.assertEqual(f["mode"], "popular")
        self.assertEqual(f["genres"], ["electro", "techno", "house"])
        self.assertEqual(f["skip_channels"], ["NTS Radio", "Cercle"])
        self.assertEqual(f["start_video_id"], "PX96FoT8yW4")

    def test_real_config_url(self):
        # Donovan's Dec 19, 2026 filter: Tomorrowland + Boiler Room only,
        # pop/experimental/electronic/progressive house, Popular.
        cfg = cs.load_config(str(Path(__file__).parent.parent / "config.json"))
        f = cs.parse_selector_url(cfg["selector_url"])
        self.assertEqual(f["mode"], "popular")
        self.assertEqual(f["genres"], ["pop", "experimental", "electronic",
                                       "progressive house"])
        self.assertEqual(f["include_channels"], ["Tomorrowland", "Boiler Room"])
        self.assertEqual(f["skip_channels"], [])
        self.assertEqual(f["start_video_id"], "")

    def test_normalize_and_filter(self):
        records = cs.dedupe_records(cs.extract_records({"sets": FIXTURE}))
        self.assertEqual(len(records), 6)
        pool = cs.filter_sets(records, cs.parse_selector_url(SELECTOR_URL))
        ids = {s["video_id"] for s in pool}
        # any-genre match, skipped channel out, wrong genre out, untagged out
        self.assertEqual(ids, {"PX96FoT8yW4", "aaaaaaaaaaa", "eeeeeeeeeee"})
        electro = next(s for s in pool if s["video_id"] == "aaaaaaaaaaa")
        self.assertEqual(electro["views"], 1_200_000)
        self.assertEqual(electro["duration"], 3723)

    def test_popular_keeps_top_decile(self):
        # Verified live: 22,604 genre/channel matches -> 2,261 popular.
        sets = [{"video_id": f"{i:011d}", "title": f"Set {i}", "channel": "HÖR",
                 "genres": ["house"], "views": i * 1000, "likes": 0,
                 "duration": 3600, "year": 2024} for i in range(20)]
        filt = cs.parse_selector_url(
            "https://thecatrave.com/selector?mode=popular&genre=house")
        pool = cs.filter_sets(sets, filt)
        self.assertEqual(len(pool), 2)  # ceil(20/10)
        self.assertEqual({s["views"] for s in pool}, {19000, 18000})
        # Picks inside the popular pool are uniform.
        self.assertEqual(cs.mode_weight("popular", pool[0]), 1.0)

    def test_display_record_and_embedded_catalogue(self):
        # Shape as displayed on the Selector: artist, "1h 28m", "329K".
        rec = cs.normalize_record({
            "id": "PX96FoT8yW4", "artist": "Lauren Lane",
            "channel": "Tomorrowland", "year": 2017,
            "duration": "1h 28m", "views": "329K", "genres": ["tech house"]})
        self.assertEqual(rec["title"], "Lauren Lane")
        self.assertEqual(rec["duration"], 5280)
        self.assertEqual(rec["views"], 329000)
        embedded = ('<script>window.SETS=[{"id":"PX96FoT8yW4",'
                    '"artist":"Lauren Lane","channel":"Tomorrowland",'
                    '"genres":["tech house"],"views":329000}];'
                    'console.log("done")</script>')
        records = cs._records_from_text(embedded)
        self.assertEqual([r["video_id"] for r in records], ["PX96FoT8yW4"])

    def test_compact_catalogue_format(self):
        # Live shape verified 2026-12-20: {"b": channels, "g": genres,
        # "s": [[video_id, title, channel_idx, year, duration, views,
        # likes, [genre_idx, ...]], ...]}. Reading rows as plain tuples
        # made channel "0"/"1" and matched nothing (matching_sets: 0).
        compact = {
            "b": ["Boiler Room", "Tomorrowland"],
            "g": ["pop", "electronic"],
            "s": [
                ["aaaaaaaaaaa", "BR Set", 0, 2024, 3600, 1000, 10, [1]],
                ["bbbbbbbbbbb", "TL Set", 1, 2025, 3700, 2000, -1, [0, 1]],
                ["ccccccccccc", "No Genres", 1, 2025, 3700, 3000, 5],
            ],
        }
        records = cs._records_from_text(json.dumps(compact))
        self.assertEqual(len(records), 3)
        by_id = {r["video_id"]: r for r in records}
        self.assertEqual(by_id["aaaaaaaaaaa"]["channel"], "Boiler Room")
        self.assertEqual(by_id["aaaaaaaaaaa"]["genres"], ["electronic"])
        self.assertEqual(by_id["bbbbbbbbbbb"]["channel"], "Tomorrowland")
        self.assertEqual(by_id["bbbbbbbbbbb"]["likes"], 0)  # -1 clamped
        self.assertEqual(by_id["ccccccccccc"]["genres"], [])
        # Same shape embedded as a JSON script block in the page.
        page = ('<script type="application/json" id="sel-first">'
                + json.dumps(compact) + "</script>")
        self.assertEqual(len(cs._records_from_text(page)), 3)
        # And it filters by real channel/genre names.
        filt = cs.parse_selector_url(
            "https://thecatrave.com/selector?mode=all"
            "&channel=Tomorrowland&genre=pop")
        pool = cs.filter_sets(records, filt)
        self.assertEqual([s["video_id"] for s in pool], ["bbbbbbbbbbb"])

    def test_candidate_urls_skip_page_links(self):
        page = ('<a href="/selector?genre=house#sel-screen">House</a>'
                '<script src="/selector-runtime.js?v=abc" defer></script>')
        urls = cs._candidate_urls("https://thecatrave.com/selector", page)
        self.assertEqual(urls, ["https://thecatrave.com/selector-runtime.js?v=abc"])
        runtime = "fetch('/selector-data.min.json', { cache: 'no-cache' })"
        urls = cs._candidate_urls(
            "https://thecatrave.com/selector-runtime.js", runtime)
        self.assertEqual(urls, ["https://thecatrave.com/selector-data.min.json"])


class SelectorTests(unittest.TestCase):
    def make_selector(self):
        cfg = dict(cs.DEFAULT_CONFIG, selector_url=SELECTOR_URL)
        filt = cs.parse_selector_url(SELECTOR_URL)
        catalogue = cs.Catalogue(cfg, filt, log=lambda *a: None)
        catalogue._apply(cs.dedupe_records(cs.extract_records(FIXTURE)),
                         "fixture", time.time())
        return cs.Selector(catalogue, filt, cfg, log=lambda *a: None)

    def test_start_set_first_then_no_repeats_in_cycle(self):
        sel = self.make_selector()
        picks = [sel.next_set()["video_id"] for _ in range(3)]
        self.assertEqual(picks[0], "PX96FoT8yW4")   # the set in your link opens
        self.assertEqual(len(set(picks)), 3)        # whole pool, no repeats
        # ...and then it repeats forever
        more = [sel.next_set()["video_id"] for _ in range(6)]
        self.assertEqual(len(more), 6)
        self.assertNotEqual(more[0], picks[-1])     # no back-to-back repeat


def soap(method, inner=""):
    return (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
            f'<s:Body><{method} xmlns="http://www.sonos.com/Services/1.1">'
            f'{inner}</{method}></s:Body></s:Envelope>').encode()


class SmapiTests(unittest.TestCase):
    def setUp(self):
        cfg = dict(cs.DEFAULT_CONFIG, selector_url=SELECTOR_URL,
                   source_mode="tone", tone_seconds=2)
        filt = cs.parse_selector_url(SELECTOR_URL)
        catalogue = cs.Catalogue(cfg, filt, log=lambda *a: None)
        catalogue._apply(cs.dedupe_records(cs.extract_records(FIXTURE)),
                         "fixture", time.time())
        selector = cs.Selector(catalogue, filt, cfg, log=lambda *a: None)
        self.station = cs.Station(cfg, catalogue, selector, log=lambda *a: None)
        self.smapi = cs.SmapiService(cfg, self.station)

    def call(self, method, inner=""):
        parsed_method, params = cs.parse_soap(soap(method, inner))
        body = self.smapi.handle(parsed_method, params, "http://192.168.1.50:8765")
        return ET.fromstring(body)  # must be well-formed XML

    def test_get_metadata_root_has_live_stream(self):
        root = self.call("getMetadata", "<id>root</id><index>0</index><count>99</count>")
        text = ET.tostring(root, encoding="unicode")
        self.assertIn("catrave-live", text)
        self.assertIn("itemType>stream</", text)
        self.assertIn("audio/mp3", text)

    def test_browse_and_search_any_id_has_live_stream(self):
        # Sonos may browse/search via the portal category ids
        # (stations/all) instead of root; none may return empty.
        for method, inner in (
                ("getMetadata", "<id>stations</id><index>0</index><count>99</count>"),
                ("getMetadata", "<id>all</id><index>0</index><count>99</count>"),
                ("search", "<id>stations</id><term>stations</term>"
                           "<index>0</index><count>99</count>"),
                ("search", "<id>all</id><term>anything</term>"
                           "<index>0</index><count>99</count>")):
            text = ET.tostring(self.call(method, inner), encoding="unicode")
            self.assertIn("catrave-live", text, (method, inner))
            self.assertIn("count>1</", text, (method, inner))

    def test_stream_metadata_fields_capped_at_64(self):
        # Sonos caps currentShow/currentHost at string(64).
        self.station.now = {"title": "T" * 90, "channel": "C" * 80,
                            "video_id": "abc123"}
        text = ET.tostring(self.call("getMetadata", "<id>root</id>"),
                           encoding="unicode")
        self.assertIn("T" * 64, text)
        self.assertNotIn("T" * 65, text)
        self.assertIn("C" * 64, text)
        self.assertNotIn("C" * 65, text)

    def test_get_media_uri_points_at_stream(self):
        root = self.call("getMediaURI", "<id>catrave-live</id>")
        text = ET.tostring(root, encoding="unicode")
        self.assertIn("http://192.168.1.50:8765/stream.mp3", text)

    def test_get_media_metadata_fields_not_nested(self):
        root = self.call("getMediaMetadata", "<id>catrave-live</id>")
        text = ET.tostring(root, encoding="unicode")
        self.assertNotIn("mediaMetadata>", text.replace(
            "getMediaMetadata", ""))
        self.assertIn("catrave-live", text)
        self.assertIn("itemType>stream</", text)

    def test_get_last_update_and_unknown_method(self):
        root = self.call("getLastUpdate")
        self.assertIn("pollInterval", ET.tostring(root, encoding="unicode"))
        root = self.call("definitelyNotAMethod")
        self.assertIn("Fault", ET.tostring(root, encoding="unicode"))


class HttpStreamTests(unittest.TestCase):
    """End-to-end with the local test tone: stream bytes + SOAP over HTTP."""

    def test_stream_and_smapi_over_http(self):
        cfg = dict(cs.DEFAULT_CONFIG, selector_url=SELECTOR_URL,
                   source_mode="tone", tone_seconds=3, port=0)
        filt = cs.parse_selector_url(SELECTOR_URL)
        catalogue = cs.Catalogue(cfg, filt, log=lambda *a: None)
        catalogue._apply(cs.dedupe_records(cs.extract_records(FIXTURE)),
                         "fixture", time.time())
        selector = cs.Selector(catalogue, filt, cfg, log=lambda *a: None)
        station = cs.Station(cfg, catalogue, selector, log=lambda *a: None)
        smapi = cs.SmapiService(cfg, station)
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     cs.make_handler(cfg, station, smapi, filt))
        server.daemon_threads = True
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        station.start()
        try:
            deadline = time.time() + 15
            health = {}
            while time.time() < deadline:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
                    health = json.loads(resp.read())
                if health.get("now_playing"):
                    break
                time.sleep(0.3)
            self.assertTrue(health.get("ok"))
            self.assertEqual(health.get("matching_sets"), 3)

            req = urllib.request.Request(f"http://127.0.0.1:{port}/stream.mp3")
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.assertEqual(resp.headers.get_content_type(), "audio/mpeg")
                data = resp.read(8192)
            self.assertGreater(len(data), 1000)  # real MP3 bytes flowing

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/smapi", data=soap(
                    "getMetadata", "<id>root</id><index>0</index><count>99</count>"),
                headers={"Content-Type": "text/xml"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = resp.read().decode()
            self.assertIn("catrave-live", body)
        finally:
            station.stop()
            server.shutdown()
            server.server_close()


class SonosS2Tests(unittest.TestCase):
    """S2 routes: UPnP direct play, SMAPI token, LAN stream URL."""

    def test_stream_url_prefers_lan_base(self):
        cfg = dict(cs.DEFAULT_CONFIG, lan_base_url="http://192.168.1.50:8765")
        smapi = cs.SmapiService(cfg, station=None)
        self.assertEqual(
            smapi.stream_url("https://catrave.example.dev"),
            "http://192.168.1.50:8765/stream.mp3")

    def test_play_on_speaker_sends_radio_uri_then_play(self):
        calls = []
        orig = cs._upnp_avtransport
        orig_info = cs._speaker_info
        cs._upnp_avtransport = lambda ip, action, args, timeout=8: (
            calls.append((ip, action, args)) or (200, ""))
        cs._speaker_info = lambda ip, timeout=4: {
            "ip": ip, "room": "Living Room", "model": "Era 100"}
        try:
            result = cs.play_on_speaker(
                "192.168.1.60", "http://192.168.1.50:8765/stream.mp3",
                "Cat Rave Radio", "http://192.168.1.50:8765/logo.png")
        finally:
            cs._upnp_avtransport = orig
            cs._speaker_info = orig_info
        self.assertEqual([c[1] for c in calls], ["SetAVTransportURI", "Play"])
        uri = calls[0][2]["CurrentURI"]
        self.assertEqual(uri, "x-rincon-mp3radio://192.168.1.50:8765/stream.mp3")
        self.assertIn("Cat Rave Radio", calls[0][2]["CurrentURIMetaData"])
        self.assertIn("audioBroadcast", calls[0][2]["CurrentURIMetaData"])
        self.assertEqual(result["room"], "Living Room")

    def test_public_tunnel_only_reaches_token_smapi(self):
        cfg = dict(cs.DEFAULT_CONFIG, selector_url=SELECTOR_URL,
                   source_mode="tone", port=0, smapi_token="s3cret-token",
                   lan_base_url="http://192.168.1.50:8765")
        filt = cs.parse_selector_url(SELECTOR_URL)
        catalogue = cs.Catalogue(cfg, filt, log=lambda *a: None)
        catalogue._apply(cs.dedupe_records(cs.extract_records(FIXTURE)),
                         "fixture", time.time())
        selector = cs.Selector(catalogue, filt, cfg, log=lambda *a: None)
        station = cs.Station(cfg, catalogue, selector, log=lambda *a: None)
        smapi = cs.SmapiService(cfg, station)
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     cs.make_handler(cfg, station, smapi, filt))
        server.daemon_threads = True
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        public = {"CF-Connecting-IP": "203.0.113.9",
                  "Content-Type": "text/xml"}
        try:
            def status(req):
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, resp.read().decode("utf-8", "replace")
                except urllib.error.HTTPError as exc:
                    return exc.code, exc.read().decode("utf-8", "replace")

            # Status page and stream stay LAN-only through the tunnel.
            code, _ = status(urllib.request.Request(
                f"http://127.0.0.1:{port}/", headers=public))
            self.assertEqual(code, 403)
            code, _ = status(urllib.request.Request(
                f"http://127.0.0.1:{port}/stream.mp3", headers=public))
            self.assertEqual(code, 403)
            # SMAPI without / with wrong token: refused.
            body = soap("getMetadata", "<id>root</id><index>0</index><count>99</count>")
            code, _ = status(urllib.request.Request(
                f"http://127.0.0.1:{port}/smapi", data=body, headers=public))
            self.assertEqual(code, 403)
            code, _ = status(urllib.request.Request(
                f"http://127.0.0.1:{port}/smapi/wrong", data=body, headers=public))
            self.assertEqual(code, 403)
            # Tailscale Funnel marks public traffic; its X-Forwarded-For
            # can be a tailnet ingress IP, which must not count as LAN.
            funnel = {"Tailscale-Funnel-Request": "?1",
                      "X-Forwarded-For": "100.93.97.75",
                      "Content-Type": "text/xml"}
            code, _ = status(urllib.request.Request(
                f"http://127.0.0.1:{port}/", headers=funnel))
            self.assertEqual(code, 403)
            code, text = status(urllib.request.Request(
                f"http://127.0.0.1:{port}/smapi/s3cret-token",
                data=soap("getMediaURI", "<id>catrave-live</id>"),
                headers=funnel))
            self.assertEqual(code, 200)
            # Correct token path: SMAPI answers, stream URL is the LAN one.
            code, text = status(urllib.request.Request(
                f"http://127.0.0.1:{port}/smapi/s3cret-token",
                data=soap("getMediaURI", "<id>catrave-live</id>"),
                headers=public))
            self.assertEqual(code, 200)
            self.assertIn("http://192.168.1.50:8765/stream.mp3", text)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

