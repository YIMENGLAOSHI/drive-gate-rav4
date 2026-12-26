# -*- coding: utf-8 -*-
"""选车规则必须是可执行的：段数排序与缓存加载。"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import segments  # noqa: E402

DB = {"TOYOTA_RAV4_TSS2": ["a/0/s", "a/1/s", "a/2/s"],
      "RAM_1500_5TH_GEN": ["b/0/s", "b/1/s"],
      "FORD_F_150_MK14": ["c/0/s"],
      "WEIRD_NONLIST": 42}


def test_rank_orders_by_segment_count():
    rows = segments.rank(DB, top=10)
    assert [p for p, _ in rows] == ["TOYOTA_RAV4_TSS2", "RAM_1500_5TH_GEN", "FORD_F_150_MK14"]
    assert rows[0][1] == 3


def test_nonlist_platforms_ignored_not_counted():
    assert all(p != "WEIRD_NONLIST" for p, _ in segments.rank(DB, top=10))


def test_top_limit_respected():
    assert len(segments.rank(DB, top=2)) == 2


def test_main_offline_cache(tmp_path, monkeypatch, capsys):
    cache = os.path.join(str(tmp_path), "database.json")
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump(DB, fh)
    monkeypatch.setattr(segments, "CACHE", cache)
    assert segments.main([]) == 0
    out = capsys.readouterr().out
    assert "TOYOTA_RAV4_TSS2" in out and "本仓已有实测档案" in out


def test_main_reports_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(segments, "CACHE", os.path.join(str(tmp_path), "none.json"))
    def boom(force=False):
        raise OSError("no egress")
    monkeypatch.setattr(segments, "load", boom)
    assert segments.main([]) == 2
