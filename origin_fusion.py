# -*- coding: utf-8 -*-
"""震源推定整合（multi-source origin fusion）。

为什么要做这一层：
    JMA、CENC、CWA、CapQuake、GlobalQuake 各自算自己的震源，同一个地震
    在不同源里能差几十公里；台站反演（演练用）又是另一路。单看任何一路，
    都会有「某一报明显跳出去」的情况。

做法：
    1. 先按「时间接近 + 距离接近」把各源认定为同一地震；
    2. 每个候选按可信度加权（台站越多、延迟越低，权重越高）；
    3. 加权中心 → 剔除明显离群的候选 → 重算；
    4. 输出融合震源 + 离散度 spread_km（就是给用户看的「±误差」）+ 参与源。

离散度不是随便编的：它是各候选到融合点的加权 RMS 距离。只有一个源时
spread 退化成 0，界面就不显示误差，避免「拿单源当精确解」的误导。
"""

from __future__ import annotations

import math
from typing import Any

R_EARTH = 6371.0


def _dist_km(lat1, lon1, lat2, lon2):
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R_EARTH * math.asin(min(1.0, math.sqrt(a)))


# 各源的基础可信度。台站反演另算（按台站数）。
SOURCE_W = {
    "jma_eew": 1.00,
    "jma_sokuho": 0.95,
    "cap_jma": 0.80,
    "eqsc": 0.85,
    "cn_eew": 0.95,
    "sc_eew": 0.85,
    "fj_eew": 0.85,
    "cq_eew": 0.85,
    "cap_cea": 0.75,
    "cwa_eew": 0.95,
    "cap_cwa": 0.80,
    "globalquake": 0.70,
    "usgs": 0.85,
    "ings": 0.60,
    "earlyest": 0.55,
    "stations": 0.90,   # 演练的台站反演（S-P 走时差）
    "centroid": 0.40,   # 震度场加权质心（糙但独立）
}

# 参与认定的窗口：同一个地震，不同源的报文时间差和位置差
MATCH_DT = 90.0       # 秒
MATCH_KM = 320.0      # 公里


def _num(v, default=None):
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def candidate(ev: dict, source: str, weight: float | None = None) -> dict | None:
    """从一个事件字典抽一个候选震源。"""
    lat = _num(ev.get("lat"))
    lon = _num(ev.get("lon"))
    if lat is None or lon is None:
        return None
    if abs(lat) > 90 or abs(lon) > 360:
        return None
    mag = _num(ev.get("mag"), 0.0) or 0.0
    depth = _num(ev.get("depth"), 10.0) or 10.0
    n = int(_num(ev.get("station_count") or ev.get("sim_seen"), 0) or 0)
    w = weight if weight is not None else SOURCE_W.get(source, 0.5)
    # 台站反演：报到的台站越多越可信，60 站封顶
    if source == "stations":
        w *= min(1.0, 0.35 + n / 45.0)
    return {
        "lat": lat, "lon": lon, "depth": depth, "mag": mag,
        "w": max(0.05, w), "source": source,
        "ts": _num(ev.get("origin_ts"), 0.0) or 0.0,
        "n": n,
    }


def same_quake(a: dict, b: dict, dt=None, km=None) -> bool:
    dt = MATCH_DT if dt is None else dt
    km = MATCH_KM if km is None else km
    ta = a.get("ts") or 0.0
    tb = b.get("ts") or 0.0
    if ta and tb and abs(ta - tb) > dt:
        return False
    if _dist_km(a["lat"], a["lon"], b["lat"], b["lon"]) > km:
        return False
    return True


def fuse(cands: list[dict]) -> dict | None:
    """加权融合。返回 {lat, lon, depth, mag, spread_km, sources, n, confidence}。"""
    cs = [c for c in cands if c]
    if not cs:
        return None
    if len(cs) == 1:
        c = cs[0]
        return {
            "lat": round(c["lat"], 3), "lon": round(c["lon"], 3),
            "depth": round(c["depth"], 1), "mag": round(c["mag"], 2),
            "spread_km": 0.0, "sources": [c["source"]],
            "n": c["n"], "confidence": 1.0, "single": True,
        }

    def centre(items):
        tw = sum(i["w"] for i in items) or 1.0
        lat = sum(i["lat"] * i["w"] for i in items) / tw
        lon = sum(i["lon"] * i["w"] for i in items) / tw
        dep = sum(i["depth"] * i["w"] for i in items) / tw
        mag = sum(i["mag"] * i["w"] for i in items) / tw
        return lat, lon, dep, mag

    lat, lon, dep, mag = centre(cs)
    # 剔除离群：超过 260km 且权重不足中心的 1/3 才丢，避免把「真的偏了」的源
    # 也一起洗成平均——那样误差就被藏起来了。
    kept = []
    for c in cs:
        d = _dist_km(c["lat"], c["lon"], lat, lon)
        if d > 260 and c["w"] < 0.66:
            continue
        kept.append(c)
    if len(kept) >= 1:
        cs = kept
    lat, lon, dep, mag = centre(cs)

    tw = sum(c["w"] for c in cs) or 1.0
    var = sum(c["w"] * _dist_km(c["lat"], c["lon"], lat, lon) ** 2 for c in cs) / tw
    spread = math.sqrt(max(0.0, var))

    # 离散度 0~300km 映射到置信度 1~0.25
    conf = max(0.25, min(1.0, 1.0 - spread / 300.0))
    return {
        "lat": round(lat, 3), "lon": round(lon, 3),
        "depth": round(dep, 1), "mag": round(mag, 2),
        "spread_km": round(spread, 1),
        "sources": sorted({c["source"] for c in cs}),
        "n": max(c["n"] for c in cs),
        "confidence": round(conf, 2),
        "single": False,
    }


def fuse_for(ev: dict, pool: list[dict], gq_enabled: bool = True, self_source: str = "jma_eew"):
    """给一个事件找同源/异源的伙伴，一起融合。

    pool 里每个元素需要带 `_src`（源 id）和震源字段。
    gq_enabled=False 时 globalquake 的候选不参与——这就是设置里的「全球震源」开关。
    """
    base = candidate(ev, self_source)
    if base is None:
        return None
    cands = [base]
    for other in pool:
        src = other.get("_src") or other.get("source") or ""
        if not src or src == self_source:
            continue
        # 同一条事件不能跟自己融合（GQ 的 source 字段常写成 "gq"，
        # 归一化没做干净时就会自己配自己）
        if other.get("uid") and other.get("uid") == ev.get("uid"):
            continue
        if src == "globalquake" and not gq_enabled:
            continue
        c = candidate(other, src)
        if c is None:
            continue
        if same_quake(base, c):
            cands.append(c)
    return fuse(cands)
