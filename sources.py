"""中日地震预警台 —— 数据源拉取与归一化

统一事件模型：
{
  uid, country, source, source_name, event_id, serial,
  origin_ts, report_ts, place, lat, lon, depth, mag,
  max_intensity, max_intensity_label, warn, final, cancel, training, is_sea, areas
}
"""
import json
import os
import re
import time
import ssl
import base64
import socket
import struct
import http.client
import threading
import urllib.parse
import urllib.request
import urllib.error
import datetime


UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) EEW-Monitor/1.0"

SOURCES = [
    {
        "id": "jma_eew", "country": "JP", "kind": "eew", "poll": 1.2,
        "name": "気象庁 緊急地震速報",
        "name_zh": "日本气象厅 紧急地震速报",
        "url": "https://api.wolfx.jp/jma_eew.json",
        "provider": "Wolfx",
    },
    {
        "id": "cn_eew", "country": "CN", "kind": "eew", "poll": 1.5,
        "name": "中国地震台网 地震速報",
        "name_zh": "中国地震台网 地震速报（CENC）",
        "url": "https://api.wolfx.jp/cenc_eew.json",
        "provider": "Wolfx",
    },
    # ---- 省局速报：目前只有四川/福建/重庆三家有公开实时接口 ----
    # 省局覆盖范围往往超出本省（四川局会报云南、重庆局会报川北），
    # 所以按「发布机构」标注来源，而不是按地震所在省。
    {
        "id": "sc_eew", "country": "CN", "kind": "eew", "poll": 2,
        "name": "四川省地震局 地震速報",
        "name_zh": "四川省地震局 地震速报",
        "url": "https://api.wolfx.jp/sc_eew.json",
        "provider": "Wolfx",
    },
    {
        "id": "fj_eew", "country": "CN", "kind": "eew", "poll": 3,
        "name": "福建省地震局 地震速報",
        "name_zh": "福建省地震局 地震速报",
        "url": "https://api.wolfx.jp/fj_eew.json",
        "provider": "Wolfx",
    },
    {
        "id": "cq_eew", "country": "CN", "kind": "eew", "poll": 3,
        "name": "重庆市地震局 地震速報",
        "name_zh": "重庆市地震局 地震速报",
        "url": "https://api.wolfx.jp/cq_eew.json",
        "provider": "Wolfx",
    },
    # CWA：台湾中央气象署地震速报（Wolfx 中继，免 token）
    {
        "id": "cwa_eew", "country": "TW", "kind": "eew", "poll": 2,
        "name": "CWA 地震速報",
        "name_zh": "台湾中央气象署 地震速报（CWA）",
        "url": "https://api.wolfx.jp/cwa_eew.json",
        "provider": "Wolfx",
    },
    # 气象厅 震度速報（VXSE51）：地震后 1~2 分钟就发，只有地域级震度、没有震源。
    # P2P 那条太慢（实测 60s+），等它回来「震源・震度」已经出了，速报永远被覆盖。
    # 直接读气象厅 bosai 列表（CDN，快），单独一条源。
    {
        "id": "jma_sokuho", "country": "JP", "kind": "sokuho", "poll": 15, "fetch": "sokuho",
        "name": "気象庁 震度速報",
        "name_zh": "日本气象厅 震度速报（VXSE51）",
        "url": "https://www.jma.go.jp/bosai/quake/data/list.json",
        "provider": "JMA",
    },
    # 气象厅 津波予報：直读气象厅官方 bosai JSON（和震度速报同一套接口）。
    # 以前走 P2PQuake 中继，2026-07 之后就不再转发津波报文，导致软件一直显示
    # 几个月前的旧数据；官方源没有这个问题。
    # 气象厅长周期地震动观测（HTML+CSV，Shift_JIS；每隔 2 分钟看一次新地震）
    {
        "id": "lpgm", "country": "JP", "kind": "lpgm", "poll": 120, "fetch": "lpgm",
        "name": "気象庁 長周期地震動",
        "name_zh": "日本气象厅 长周期地震动观测",
        "url": "https://www.data.jma.go.jp/eew/data/ltpgm/eq_list.php",
        "provider": "JMA",
    },
    {
        "id": "jma_tsunami", "country": "JP", "kind": "tsunami", "poll": 30,
        "fetch": "tsunami",
        "name": "気象庁 津波警報・注意報",
        "name_zh": "日本气象厅 海啸警报·注意报",
        "url": "https://www.jma.go.jp/bosai/tsunami/data/list.json",
        "provider": "JMA",
    },
    {
        "id": "jma_cat", "country": "JP", "kind": "catalog", "poll": 20,
        "name": "気象庁 震源・震度情報",
        "name_zh": "日本气象厅 震源·震度速报",
        "url": "https://api.wolfx.jp/jma_eqlist.json",
        "provider": "Wolfx",
    },
    {
        "id": "cenc_cat", "country": "CN", "kind": "catalog", "poll": 20,
        "name": "中国地震台网 CENC",
        "name_zh": "中国地震台网 正式测定",
        "url": "https://api.wolfx.jp/cenc_eqlist.json",
        "provider": "Wolfx",
    },
    # ---- 海外两路：INGV 的 Early-Est（快速定位，实验性）与 USGS 西海岸实时目录 ----
    # Early-Est 是 INGV 的全球快速定位系统，QuakeML 格式，几秒一版；
    # ShakeAlert 的官方 EEW 消息不对外公开（要 USGS 技术伙伴协议），
    # 这里接的是 USGS 公开实时目录里「美西 ShakeAlert 覆盖区」的部分，标注清楚。
    {
        "id": "earlyest", "country": "OT", "kind": "catalog", "poll": 12, "fetch": "earlyest",
        "name": "Early-Est (INGV)",
        "name_zh": "Early-Est 全球快速定位（INGV，实验性）",
        "url": "http://early-est.rm.ingv.it/monitor.xml",
        "provider": "INGV",
    },
    {
        "id": "shakealert", "country": "US", "kind": "catalog", "poll": 30, "fetch": "shakealert",
        "name": "ShakeAlert / USGS",
        "name_zh": "ShakeAlert 覆盖区（USGS 公开实时目录）",
        "url": "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_hour.geojson",
        "provider": "USGS",
    },
    {
        "id": "jma_obs", "country": "JP", "kind": "obs", "poll": 45,
        "name": "気象庁 震度観測点",
        "name_zh": "日本气象厅 震度观测点（P2PQuake 中继 JMXSEIS）",
        "url": "https://api.p2pquake.net/v2/jma/quake?limit=10",
        "provider": "P2PQuake",
    },
    # ---- 台湾 P-Alert：免 token，公开 GraphQL，每秒一次全台 PGA ----
    # 786 个测站的实时最大地表加速度，是「最新测站」这一层最细的数据。
    # 官方前端也走同一个 query，token 传空字符串就能用。
    {
        "id": "palert", "country": "TW", "kind": "obs", "poll": 10,
        "name": "P-Alert 強震網",
        "name_zh": "台湾 P-Alert 强震网（实时 PGA）",
        "url": "https://palert.earth.sinica.edu.tw/graphql/",
        "provider": "IES Sinica",
        "post": "palert",
    },
    # EQSC：equake.top 的 JMA 速报，无 token 直接 401
    {
        "id": "eqsc", "country": "JP", "kind": "eew", "poll": 2,
        "name": "EQSC JMA EEW",
        "name_zh": "EQSC 気象庁 緊急地震速報",
        "url": "https://equake.top/jma_eew.json",
        "provider": "EQSC",
        "need_token": "eqsc",
    },
    # TREM-Net：ExpTech 的台湾自建测站网，每秒一帧即时震度；WebSocket 要 API key。
    # 和 P-Alert 是同一片地方的两种测站数据——所以前端同一时刻只画其中一个，
    # 由「延迟最低」来轮流坐庄，两套点绝不允许叠在一起（见 app.js drawPalert/drawTrem）。
    {
        "id": "trem", "country": "TW", "kind": "obs", "poll": 1,
        "name": "TREM-Net 即時震度",
        "name_zh": "TREM-Net 台湾即时震度（ExpTech）",
        "url": "wss://lb-2.exptech.dev/websocket",
        "provider": "ExpTech",
        "need_token": "trem",
        # 客户端还没接：core.exptech.dev 在本机解析不到、lb-* 只回 Cloudflare 的 404，
        # 拿令牌也连不上。标记 wip，面板显示「接入中」，不白起线程。
        "wip": True,
    },
    # SeedLink：TCP + MiniSEED 波形流。协议本身免 key，但日本台站（NIED Hi-net/F-net）
    # 要注册账号（hinetwww11.bosai.go.jp/auth/seed/）；公开的 GEOFON 没有日本台站。
    # 填 {"seedlink": "host:port"} 才启用。
    {
        "id": "seedlink", "country": "JP", "kind": "wave", "poll": 0,
        "name": "SeedLink 波形",
        "name_zh": "SeedLink 实时波形（需指定服务器）",
        "url": "tcp://geofon.gfz-potsdam.de:18000",
        "provider": "SeedLink",
        "need_token": "seedlink",
    },
    # CapQuake 中继：免令牌的公开 JSON 中继，字段各自贴近原平台。
    # 和 Wolfx 的同名源并列跑、互为备份，谁先到谁上屏（uid 同一套，重复的会合并）。
    {
        "id": "cap_cea", "country": "CN", "kind": "eew", "poll": 2,
        "name": "CapQuake CEA", "name_zh": "CapQuake 中国预警网",
        "url": "https://api.capquake.top/v1/cea", "provider": "CapQuake",
        "fetch": "cap_cea",
    },
    {
        "id": "cap_jma", "country": "JP", "kind": "eew", "poll": 1.5,
        "name": "CapQuake JMA", "name_zh": "CapQuake 気象庁 EEW",
        "url": "https://api.capquake.top/v1/jma_eew", "provider": "CapQuake",
        "fetch": "cap_jma",
    },
    {
        "id": "cap_cwa", "country": "TW", "kind": "eew", "poll": 2,
        "name": "CapQuake CWA", "name_zh": "CapQuake 台湾 CWA",
        "url": "https://api.capquake.top/v1/cwa_eew", "provider": "CapQuake",
        "fetch": "cap_cwa",
    },
    # Jian Project：wss://api.sismotide.top/all（备用 api.jianproject.cloud），
    # 聚合 JMA/CEA/CWA 预警 + /kmoni、/s-net 测站通道。鉴权分两步：
    # 登录密钥 lk_ → POST auth.sismotide.top/api/refresh 换长期票 rt_ →
    # POST /api/access 换访问令牌 at_ → 连上 15 秒内发纯文本 at_…。
    {
        "id": "jian", "country": "JP", "kind": "eew", "poll": 1,
        "name": "Jian Project 預警流",
        "name_zh": "Jian Project 多源预警（JMA/CEA/CWA）",
        "url": "wss://api.sismotide.top/all",
        "provider": "Jian Project",
        "need_token": "jian",
    },
]

