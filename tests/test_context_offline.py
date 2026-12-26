# -*- coding: utf-8 -*-
"""上下文离线可得性：没网/没密钥必须如实降级，不得填默认值。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from drive_gate import context  # noqa: E402


def test_no_location_is_explicit():
    ctx = context.collect()
    assert ctx["weather"]["status"] == "no_location"
    assert ctx["traffic"]["status"] == "no_location"
    assert ctx["degraded"] == ["weather", "traffic", "feeds"]


def test_traffic_without_key():
    t = context.traffic(34.05, -118.25, keys={})
    assert t["status"] == "no_key"
    assert "tomtom" in t["providers"]


def test_traffic_key_is_flagged_not_faked():
    t = context.traffic(34.05, -118.25, keys={"TOMTOM_API_KEY": "x"})
    assert t["status"] == "configured_not_wired"


def test_feeds_not_configured(tmp_path):
    f = context.feeds(os.path.join(str(tmp_path), "nope.json"))
    assert f["status"] == "not_configured"
    assert f["items"] == []


def test_rss_parser_offline():
    xml = ('<rss><channel><item><title>封路：I-5 北向</title>'
           '<link>https://example.invalid/a</link><pubDate>Wed, 24 Dec 2026</pubDate></item>'
           '<item><title><![CDATA[大型活动散场]]></title></item></channel></rss>')
    items = context._rss_items(xml)
    assert len(items) == 2
    assert items[0]["title"].startswith("封路")
    assert items[1]["title"] == "大型活动散场"      # CDATA 已剥
    assert items[1]["link"] is None


def test_weather_failure_degrades(tmp_path, monkeypatch):
    def boom(url, timeout=4.0):
        raise OSError("no egress")
    monkeypatch.setattr(context, "_get", boom)
    w = context.weather(34.05, -118.25)
    assert w["status"] == "unavailable" and w["error"] == "OSError"