# 需要授权才能用的源：没有 token 时只在数据源面板里显示「待授权」，
# 不起线程、不参与延迟竞争；填了 token 立刻生效。
#
# 令牌按「配置档案」分开存：
#   ""     机器级默认档，读 data/tokens.json，所有没有专属令牌的账号共用
#   "alice" 某个账号自己的档，读 data/users/alice/tokens.json
# 线程绑定了哪个档案，has_token() 就查哪个档案（server.enter() 负责绑定）。
TOKEN_SETS = {"": {}}
TOKENS = TOKEN_SETS[""]          # 兼容旧引用：机器级默认档
_PROFILE_TLS = threading.local()


def set_profile(name):
    """绑定当前线程使用的令牌档案（空字符串=机器级默认）"""
    _PROFILE_TLS.name = name or ""


def current_profile():
    return getattr(_PROFILE_TLS, "name", "")


def set_tokens(d, profile=None):
    p = current_profile() if profile is None else (profile or "")
    t = TOKEN_SETS.get(p)
    if t is None:
        t = TOKEN_SETS[p] = {}
    t.clear()
    t.update(d or {})


def tokens(profile=None):
    p = current_profile() if profile is None else (profile or "")
    return TOKEN_SETS.get(p) or {}


def has_token(src, profile=None):
    key = src.get("need_token")
    if not key:
        return True
    # 令牌分两类，绝不能混：
    #   · trem / eqsc / seedlink —— 机器级，抓的是「谁跑都一样的公开数据」，
    #     存在 data/tokens.json，跟账号无关；
    #   · jian —— 账号级个人授权，存在 data/users/<账号>/tokens.json，
    #     换号就换密钥，不会沿用上一个账号的。
    p = (profile if key == "jian" else "")
    return bool(str(tokens(p).get(key) or "").strip())

JST = 9
CST = 8


def http_json(url, timeout=8):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json,text/plain,*/*",
        "Cache-Control": "no-cache",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    if not raw.strip():
        raise ValueError("空响应")
    return json.loads(raw.decode("utf-8", "replace"))


class Session:
    """按来源复用的 HTTPS 长连接。

    直连走 TLS 每次握手要几百毫秒，走了代理更慢（实测 0.4~8 秒），
    所以这里保持 CONNECT 隧道 + TLS 连接复用，失败才重建。
    """

    def __init__(self, url):
        u = urllib.parse.urlparse(url)
        self.scheme = u.scheme
        self.host = u.hostname
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.path = u.path + (("?" + u.query) if u.query else "")
        self.conn = None
        self.ctx = ssl.create_default_context()
        self.proxy = self._proxy()

    def _proxy(self):
        if self.scheme != "https":
            return None
        p = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
        if not p:
            return None
        p = p.replace("http://", "").rstrip("/")
        if ":" in p:
            host, port = p.rsplit(":", 1)
            try:
                return (host, int(port))
            except ValueError:
                return None
        return (p, 8080)

    def _open(self, timeout):
        if self.proxy:
            c = http.client.HTTPSConnection(
                self.proxy[0], self.proxy[1], timeout=timeout, context=self.ctx)
            c.set_tunnel(self.host, self.port)
        else:
            c = http.client.HTTPSConnection(
                self.host, self.port, timeout=timeout, context=self.ctx)
        self.conn = c
        return c

    def close(self):
        try:
            if self.conn:
                self.conn.close()
        except Exception:
            pass
        self.conn = None

    def get_json(self, timeout=12):
        err = None
        for attempt in (1, 2):
            try:
                c = self.conn or self._open(timeout)
                c.request("GET", self.path, headers={
                    "User-Agent": UA,
                    "Accept": "application/json,text/plain,*/*",
                    "Cache-Control": "no-cache",
                })
                resp = c.getresponse()
                raw = resp.read()
                status = resp.status
                if resp.will_close:
                    self.close()
                if status != 200:
                    raise ValueError("HTTP %d" % status)
                if not raw.strip():
                    raise ValueError("空响应")
                return json.loads(raw.decode("utf-8", "replace"))
            except Exception as exc:
                err = exc
                self.close()
                if attempt == 2:
                    break
                time.sleep(0.25)
        raise err


_SESSIONS = {}


EARLYEST_URL = "http://early-est.rm.ingv.it/monitor.xml"
USGS_HOUR_URL = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_hour.geojson"


def _http_text(url, timeout=20):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "eew-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _lname(tag):
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def earlyest_fetch():
    """INGV Early-Est：QuakeML 实时流 → 事件列表（一次只给正在处理的那几条）"""
    import xml.etree.ElementTree as ET
    txt = _http_text(EARLYEST_URL, timeout=25)
    root = ET.fromstring(txt)
    out = []
    for ev in root.iter():
        if _lname(ev.tag) != "event":
            continue
        origins = [c for c in ev if _lname(c.tag) == "origin"]
        mags = [c for c in ev if _lname(c.tag) == "magnitude"]
        if not origins:
            continue
        # 同一事件会带很多版解，最后一版是最新的；优先用 preferredOriginID 指定的那版
        pref = ""
        for c in ev:
            if _lname(c.tag) == "preferredOriginID":
                pref = (c.text or "").strip()
        og = None
        for c in origins:
            if pref and c.get("publicID") == pref:
                og = c
                break
        if og is None:
            og = origins[-1]

        def gv(node, name):
            for c in node:
                if _lname(c.tag) == name:
                    for g in c:
                        if _lname(g.tag) == "value":
                            return g.text
                    return None
            return None

        try:
            lat = float(gv(og, "latitude"))
            lon = float(gv(og, "longitude"))
        except (TypeError, ValueError):
            continue
        depth_m = gv(og, "depth")
        try:
            depth = float(depth_m) / 1000.0 if depth_m is not None else 10.0
        except (TypeError, ValueError):
            depth = 10.0
        region = ""
        for c in og:
            if _lname(c.tag) == "region":
                region = (c.text or "").strip()
        tstr = gv(og, "time")
        origin_ts = None
        if tstr:
            try:
                import datetime
                origin_ts = datetime.datetime.fromisoformat(tstr).replace(
                    tzinfo=datetime.timezone.utc).timestamp()
            except Exception:
                origin_ts = None
        if origin_ts is None:
            continue
        rep_ts = origin_ts
        for c in ev:
            if _lname(c.tag) == "creationInfo":
                for g in c:
                    if _lname(g.tag) == "creationTime":
                        try:
                            import datetime
                            rep_ts = datetime.datetime.fromisoformat(
                                (g.text or "").strip()).replace(
                                tzinfo=datetime.timezone.utc).timestamp()
                        except Exception:
                            pass
        mag = None
        pmag = ""
        for c in ev:
            if _lname(c.tag) == "preferredMagnitudeID":
                pmag = (c.text or "").strip()
        pickm = None
        for m in mags:
            if pmag and m.get("publicID") == pmag:
                pickm = m
                break
        if pickm is None and mags:
            pickm = mags[-1]
        if pickm is not None:
            try:
                mag = float(gv(pickm, "mag"))
            except (TypeError, ValueError):
                mag = None
        # 报次：quality 里的 ee:report_count / ee:seq_num
        rep_n = 0
        for c in og:
            if _lname(c.tag) == "quality":
                for g in c:
                    if _lname(g.tag) == "report_count":
                        try:
                            rep_n = int(float(g.text))
                        except (TypeError, ValueError):
                            pass
                        break
        uid = "EE-" + (ev.get("publicID", "").rsplit("/", 1)[-1] or str(int(origin_ts)))
        out.append({
            "uid": uid, "country": "OT", "source": "earlyest",
            "event_id": uid, "origin_ts": origin_ts, "report_ts": rep_ts,
            "place": region or "全球（Early-Est）",
            "lat": lat, "lon": lon, "depth": round(depth, 1),
            "mag": round(mag, 1) if mag is not None else 0.0,
            "max_intensity": "?", "max_intensity_num": 0,
            "serial": rep_n, "kind": "catalog",
        })
    return out


def shakealert_fetch():
    """USGS 公开实时目录 → 只取美西（ShakeAlert 覆盖区）的事件"""
    d = session_json(USGS_HOUR_URL, timeout=25)
    feats = (d or {}).get("features") or []
    out = []
    for f in feats:
        try:
            p = f.get("properties") or {}
            g = (f.get("geometry") or {}).get("coordinates") or []
            lon, lat = float(g[0]), float(g[1])
            depth = float(g[2]) if len(g) > 2 else 10.0
        except (TypeError, ValueError, IndexError):
            continue
        if not (30 <= lat <= 50 and -126 <= lon <= -114):
            continue
        mag = p.get("mag")
        if mag is None or float(mag) < 3.0:      # M2 级的加州小震太多，列表会被刷屏
            continue
        t = p.get("time")
        if not t:
            continue
        ts = float(t) / 1000.0
        uid = "SA-" + str(f.get("id") or int(ts))
        out.append({
            "uid": uid, "country": "US", "source": "shakealert",
            "event_id": uid, "origin_ts": ts,
            "report_ts": float(p.get("updated") or t) / 1000.0,
            "place": p.get("place") or "美西",
            "lat": lat, "lon": lon, "depth": round(abs(depth), 1),
            "mag": round(float(mag), 1),
            "max_intensity": "?", "max_intensity_num": 0,
            "serial": 1, "kind": "catalog",
        })
    return out


def session_json(url, timeout=12):
    s = _SESSIONS.get(url)
    if s is None:
        s = _SESSIONS[url] = Session(url)
    return s.get_json(timeout)


def parse_dt(s, tz_hours):
    """'2026/10/31 09:32:51' 或 '2026-10-31 06:15' → epoch"""
    if not s:
        return None
    s = str(s).strip().replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            return dt.replace(tzinfo=datetime.timezone(
                datetime.timedelta(hours=tz_hours))).timestamp()
        except ValueError:
            continue
    return None


def fmt_ts(ts, tz_hours):
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(
        ts, datetime.timezone(datetime.timedelta(hours=tz_hours))
    ).strftime("%m-%d %H:%M:%S")


def to_float(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(str(v).replace("km", "").strip())
    except (TypeError, ValueError):
        return default


def jma_grade(max_intensity):
    """JMA 震度字符串标准化：'5-' → '5弱'，'5+' → '5強'"""
    s = str(max_intensity or "").strip()
    if not s:
        return "?"
    if s in ("5-", "5弱"):
        return "5弱"
    if s in ("5+", "5強"):
        return "5強"
    if s in ("6-", "6弱"):
        return "6弱"
    if s in ("6+", "6強"):
        return "6強"
    return s


def grade_value(label):
    """震度标签 → 0~7 数值（5弱=4.5 等）"""
    m = {"0": 0, "1": 1, "2": 2, "3": 3, "4": 4,
         "5弱": 4.5, "5強": 5.0, "6弱": 5.5, "6強": 6.0, "7": 6.5}
    return m.get(label, 0)


JP_PREFECTURES = [
    "北海道", "青森県", "岩手県", "宮城県", "秋田県", "山形県", "福島県",
    "茨城県", "栃木県", "群馬県", "埼玉県", "千葉県", "東京都", "神奈川県",
    "新潟県", "富山県", "石川県", "福井県", "山梨県", "長野県", "岐阜県",
    "静岡県", "愛知県", "三重県", "滋賀県", "京都府", "大阪府", "兵庫県",
    "奈良県", "和歌山県", "鳥取県", "島根県", "岡山県", "広島県", "山口県",
    "徳島県", "香川県", "愛媛県", "高知県", "福岡県", "佐賀県", "長崎県",
    "熊本県", "大分県", "宮崎県", "鹿児島県", "沖縄県",
]
_PREF_SORTED = sorted(JP_PREFECTURES, key=len, reverse=True)


def pref_of_area(name):
    """'宮城県北部' → '宮城県'；找不到返回 None"""
    if not name:
        return None
    for p in _PREF_SORTED:
        if str(name).startswith(p):
            return p
    return None


def parse_pref_areas(areas):
    """把气象厅的予想震度地域表压成「都道府县 → 最大予想震度」

    兼容几种上游字段命名（Wolfx / P2PQuake 的写法不完全一致）。
    """
    out = {}
    for a in areas or []:
        if not isinstance(a, dict):
            continue
        nm = (a.get("Chiiki") or a.get("Area") or a.get("Name")
              or a.get("Region") or a.get("area") or "")
        lab = (a.get("Shindo2") or a.get("Shindo1") or a.get("Shindo")
               or a.get("Intensity") or a.get("MaxIntensity"))
        if lab is None:
            continue
        lab = jma_grade(lab)
        if not lab or lab == "?":
            continue
        pref = pref_of_area(nm)
        if not pref:
            continue
        v = grade_value(lab)
        cur = out.get(pref)
        if cur is None or v > cur["value"]:
            out[pref] = {"label": lab, "value": v, "area": str(nm)}
    return out


def _digits(s):
    return re.sub(r"[^\d.\-]", "", str(s or "")) or "0"


def norm_jma_eew(d):
    if not d or not d.get("EventID"):
        return None
    lat, lon = to_float(d.get("Latitude")), to_float(d.get("Longitude"))
    if lat is None or lon is None:
        return None
    origin = parse_dt(d.get("OriginTime"), JST)
    report = parse_dt(d.get("AnnouncedTime"), JST)
    label = jma_grade(d.get("MaxIntensity"))
    areas = d.get("WarnArea") or []
    pref_int = parse_pref_areas(areas)
    return {
        "uid": "JP-" + str(d.get("EventID")),
        "country": "JP",
        "source": "jma_eew",
        "source_name": "気象庁 緊急地震速報",
        "event_id": str(d.get("EventID")),
        "serial": int(to_float(d.get("Serial"), 1) or 1),
        "origin_ts": origin,
        "report_ts": report,
        "place": d.get("Hypocenter") or "不明",
        "lat": lat, "lon": lon,
        "depth": to_float(d.get("Depth"), 10.0) or 10.0,
        "mag": to_float(d.get("Magnitude") or d.get("Magunitude"), 0.0) or 0.0,
        "max_intensity": label,
        "max_intensity_num": grade_value(label),
        "warn": bool(d.get("isWarn")),
        "final": bool(d.get("isFinal")),
        "cancel": bool(d.get("isCancel")),
        "training": bool(d.get("isTraining")) or bool(d.get("isAssumption")),
        "is_sea": bool(d.get("isSea")),
        "areas": areas,
        "pref_intensity": pref_int,
        "title": d.get("Title") or "緊急地震速報",
        "raw": {k: d.get(k) for k in
                ("Title", "CodeType", "Serial", "AnnouncedTime", "OriginTime",
                 "Hypocenter", "MaxIntensity", "MaxIntChange", "isWarn", "isFinal",
                 "isCancel", "isTraining", "Accuracy", "OriginalText")},
    }


def _iso_ts(s):
    """ISO8601（带 +09:00 / Z）→ epoch"""
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(
            str(s).strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def norm_jian_eew(d):
    """Jian Project 的 jma-eew 帧 → 统一事件模型。

    帧长这样：
      {"type":"jma-eew","Data":{"id":"20261026131230","originTime":"2026-10-26T13:12:22+09:00",
        "latitude":40.4,"longitude":142.2,"depth":50,"magnitude":3.7,"placeName":"岩手県沖",
        "infoTypeName":"予報","intensity":"2","serial":3,"isWarn":false,"isFinal":true,
        "isCancel":false,"isTraining":false,"isPLUM":false,"warnArea":[]},"md5":"..."}
    注意没有「発表時刻」字段，report_ts 只能用收到的时间——这也是它的延迟优势所在。
    """
    if not d:
        return None
    lat, lon = to_float(d.get("latitude")), to_float(d.get("longitude"))
    if lat is None or lon is None:
        return None
    label = jma_grade(d.get("intensity"))
    areas = d.get("warnArea") or []
    return {
        "uid": "JP-" + str(d.get("id")),
        "country": "JP",
        "source": "jian",
        "source_name": "Jian Project",
        "event_id": str(d.get("id")),
        "serial": int(to_float(d.get("serial"), 1) or 1),
        "origin_ts": _iso_ts(d.get("originTime")),
        "report_ts": time.time(),
        "place": d.get("placeName") or "不明",
        "lat": lat, "lon": lon,
        "depth": to_float(d.get("depth"), 10.0) or 10.0,
        "mag": to_float(d.get("magnitude"), 0.0) or 0.0,
        "max_intensity": label,
        "max_intensity_num": grade_value(label),
        "warn": bool(d.get("isWarn")),
        "final": bool(d.get("isFinal")),
        "cancel": bool(d.get("isCancel")),
        "training": bool(d.get("isTraining")),
        "is_sea": False,
        "areas": areas,
        "pref_intensity": parse_pref_areas(areas),
        "title": d.get("infoTypeName") or "緊急地震速報",
        "plum": bool(d.get("isPLUM")),
        "raw": d,
    }


CN_PROVINCES = [
    "北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江",
    "上海", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南",
    "湖北", "湖南", "广东", "广西", "海南", "重庆", "四川", "贵州",
    "云南", "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆",
    "香港", "澳门", "台湾",
]


def province_of(place):
    """从「四川绵阳市北川县」这类地名里取省级前缀"""
    p = str(place or "").strip()
    for name in CN_PROVINCES:
        if p.startswith(name):
            return name
    return ""


def norm_cn_eew(d, source_id="cn_eew", source_name="中国地震台网"):
    if not d or not (d.get("EventID") or d.get("ID")):
        return None
    lat, lon = to_float(d.get("Latitude")), to_float(d.get("Longitude"))
    if lat is None or lon is None:
        return None
    origin = parse_dt(d.get("OriginTime"), CST)
    report = parse_dt(d.get("ReportTime"), CST)
    mi = to_float(d.get("MaxIntensity"), 0.0) or 0.0
    place_raw = d.get("HypoCenter") or "未知"
    return {
        "uid": "CN-" + str(d.get("EventID") or d.get("ID")),
        "country": "CN",
        "source": source_id,
        "source_name": source_name,
        "province": province_of(place_raw),
        "event_id": str(d.get("EventID") or d.get("ID")),
        "serial": int(to_float(d.get("ReportNum"), 1) or 1),
        "origin_ts": origin,
        "report_ts": report,
        "place": place_raw,
        "lat": lat, "lon": lon,
        "depth": to_float(d.get("Depth"), 10.0) or 10.0,
        "mag": to_float(d.get("Magnitude") or d.get("Magunitude"), 0.0) or 0.0,
        "max_intensity": ("%.1f" % mi).rstrip("0").rstrip(".") if mi else "?",
        "max_intensity_num": mi,
        "warn": True,
        "final": False,
        "cancel": False,
        "training": False,
        "is_sea": False,
        "areas": [],
        "title": "中国地震预警",
        "raw": d,
    }


SCALE_LABEL = {
    -1: "不明", 0: "0", 10: "1", 20: "2", 30: "3", 40: "4",
    45: "5弱", 50: "5強", 55: "6弱", 60: "6強", 70: "7",
}


def norm_jma_obs(payload):
    """气象厅震度观测点 → 按都道府县聚合的最新一次地震实测震度。

    P2PQuake 中继的是气象厅电文（震度速报 / 详细震度），每个观测点带
    市町村名与震度，没有经纬度，所以按「都道府县 → 最大震度」聚合，
    再落到内置城市代表点上。
    """
    if not isinstance(payload, list) or not payload:
        return None

    groups = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        if item.get("code") not in (551, 556):
            continue
        eq = item.get("earthquake") or {}
        hp = eq.get("hypocenter") or {}
        t = eq.get("time") or item.get("time")
        if not t:
            continue
        key = (t, hp.get("name") or "")
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "time": t,
                "origin_ts": parse_dt(t, JST),
                "place": hp.get("name") or "不明",
                "lat": to_float(hp.get("latitude")),
                "lon": to_float(hp.get("longitude")),
                "depth": to_float(hp.get("depth"), 0.0) or 0.0,
                "mag": to_float(hp.get("magnitude"), 0.0) or 0.0,
                "max_scale": -1,
                "reported_ts": 0,
                "pref": {},
                "points": 0,
                "pts": {},          # addr -> 最大震度（真实观测点，稍后补经纬度）
            }
        # 同一地震多条电文（速報→詳細）取观测点最全的那条
        pts = item.get("points") or []
        if len(pts) >= g["points"]:
            g["points"] = len(pts)
            for pt in pts:
                if not isinstance(pt, dict):
                    continue
                sc = pt.get("scale")
                pref = pt.get("pref") or ""
                addr = pt.get("addr") or ""
                if sc is None or sc < 0 or not pref:
                    continue
                cell = g["pref"].get(pref)
                if cell is None:
                    g["pref"][pref] = {"scale": sc, "label": SCALE_LABEL.get(sc, "?"),
                                       "points": [addr] if addr else []}
                else:
                    cell["points"].append(addr)
                    if sc > cell["scale"]:
                        cell["scale"] = sc
                        cell["label"] = SCALE_LABEL.get(sc, "?")
                if addr:
                    # 同一观测点可能出现在速报和詳細里，取较大值
                    old_pt = g["pts"].get(addr)
                    if old_pt is None or sc > old_pt["scale"]:
                        g["pts"][addr] = {"scale": sc, "pref": pref}
                if sc > g["max_scale"]:
                    g["max_scale"] = sc
            g["reported_ts"] = parse_dt(str(item.get("time") or "")[:19], JST) or g["reported_ts"]

    if not groups:
        return None
    best = max(groups.values(), key=lambda g: (g.get("origin_ts") or 0))
    return {
        "kind": "obs",
        "source": "jma_obs",
        "source_name": "気象庁 震度観測点",
        "origin_ts": best["origin_ts"],
        "report_ts": best["reported_ts"] or best["origin_ts"],
        "place": best["place"],
        "lat": best["lat"], "lon": best["lon"],
        "depth": best["depth"], "mag": best["mag"],
        "max_scale": best["max_scale"],
        "max_label": SCALE_LABEL.get(best["max_scale"], "?"),
        "point_count": best["points"],
        # 真实观测点（气象厅电文里只有地点名，没有经纬度；由服务端异步补齐坐标）
        "points": [{"addr": a, "pref": v["pref"], "scale": v["scale"],
                    "label": SCALE_LABEL.get(v["scale"], "?")}
                   for a, v in sorted(best["pts"].items(), key=lambda kv: -kv[1]["scale"])][:1200],
        # pref -> {scale, label, n}
        "pref": {k: {"scale": v["scale"], "label": v["label"], "n": len(v["points"])}
                 for k, v in best["pref"].items()},
        "scales": dict(SCALE_LABEL),
    }


def norm_jma_catalog(d):
    out = []
    if not isinstance(d, dict):
        return out
    for key in sorted(d.keys()):
        it = d.get(key)
        if not isinstance(it, dict) or not it.get("latitude"):
            continue
        ts = parse_dt(it.get("time_full") or it.get("time"), JST)
        label = jma_grade(it.get("shindo"))
        out.append({
            "uid": "JPC-" + str(it.get("EventID") or key),
            "country": "JP",
            "source": "jma_cat",
            "event_id": str(it.get("EventID") or key),
            "origin_ts": ts,
            "place": it.get("location") or "不明",
            "lat": to_float(it.get("latitude"), 0.0),
            "lon": to_float(it.get("longitude"), 0.0),
            "depth": to_float(it.get("depth"), 0.0),
            "mag": to_float(it.get("magnitude"), 0.0),
            "max_intensity": label,
            "max_intensity_num": grade_value(label),
            "info": it.get("info") or "",
            "kind": "catalog",
        })
    return out


def norm_cenc_catalog(d):
    out = []
    if not isinstance(d, dict):
        return out
    for key in sorted(d.keys()):
        it = d.get(key)
        if not isinstance(it, dict) or not it.get("latitude"):
            continue
        ts = parse_dt(it.get("time"), CST)
        mi = to_float(it.get("intensity"), 0.0) or 0.0
        out.append({
            "uid": "CNC-" + str(it.get("EventID") or key),
            "country": "CN",
            "source": "cenc_cat",
            "event_id": str(it.get("EventID") or key),
            "origin_ts": ts,
            "place": it.get("placeName") or it.get("location") or "未知",
            "province": province_of(it.get("placeName") or it.get("location") or ""),
            "lat": to_float(it.get("latitude"), 0.0),
            "lon": to_float(it.get("longitude"), 0.0),
            "depth": to_float(it.get("depth"), 0.0),
            "mag": to_float(it.get("magnitude"), 0.0),
            "max_intensity": ("%.0f" % mi) if mi else "?",
            "max_intensity_num": mi,
            "reviewed": it.get("type") == "reviewed",
            "kind": "catalog",
        })
    return out


def norm_cwa_eew(d):
    """CWA 地震速报 → 统一事件结构

    Wolfx 中继的字段：ID / ReportNum / OriginTime / HypoCenter /
    Latitude / Longitude / Magnitude / Depth / MaxIntensity / isCancel。
    CWA 用 5-/5+ 的震度写法，跟 JMA 一样，所以直接过 jma_grade。
    """
    if not isinstance(d, dict) or d.get("ID") in (None, "", 0):
        return None
    lat, lon = to_float(d.get("Latitude")), to_float(d.get("Longitude"))
    if lat is None or lon is None:
        return None
    origin = parse_dt(d.get("OriginTime"), 8)
    report = parse_dt(d.get("ReportTime"), 8) or origin
    label = jma_grade(d.get("MaxIntensity"))
    cancel = bool(d.get("isCancel"))
    place = (d.get("HypoCenter") or "台湾附近").strip()
    return {
        "uid": "CWA-" + str(d.get("ID")),
        "country": "TW",
        "source": "cwa_eew",
        "source_name": "台湾中央气象署 CWA",
        "event_id": str(d.get("ID")),
        "serial": int(to_float(d.get("ReportNum"), 1) or 1),
        "origin_ts": origin,
        "report_ts": report,
        # 地名前缀「中国台湾」：这是政治硬约束，任何来源都统一
        "place": ("中国台湾 " + place) if not place.startswith("中国台湾") else place,
        "lat": lat, "lon": lon,
        "depth": to_float(d.get("Depth"), 10.0) or 10.0,
        "mag": to_float(d.get("Magnitude") or d.get("Magunitude"), 0.0) or 0.0,
        "max_intensity": label,
        "max_intensity_num": grade_value(label),
        "warn": not cancel,
        "final": False,
        "cancel": cancel,
        "training": False,
        "is_sea": False,
        "areas": [],
        "pref_intensity": {},
        "title": "地震速報（中国台湾）",
        "raw": d,
    }


# ---------------- CapQuake：三路公开中继 ----------------
# 返回的是「当前这一报」的单条 JSON（没有事件时可能 503 / null）。
# 字段跟 Wolfx 不完全一样：JMA 用 Magunitude/MaxIntensity，CEA 用 event_id/max_intensity，
# CWA 用 identifier/epicenter_name。这里先翻译成自家 normalizer 认识的形状，
# 免得为三路再写三套事件模型。
CAPQ_BASE = "https://api.capquake.top/v1/"


def capq_fetch(path, timeout=10):
    try:
        d = session_json(CAPQ_BASE + path, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in (204, 404, 503):
            return None                      # 「暂无事件」不是故障，别刷红
        raise
    if isinstance(d, list):
        d = d[0] if d else None
    return d if isinstance(d, dict) and d else None


def norm_cap_jma(d):
    ev = norm_jma_eew({
        "EventID": d.get("EventID"), "Serial": d.get("Serial"),
        "OriginTime": d.get("OriginTime"), "AnnouncedTime": d.get("AnnouncedTime"),
        "Hypocenter": d.get("Hypocenter"), "Latitude": d.get("Latitude"),
        "Longitude": d.get("Longitude"), "Depth": d.get("Depth"),
        "Magunitude": d.get("Magunitude"), "MaxIntensity": d.get("MaxIntensity"),
        "isWarn": d.get("isWarn"), "isFinal": d.get("isFinal"),
        "isCancel": d.get("isCancel"), "isTraining": d.get("isTraining"),
        "isAssumption": d.get("isAssumption"), "isSea": d.get("isSea"),
        "Title": d.get("Title"), "WarnArea": d.get("WarnArea") or [],
    })
    if ev:
        ev["source"] = "cap_jma"
        ev["source_name"] = "CapQuake 気象庁 中継"
    return ev


def norm_cap_cea(d):
    mi = to_float(d.get("max_intensity"), 0.0) or 0.0
    ev = norm_cn_eew({
        "EventID": d.get("event_id"), "Latitude": d.get("latitude"),
        "Longitude": d.get("longitude"),
        "Magnitude": d.get("magnitude"),
        "Depth": d.get("depth") if d.get("depth") is not None else 10,
        "HypoCenter": d.get("location"),
        "OriginTime": d.get("OriginTime"),
        "ReportTime": d.get("AnnouncedTime"),
        "ReportNum": d.get("serial"),
        "MaxIntensity": mi,
    }, "cap_cea", "CapQuake 中国预警网")
    if ev:
        ev["cancel"] = bool(d.get("is_cancel"))
        ev["warn"] = not ev["cancel"]
        ev["source"] = "cap_cea"
        ev["source_name"] = "CapQuake 中国预警网"
    return ev


def norm_cap_cwa(d):
    ev = norm_cwa_eew({
        "ID": d.get("identifier") or d.get("event_id"),
        "Latitude": d.get("latitude"), "Longitude": d.get("longitude"),
        "Magnitude": d.get("magnitude"), "Depth": d.get("depth"),
        "HypoCenter": d.get("epicenter_name"),
        "OriginTime": d.get("OriginTime"),
        "ReportTime": d.get("AnnouncedTime"),
        "ReportNum": d.get("serial"),
        "MaxIntensity": d.get("max_intensity"),
        "isCancel": d.get("is_cancel"),
    })
    if ev:
        ev["source"] = "cap_cwa"
        ev["source_name"] = "CapQuake 台湾 CWA 中継"
    return ev


NORMALIZERS = {
    "cap_cea": norm_cap_cea,
    "cap_jma": norm_cap_jma,
    "cap_cwa": norm_cap_cwa,
    "jma_eew": norm_jma_eew,
    "cn_eew": lambda p: norm_cn_eew(p, "cn_eew", "中国地震台网"),
    "sc_eew": lambda p: norm_cn_eew(p, "sc_eew", "四川省地震局"),
    "fj_eew": lambda p: norm_cn_eew(p, "fj_eew", "福建省地震局"),
    "cq_eew": lambda p: norm_cn_eew(p, "cq_eew", "重庆市地震局"),
    "cwa_eew": norm_cwa_eew,
    "jma_obs": norm_jma_obs,
}


# ---------------- 台湾 P-Alert：公开 GraphQL，免 token ----------------
# 官方前端（palert.earth.sinica.edu.tw/realtime）就用这条 query，token 传空串。
# 返回 {测站代号: PGA(gal)}，全台 ~500 站在线，每秒一帧；这里按 10 秒拉一次，
# 够看出来「哪一片在摇」，又不至于把对方服务器当 CDN 刷。
PALERT_Q = ("query ($recordTime: Float, $type: Int, $token: String) { "
            "realtimePGA(recordTime: $recordTime, type: $type, token: $token) "
            "{ dataVals timestamp } }")

_PALERT_CTX = [None]
_PALERT_OPEN = [None]


def _palert_opener():
    """palert.earth.sinica.edu.tw 的证书缺 Subject Key Identifier，
    Python 3.13 的严格校验会直接拒（curl / 浏览器都放行）。只对这一个
    只读公共源放开校验，同时**不走系统代理**——代理对它返回 502。"""
    if _PALERT_OPEN[0] is None:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        _PALERT_CTX[0] = ctx
        _PALERT_OPEN[0] = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ctx),
        )
    return _PALERT_OPEN[0]


def palert_realtime(data_type=0, record_time=None):
    """P-Alert 实时 PGA/PGV。data_type: 0=PGA, 1=PGV"""
    body = json.dumps({
        "query": PALERT_Q,
        "variables": {
            "recordTime": float(record_time if record_time is not None else int(time.time())),
            "type": int(data_type),
            "token": "",
        },
    }).encode()
    req = urllib.request.Request(
        "https://palert.earth.sinica.edu.tw/graphql/", data=body, headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            # 官方只认自己的实时页当 Referer，不带就被挡
            "Referer": "https://palert.earth.sinica.edu.tw/realtime",
            "User-Agent": UA,
        })
    with _palert_opener().open(req, timeout=12) as r:
        raw = r.read()
    if not raw.strip():
        raise ValueError("空响应")
    d = json.loads(raw.decode("utf-8", "replace"))
    if d.get("errors"):
        raise ValueError("graphql: %s" % str(d["errors"])[:120])
    rt = ((d.get("data") or {}).get("realtimePGA") or {})
    vals = rt.get("dataVals") or {}
    if not isinstance(vals, dict) or not vals:
        raise ValueError("没有测站数据")
    out = {}
    for k, v in vals.items():
        try:
            out[str(k)] = round(float(v), 3)
        except (TypeError, ValueError):
            continue
    return {"vals": out, "ts": rt.get("timestamp") or ""}


TSU_GRADE = {
    "MajorWarning": "大津波警報",
    "Warning": "津波警報",
    "Watch": "津波注意報",
    "Unknown": "津波予報",
}


def norm_tsunami(payload):
    """气象厅津波予報列表 → 最新一条（按发表时刻取最新）

    字段：cancelled / issue.time / areas[].grade|name|immediate|firstHeight|maxHeight
    解除报（cancelled=true）也会保留，前端据此把横幅撤掉。
    """
    items = payload if isinstance(payload, list) else [payload]
    items = [x for x in items if isinstance(x, dict)]
    if not items:
        return None
    def _t(it):
        return parse_dt((it.get("issue") or {}).get("time"), JST) or 0
    it = max(items, key=_t)
    issue = it.get("issue") or {}
    ts = parse_dt(issue.get("time"), JST)
    areas = []
    for a in it.get("areas") or []:
        if not isinstance(a, dict):
            continue
        fh = a.get("firstHeight") or {}
        mh = a.get("maxHeight") or {}
        areas.append({
            "grade": a.get("grade") or "Unknown",
            "label": TSU_GRADE.get(a.get("grade"), "津波予報"),
            "name": a.get("name") or "",
            "immediate": bool(a.get("immediate")),
            "first": {
                "time": fh.get("arrivalTime") or "",
                "cond": fh.get("condition") or "",
            },
            "max": {
                "text": mh.get("description") or "",
                "value": to_float(mh.get("value")) if mh.get("value") is not None else None,
            },
        })
    return {
        "id": it.get("id") or "",
        "issued_ts": ts,
        "cancelled": bool(it.get("cancelled")),
        "areas": areas,
        "source": issue.get("source") or "気象庁",
        "raw_time": issue.get("time") or "",
    }


# ---------------- 气象厅 长周期地震动（LPGM） ----------------
# 列表页 eq_list.php（HTML，UTF-8）给出最近 30 天每次地震的最大阶級；
# 详情数据在 /eew/data/ltpgm/{eventId}/data/level.csv（Shift_JIS），
# 每行一个观测点：最大長周期地震動階級 + 1~7 秒各周期段的阶級。

LPGM_BASE = "https://www.data.jma.go.jp/eew/data/ltpgm"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _http_bytes(url, timeout=25):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=timeout) as r:
        return r.read()


def _zen_num(s):
    tbl = str.maketrans("０１２３４５６７８９．", "0123456789.")
    return str(s or "").translate(tbl)


def lpgm_fetch():
    """抓最新一次长周期观测，返回 {event_id, place, mag, max_class, stations...}"""
    import re, csv, io as _io
    html = _http_bytes(LPGM_BASE + "/eq_list.php").decode("utf-8", "replace")
    rows = re.findall(
        r"<tr>\s*<td>(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})時(\d{1,2})分</td>"
        r"\s*<td>([^<]*)</td>\s*<td>([^<]*)</td>\s*<td>階級(\d)</td>"
        r".*?eventId=(\d+)", html, re.S)
    if not rows:
        return None
    y, mo, d, hh, mm, place, mag, cls, eid = rows[0]
    origin = datetime.datetime(
        int(y), int(mo), int(d), int(hh), int(mm),
        tzinfo=datetime.timezone(datetime.timedelta(hours=9))).timestamp()
    mag_v = to_float(_zen_num(mag), 0.0)
    cls = int(cls)
    stations = []
    if cls >= 1:
        try:
            raw = _http_bytes("%s/%s/data/level.csv" % (LPGM_BASE, eid)).decode("cp932", "replace")
            lines = [ln for ln in raw.splitlines() if not ln.startswith("#")]
            for row in csv.reader(_io.StringIO("\n".join(lines))):
                if len(row) < 15:
                    continue
                try:
                    c = int(float(row[5]))
                    lat = float(row[13]); lon = float(row[14])
                except (ValueError, IndexError):
                    continue
                if c < 1:
                    continue
                stations.append([round(lat, 3), round(lon, 3), c, row[1]])
                if len(stations) >= 1200:
                    break
        except Exception:
            stations = []
    return {
        "event_id": eid,
        "origin_ts": origin,
        "place": place,
        "mag": mag_v,
        "max_class": cls,
        "stations": stations,
        "updated": time.time(),
        "url": "%s/event.php?eventId=%s" % (LPGM_BASE, eid),
    }


# ---------------- 气象厅 震度速報（VXSE51） ----------------
# 列表 list.json → 找 ttl=震度速報 的最新一条 → 详情 JSON 里的
# Body.Intensity.Observation.Pref[].Area[] 就是「震度○以上を観測した地域」。
# 没有震源（Head 里没有 Earthquake），所以前端只展示地域，不画震中。

JMA_QUAKE_BASE = "https://www.jma.go.jp/bosai/quake/data"
_JMA_INT = {"1": 10, "2": 20, "3": 30, "4": 40,
            "5-": 45, "5+": 50, "6-": 55, "6+": 60, "7": 70}


def sokuho_fetch():
    import json as _json
    try:
        lst = _json.loads(_http_bytes(JMA_QUAKE_BASE + "/list.json", timeout=20).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(lst, list):
        return None
    rows = [x for x in lst if isinstance(x, dict) and x.get("ttl") == "震度速報" and x.get("json")]
    if not rows:
        return None
    rows.sort(key=lambda x: x.get("rdt") or "", reverse=True)
    it = rows[0]
    rdt = it.get("rdt") or ""
    try:
        rep = datetime.datetime.fromisoformat(rdt).timestamp()
    except Exception:
        rep = time.time()
    if time.time() - rep > 1800:          # 半小时前的速报不再占卡片
        return None
    try:
        d = _json.loads(_http_bytes("%s/%s" % (JMA_QUAKE_BASE, it["json"]), timeout=20).decode("utf-8"))
    except Exception:
        return None
    head = d.get("Head") or {}
    body = ((d.get("Body") or {}).get("Intensity") or {}).get("Observation") or {}
    max_int = str(body.get("MaxInt") or "?")
    pref = {}
    regions = {}
    for p in body.get("Pref") or []:
        pn = p.get("Name") or ""
        if not pn:
            continue
        pi = _JMA_INT.get(str(p.get("MaxInt") or ""), 0)
        areas = p.get("Area") or []
        if isinstance(areas, dict):
            areas = [areas]
        pref[pn] = {"scale": pi, "label": str(p.get("MaxInt") or "?"), "n": len(areas)}
        for a in areas:
            an = a.get("Name") or ""
            ai = _JMA_INT.get(str(a.get("MaxInt") or ""), 0)
            if not an or ai <= 0:
                continue
            g = regions.get(ai)
            if g is None:
                regions[ai] = {"scale": ai, "label": str(a.get("MaxInt") or "?"), "prefs": [an]}
            else:
                g["prefs"].append(an)
    if not pref:
        return None
    try:
        origin = datetime.datetime.fromisoformat(head.get("TargetDateTime") or rdt).timestamp()
    except Exception:
        origin = rep
    return {
        "kind": "obs",
        "sim": False,
        "source": "jma_sokuho",
        "source_name": "気象庁 震度速報",
        "origin_ts": origin,
        "report_ts": rep,
        "place": "",
        "quake_str": "震源調査中（震度速報）",
        "issue_str": "気象庁 震度速報 · " + (rdt[11:16] if len(rdt) >= 16 else ""),
        "issue_no": 1,
        "max_scale": _JMA_INT.get(max_int, 0),
        "max_label": max_int,
        "point_count": 0,
        "points": [],
        "pref": pref,
        "regions": sorted(regions.values(), key=lambda g: -g["scale"]),
        "scales": dict(SCALE_LABEL),
    }


# ---------------- 气象厅 津波予報（官方 JSON） ----------------
# 和震度速报同源：bosai 列表 list.json → 取最新一条 → 详情 JSON。
# 以前走 P2PQuake 中继(api.p2pquake.net/v2/jma/tsunami)，2026-07 之后
# 不再转发津波报文，软件一直攥着几个月前的旧解除报，永远弹不出海啸横幅。
JMA_TSUNAMI_BASE = "https://www.jma.go.jp/bosai/tsunami/data"

# JMA 津波警報等コード（Category/Kind/Code）→ 内部等级；Name 优先，Code 兜底。
_TSU_CODE = {
    "30": "MajorWarning", "31": "MajorWarning",
    "20": "Warning", "21": "Warning",
    "10": "Watch",
    "71": "Unknown", "72": "Unknown", "80": "Unknown",
}


def _tsu_grade(kind):
    k = kind or {}
    name = str(k.get("Name") or "")
    if "大津波警報" in name:
        return "MajorWarning"
    if "津波警報" in name:
        return "Warning"
    if "津波注意報" in name:
        return "Watch"
    return _TSU_CODE.get(str(k.get("Code") or ""), "Unknown")


def _tsu_height(v):
    s = str(v or "").strip()
    if not s:
        return {"text": "", "value": None}
    m = re.search(r"[\d.]+", s)
    val = to_float(m.group(0)) if m else None
    if "m" in s or "メートル" in s or "未満" in s:
        text = s
    elif s.startswith("<"):
        text = s + "m"
    else:
        text = s + "m"
    return {"text": text, "value": val}


_ZH_TSU_PHRASES = [
    ("津波予報（若干の海面変動）を発表しました。", "已发布海啸预报（轻微海面变化）。"),
    ("津波注意報を発表しました。", "已发布海啸注意报。"),
    ("津波警報を発表しました。", "已发布海啸警报。"),
    ("大津波警報を発表しました。", "已发布大海啸警报。"),
    ("津波警報・注意報・予報を解除しました。", "已解除海啸警报、注意报和预报。"),
    ("津波警報・注意報・予報を発表しました。", "已发布海啸警报、注意报或预报。"),
    ("若干の海面変動が予想されますが、被害の心配はありません。",
     "预计会出现轻微海面变化，但无需担心受灾。"),
    ("若干の海面変動が予想されます", "预计会出现轻微海面变化"),
    ("被害の心配はありません", "无需担心受灾"),
]

_ZH_TSU_REPL = [
    ("大津波", "大海啸"), ("津波", "海啸"),
    ("注意報", "注意报"), ("警報", "警报"), ("予報", "预报"),
    ("若干の海面変動", "轻微海面变化"), ("発表", "发布"), ("解除", "解除"),
    ("予想されます", "预计会出现"), ("到達中", "正在到达"), ("到達", "到达"),
    ("推測", "推测"), ("半日程度", "半天左右"), ("継続", "持续"),
    ("可能性が高い", "可能性较大"), ("考えられます", "预计"), ("今後", "今后"),
    ("沿岸", "沿岸"), ("地方", "地方"),
    ("青森県", "青森县"), ("岩手県", "岩手县"), ("宮城県", "宫城县"),
    ("福島県", "福岛县"), ("茨城県", "茨城县"), ("千葉県", "千叶县"),
    ("神奈川県", "神奈川县"), ("静岡県", "静冈县"), ("愛知県", "爱知县"),
    ("三重県", "三重县"), ("和歌山県", "和歌山县"), ("徳島県", "德岛县"),
    ("高知県", "高知县"), ("福岡県", "福冈县"), ("佐賀県", "佐贺县"),
    ("長崎県", "长崎县"), ("熊本県", "熊本县"), ("大分県", "大分县"),
    ("宮崎県", "宫崎县"), ("鹿児島県", "鹿儿岛县"), ("沖縄県", "冲绳县"),
    ("東京都", "东京都"), ("大阪府", "大阪府"), ("北海道", "北海道"),
    ("東", "东"), ("西", "西"), ("南部", "南部"), ("北部", "北部"),
    ("中部", "中部"), ("県", "县"),
    ("島", "岛"), ("諸島", "诸岛"), ("半島", "半岛"), ("沖", "冲"),
    ("オホーツク海沿岸", "鄂霍次克海沿岸"),
    ("日本海沿岸", "日本海沿岸"), ("太平洋沿岸", "太平洋沿岸"),
    ("内浦湾", "内浦湾"), ("津軽海峡", "津轻海峡"), ("三陸沿岸", "三陆沿岸"),
    ("小笠原諸島", "小笠原诸岛"), ("伊豆諸島", "伊豆诸岛"),
    ("大東島地方", "大东岛地方"), ("宮古島・八重山地方", "宫古岛·八重山地方"),
]


def zh_tsunami_text(s):
    """气象厅津波报文/预报区名的轻量中文翻译（保留日文原名另行展示）。"""
    s = str(s or "")
    for a, b in _ZH_TSU_PHRASES:
        if a in s:
            s = s.replace(a, b)
    # 特殊短语已经整体替换过，下面再做通用词和地名的逐词转换
    for a, b in _ZH_TSU_REPL:
        if a in s:
            s = s.replace(a, b)
    return s


def tsunami_fetch():
    """直读气象厅官方津波予報，返回和 norm_tsunami 同构的 dict。"""
    import json as _json
    try:
        lst = _json.loads(_http_bytes(JMA_TSUNAMI_BASE + "/list.json", timeout=20).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(lst, list) or not lst:
        # 官方列表为空时显式清掉旧横幅/岸线，避免上一次海啸一直挂在状态里。
        return {"id": "", "issued_ts": 0, "cancelled": True, "areas": [],
                "source": "気象庁", "raw_time": ""}
    it = max(lst, key=lambda x: str(x.get("rdt") or "") if isinstance(x, dict) else "")
    if not isinstance(it, dict):
        return None
    rdt = it.get("rdt") or ""
    try:
        issue_ts = datetime.datetime.fromisoformat(rdt).timestamp()
    except Exception:
        issue_ts = time.time()
    cancelled = ("解除" in str(it.get("ift") or "")) or ("解除" in str(it.get("ttl") or ""))
    detail = None
    if it.get("json"):
        try:
            detail = _json.loads(_http_bytes(
                "%s/%s" % (JMA_TSUNAMI_BASE, it["json"]), timeout=20).decode("utf-8"))
        except Exception:
            detail = None
    head = (detail or {}).get("Head") or {}
    if ("解除" in str(head.get("InfoType") or "") or
            "解除" in str((head.get("Headline") or {}).get("Text") or "")):
        cancelled = True
    fc = ((((detail or {}).get("Body") or {}).get("Tsunami") or {}).get("Forecast") or {})
    items = fc.get("Item") or []
    if isinstance(items, dict):
        items = [items]
    areas = []
    for a in items:
        if not isinstance(a, dict):
            continue
        area = a.get("Area") or {}
        kind = (a.get("Category") or {}).get("Kind") or {}
        grade = _tsu_grade(kind)
        fh = a.get("FirstHeight") or {}
        mh = a.get("MaxHeight") or {}
        cond = str(fh.get("Condition") or "")
        nm = area.get("Name") or ""
        areas.append({
            "grade": grade,
            "label": TSU_GRADE.get(grade, "津波予報"),
            "code": str(area.get("Code") or ""),
            "name": nm,
            "name_zh": zh_tsunami_text(nm),
            "immediate": "到達" in cond,
            "first": {"time": fh.get("ArrivalTime") or "", "cond": cond},
            "max": _tsu_height(mh.get("TsunamiHeight")),
        })
    if cancelled:
        areas = []
    # 有效期以气象厅报文的 ValidDateTime 为准（不再写死 12 小时）；缺失才退回 12h。
    valid_ts = None
    vdt = str(head.get("ValidDateTime") or "")
    if vdt:
        try:
            valid_ts = datetime.datetime.fromisoformat(vdt).timestamp()
        except Exception:
            valid_ts = None
    if valid_ts is None:
        valid_ts = issue_ts + 12 * 3600
    body = (detail or {}).get("Body") or {}
    body_text = str(body.get("Text") or "")
    comments = ((body.get("Comments") or {}).get("WarningComment") or "")
    if isinstance(comments, list):
        comments = " ".join(str(c.get("Text") or "") for c in comments if isinstance(c, dict))
    elif isinstance(comments, dict):
        comments = str(comments.get("Text") or "")
    else:
        comments = str(comments or "")
    json_name = str(it.get("json") or "")
    official_url = ("https://www.jma.go.jp/bosai/tsunami/data/" + json_name) if json_name else ""
    eq = (detail or {}).get("Body", {}).get("Earthquake") or []
    eq = eq[0] if isinstance(eq, list) and eq else (eq if isinstance(eq, dict) else {})
    hypo = (eq.get("Hypocenter") or {}).get("Area") or {}
    lat = lon = dep = None
    coord = str(hypo.get("Coordinate") or "")
    cm = re.match(r"^([+-]?\d+(?:\.\d+)?)([+-]?\d+(?:\.\d+)?)([+-]?\d+(?:\.\d+)?)?", coord)
    if cm:
        lat, lon = float(cm.group(1)), float(cm.group(2))
        if cm.group(3):
            dep = abs(float(cm.group(3))) / 1000.0
    return {
        "id": str(it.get("eid") or it.get("ctt") or ""),
        "issued_ts": issue_ts,
        "cancelled": cancelled,
        "areas": areas,
        "source": "気象庁",
        "raw_time": rdt,
        "headline": (head.get("Headline") or {}).get("Text") or "",
        "headline_zh": zh_tsunami_text((head.get("Headline") or {}).get("Text") or ""),
        "text": body_text,
        "text_zh": zh_tsunami_text(body_text),
        "comment": comments,
        "comment_zh": zh_tsunami_text(comments),
        "valid_ts": valid_ts,
        "official_url": official_url,
        "place": hypo.get("Name") or it.get("anm") or "",
        "mag": to_float(eq.get("Magnitude")),
        "lat": lat, "lon": lon, "depth": dep,
    }


def apply_of(source_id, payload):
    """非事件型数据源（观测、海啸等）的归一化入口"""
    if source_id == "jma_obs":
        return norm_jma_obs(payload)
    if source_id == "jma_tsunami":
        # 官方 bosai 源返回的已是归一化结构，直接透传；
        # 老 P2PQuake 中继列表才需要 norm_tsunami 转换。
        if isinstance(payload, dict) and "issued_ts" in payload:
            return payload
        return norm_tsunami(payload)
    if source_id == "lpgm":
        return payload
    if source_id == "jma_sokuho":
        return payload
    return None


def catalog_of(source_id, payload):
    if source_id in ("earlyest", "shakealert"):
        return payload or []
    if source_id == "jma_cat":
        return norm_jma_catalog(payload)
    if source_id == "cenc_cat":
        return norm_cenc_catalog(payload)
    return []


def now_ts():
    return time.time()


def payload_ts(source_id, payload):
    """尽力从源返回里取「报文时间」，给数据源健康面板显示最近收到的报文。"""
    if not payload:
        return 0
    country = ""
    for s in SOURCES:
        if s.get("id") == source_id:
            country = s.get("country") or ""
            break
    tzh = 9 if country == "JP" else (8 if country in ("CN", "TW") else 0)
    tz = datetime.timezone(datetime.timedelta(hours=tzh))

    def _num(v):
        try:
            return float(v) if isinstance(v, (int, float)) else 0.0
        except Exception:
            return 0.0

    def _one(v):
        n = _num(v)
        if n > 1000000000:
            return n
        if isinstance(v, str):
            s = v.strip().replace("/", "-").replace("T", " ")
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    return datetime.datetime.strptime(s[:26], fmt).replace(tzinfo=tz).timestamp()
                except ValueError:
                    continue
            try:
                return datetime.datetime.fromisoformat(s).timestamp()
            except ValueError:
                return 0.0
        return 0.0

    KEYS = ("AnnouncedTime", "ReportTime", "reportTime", "time_full",
            "issued_ts", "report_ts", "origin_ts", "updated", "created_at", "timestamp", "time")

    def _scan(obj, depth=0):
        best = 0.0
        if depth > 3:
            return 0.0
        if isinstance(obj, dict):
            for k in KEYS:
                if k in obj:
                    v = _one(obj.get(k))
                    if v > best:
                        best = v
            if best:
                return best
            for v in list(obj.values())[:40]:
                if isinstance(v, (dict, list)):
                    v2 = _scan(v, depth + 1)
                    if v2 > best:
                        best = v2
            return best
        if isinstance(obj, list):
            for v in obj[:30]:
                if isinstance(v, (dict, list)):
                    v2 = _scan(v, depth + 1)
                    if v2 > best:
                        best = v2
            return best
        return 0.0

    return _scan(payload)


def is_active(e, now=None, max_age=900):
    """预警是否仍在有效窗口内（避免把几天前的旧速报当成警报）

    终报之后不能立刻把事件从 eew_list 里拿掉：前端还要把「第 N 报 / 終報」
    留 120 秒给人看清。所以 final 单独按 report_ts 算 120 秒；
    未终报的给 15 分钟窗口，避免长序列（或源端短暂抖动）在终报前就被判死。
    """
    if not e:
        return False
    now = now or time.time()
    if e.get("cancel") or e.get("training"):
        return False
    o = e.get("origin_ts")
    if not o:
        return False
    age = now - o
    if e.get("final"):
        r = e.get("report_ts") or o
        return -60 <= age and (now - r) <= 120
    return -60 <= age <= max_age


# ---------------- Jian Project（WebSocket 预警流） ----------------
# 鉴权三步（文档「连接鉴权」）：
#   1. 登录密钥 lk_ --POST /api/refresh--> 长期 Token rt_（259200 分钟，基本等于长期）
#   2. rt_ --POST /api/access--> 访问令牌 at_（1 小时，最多 3 条并发连接）
#   3. wss 握手时可带，或连上后 15 秒内发一条纯文本 at_…
# 未授权累计被掐断 10 次会封 IP 一小时，所以这里所有失败都退避，绝不猛重连。

JIAN_AUTH = "https://auth.sismotide.top/api/access"
JIAN_REFRESH = "https://auth.sismotide.top/api/refresh"


def jian_exchange(lk, timeout=15):
    """lk_ 登录密钥 → rt_ 长期令牌。

    邮件里发的是 lk_（一次性、5 分钟），连流用的是 rt_。以前界面只收 rt_，
    用户拿着邮件里的 lk_ 怎么填都连不上——这里按官方文档换一次票，
    成功就把 rt_ 存下来，之后启动直接用，不用再换。
    返回 (rt, 错误说明)。
    """
    lk = str(lk or "").strip()
    if not lk.startswith("lk_"):
        return "", "不是 lk_ 开头的登录密钥"
    req = urllib.request.Request(
        JIAN_REFRESH, data=b"", method="POST",
        headers={"Authorization": "Bearer " + lk,
                 "Accept": "application/json", "User-Agent": UA})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        text = b""
        try:
            text = exc.read()
        except Exception:
            pass
        t = text.decode("utf-8", "replace")
        if "invalid_login_key" in t or "4101" in t:
            return "", "登录密钥无效或已被使用（lk_ 只能换一次，请去申请页重新发一封）"
        if "invalid_token_format" in t or "4002" in t:
            return "", "登录密钥格式不对（应为 lk_ 开头的一整串）"
        if "account_banned" in t:
            return "", "该账号在 Jian 已被封禁，请联系 Jian Project"
        return "", "换票失败：%s" % (t.strip()[:120] or exc.code)
    except Exception as exc:
        return "", "换票请求失败：%s" % str(exc)[:120]
    tok = str(d.get("token") or d.get("refresh_token") or d.get("rt") or "")
    if not tok.startswith("rt_"):
        return "", "换票返回里没有 rt_：%s" % str(d)[:120]
    return tok, ""
JIAN_HOST = "api.sismotide.top"
JIAN_BACKUP_HOST = "api.jianproject.cloud"


class JianBanned(Exception):
    """密钥被服务端封禁：继续重连只会加重处罚，要长时间静默。"""


class JianFeed:
    """Jian Project 的 WebSocket 长连接。

    线程里跑 run()，每条业务帧回调 on_event(dict)。断线按 1/2/4/8/16/30 秒退避，
    at_ 过期（1 小时）前 5 分钟自动换新票，避免连上后被踢。
    """

    def __init__(self, rt, path="/jma-eew", on_event=None, log=None, on_alive=None):
        self.rt = str(rt or "").strip()
        self.path = path
        self.on_event = on_event
        self.on_alive = on_alive            # 心跳/每帧都回调一次，用来刷新源状态
        self.log = log or (lambda *a: None)
        self.at = ""
        self.at_ts = 0.0
        self.at_ttl = 3600
        self.alive = True

    # ---- 换票 ----
    def _access(self):
        req = urllib.request.Request(
            JIAN_AUTH, data=b"", method="POST",
            headers={"Authorization": "Bearer " + self.rt,
                     "Accept": "application/json",
                     "User-Agent": UA})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            r = opener.open(req, timeout=15)
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:
                pass
            text = body.decode("utf-8", "replace")
            if "account_banned" in text or "4006" in text:
                raise JianBanned("密钥被服务端封禁（account_banned），请到 Jian 重新申请")
            raise
        with r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        tok = str(d.get("token") or "")
        if not d.get("ok") or not tok.startswith("at_"):
            raise ValueError("换票失败: %s" % str(d)[:160])
        self.at = tok
        self.at_ts = time.time()
        self.at_ttl = int(d.get("expires_after_sec") or 3600)
        self.log("jian at_ ok ttl=%ds" % self.at_ttl)
        return tok

    def _token(self):
        if not self.at or time.time() - self.at_ts > max(60, self.at_ttl - 300):
            self._access()
        return self.at

    # ---- WebSocket ----
    def _connect(self):
        for host in (JIAN_HOST, JIAN_BACKUP_HOST):
            try:
                ctx = ssl.create_default_context()
                raw = socket.create_connection((host, 443), timeout=12)
                s = ctx.wrap_socket(raw, server_hostname=host)
                key = base64.b64encode(os.urandom(16)).decode()
                s.sendall((
                    "GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
                    "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
                    "Sec-WebSocket-Version: 13\r\nOrigin: https://%s\r\n"
                    "User-Agent: %s\r\n\r\n" % (self.path, host, key, host, UA)).encode())
                buf = b""
                while b"\r\n\r\n" not in buf:
                    d = s.recv(4096)
                    if not d:
                        raise EOFError("握手被关闭")
                    buf += d
                head = buf.split(b"\r\n\r\n")[0].decode("latin1")
                if "101" not in head.split("\r\n")[0]:
                    raise EOFError(head.split("\r\n")[0])
                return s, host
            except Exception as exc:
                self.log("jian connect %s 失败: %s" % (host, exc))
                continue
        return None, ""

    @staticmethod
    def _send_text(s, text):
        data = text.encode()
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    @staticmethod
    def _pong(s, payload):
        hdr = bytearray([0x8A])
        n = len(payload)
        hdr.append(0x80 | n)
        mask = os.urandom(4)
        hdr += mask
        s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    @staticmethod
    def _read(s, n):
        b = b""
        while len(b) < n:
            d = s.recv(n - len(b))
            if not d:
                raise EOFError("连接结束")
            b += d
        return b

    def _recv(self, s):
        h = self._read(s, 2)
        op = h[0] & 0x0F
        ln = h[1] & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._read(s, 2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._read(s, 8))[0]
        return op, self._read(s, ln)

    def run(self):
        backoff = 1
        while self.alive:
            s = None
            try:
                tok = self._token()
                s, host = self._connect()
                if s is None:
                    raise EOFError("主备都连不上")
                s.settimeout(45)
                self._send_text(s, tok)          # 15 秒内必须发，否则被掐
                self.log("jian 已连 %s%s" % (host, self.path))
                if self.on_alive:
                    self.on_alive()
                backoff = 1
                while self.alive:
                    op, payload = self._recv(s)
                    if op == 1:
                        if self.on_alive:
                            self.on_alive()
                        try:
                            msg = json.loads(payload.decode("utf-8", "replace"))
                        except ValueError:
                            continue
                        if self.on_event:
                            try:
                                self.on_event(msg)
                            except Exception as exc:
                                self.log("jian 处理帧出错: %s" % exc)
                    elif op == 9:
                        self._pong(s, payload)
                        if self.on_alive:
                            self.on_alive()
                    elif op == 8:
                        self.log("jian close: %s" % payload[:80])
                        break
            except JianBanned as exc:
                # 被封了还每 30 秒撞一次，只会让处罚更久。静默 10 分钟再试。
                self.log("jian 断开: %s" % exc)
                time.sleep(600)
                backoff = 1
            except Exception as exc:
                self.log("jian 断开: %s" % exc)
                time.sleep(backoff)
                backoff = min(30, backoff * 2)
            finally:
                try:
                    if s:
                        s.close()
                except Exception:
                    pass
