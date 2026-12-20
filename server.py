"""中日地震预警监视台 —— 本地服务

用法：python server.py [--port 8765] [--no-browser]
浏览器打开 http://127.0.0.1:8765/
"""
import argparse
import copy
import origin_fusion
import hashlib
import json
import ssl
import subprocess
import math
import re
import os
import queue
import random
import shutil
import sys
import tempfile
import threading
import time
import traceback
import datetime
import urllib.parse
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

import sources
import history
import auth
import stations as station_data
import ttable
import bili
try:
    import gq_client
except Exception:
    gq_client = None

FROZEN = bool(getattr(sys, "frozen", False))
# 打包后：资源在 _MEIPASS，可写数据放在 exe 旁边
APP_DIR = os.path.dirname(sys.executable) if FROZEN else \
    os.path.dirname(os.path.abspath(__file__))
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
WEB_DIR = os.path.join(RES_DIR, "web")
DATA_DIR = os.path.join(APP_DIR, "data")


def _data_file(name):
    """可写数据目录里的文件；打包时随 exe 带的那份先复制出来（只复制一次）"""
    dst = os.path.join(DATA_DIR, name)
    if os.path.exists(dst):
        return dst
    src = os.path.join(RES_DIR, "data", name)
    if os.path.exists(src) and os.path.abspath(src) != os.path.abspath(dst):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            shutil.copyfile(src, dst)
            return dst
        except Exception:
            return src
    return dst


import pointgeo
POINTGEO = pointgeo.PointGeo(os.path.join(DATA_DIR, "point_geo.json"),
                             _data_file("jp_places.json"))
_geo_busy = [False]
CUSTOM_STATIONS = os.path.join(DATA_DIR, "custom_stations.json")
USER_DATA = os.path.join(DATA_DIR, "users")


def _user_path(name):
    """账号目录路径，不创建。删号时要先算路径再删，不能顺手建出来。"""
    safe = re.sub(r"[^\w\u4e00-\u9fa5.-]", "_", name or "_")[:48] or "_"
    return os.path.join(USER_DATA, safe)


def user_dir(name):
    p = _user_path(name)
    os.makedirs(p, exist_ok=True)
    return p


def user_file(name, fn):
    return os.path.join(user_dir(name), fn)
VERSION = "1.41.0"
APP_NAME = "震线 EEW"
HOMEPAGE = "https://github.com/13535037476/eew-monitor"
INSTALL_FILE = os.path.join(APP_DIR, "install.json")
UNINSTALLER = os.path.join(APP_DIR, "uninstall.exe")
UPDATE_URL_DEFAULT = "https://raw.githubusercontent.com/13535037476/eew-monitor/main/update.json"
UPDATE_URL_GH_API = "https://api.github.com/repos/13535037476/eew-monitor/releases/latest"

# ---------------------------------------------------------------- 安装 / 更新
# 安装包会在安装目录写一份 install.json；便携版（直接双击 exe）没有这个文件。
# 设置里的「卸载」和「检查更新」都靠它判断自己是被安装的还是一份绿色版。
_UPDATE_LOCK = threading.Lock()
_UPDATE_CACHE = {"at": 0.0, "data": None}
_DL = {"state": "idle", "pct": 0, "path": "", "error": "", "ver": "", "at": 0.0}


def _install_info():
    info = {}
    try:
        with open(INSTALL_FILE, encoding="utf-8") as f:
            info = json.load(f) or {}
    except Exception:
        info = {}
    has_uninst = os.path.isfile(UNINSTALLER)
    return {
        "app": APP_NAME,
        "version": VERSION,
        "dir": APP_DIR,
        "frozen": FROZEN,
        "installed": bool(has_uninst and info.get("version")),
        "install_version": str(info.get("version") or ""),
        "installed_at": str(info.get("installed_at") or ""),
        "uninstaller": UNINSTALLER if has_uninst else "",
        "update_url": str(info.get("update_url") or UPDATE_URL_DEFAULT),
        "homepage": str(info.get("homepage") or HOMEPAGE),
        "portable": not bool(has_uninst and info.get("version")),
    }


def _vtuple(s):
    nums = re.findall(r"\d+", str(s or ""))
    t = tuple(int(x) for x in nums[:3])
    return t + (0,) * (3 - len(t))


# ---------------- 网络回退：直连不通就走本地代理 ----------------
# 国内直连 GitHub 常常不通，用户机器上多半挂着 v2rayN/Clash 之类的本地代理。
# 依次试：上次记住的路 → urllib 默认（环境变量/已启用的系统代理）→ 注册表里写的
# 代理（哪怕系统代理开关是关的）→ 常见本地代理端口 → 明确不走代理。
# 找到能用的就记住，失败就换下一条。
_NET = {"proxy": "unset"}


def _registry_proxy():
    """读注册表 ProxyServer；系统代理开关没开也读，很多加速器改完不复原开关。"""
    try:
        import winreg
        k = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        srv, _ = winreg.QueryValueEx(k, "ProxyServer")
        try:
            k.Close()
        except Exception:
            pass
        if ";" in srv or "=" in srv:
            parts = dict(p.split("=", 1) for p in srv.split(";") if "=" in p)
            srv = parts.get("https") or parts.get("http") or ""
        if srv and not srv.startswith("http"):
            srv = "http://" + srv
        return srv or ""
    except Exception:
        return ""


def _proxy_candidates():
    out = [_registry_proxy()]
    for port in ("10800", "7890", "10809", "10808", "7897"):
        out.append("http://127.0.0.1:" + port)
    return [p for p in out if p]


def _net_open(url, timeout=8, headers=None):
    """带代理回退的 urlopen，返回响应对象；找到能用的路就记在 _NET 里。"""
    hdrs = {"User-Agent": "EEWMonitor/" + VERSION}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    order = []
    if _NET["proxy"] != "unset":
        order.append(_NET["proxy"])            # 上次走通的优先
    order.append(None)                          # urllib 默认：环境变量/已启用系统代理
    order.extend(_proxy_candidates())           # 注册表 + 常见本地端口
    order.append("__direct__")                  # 明确不走代理兜底
    seen, last_err = set(), ""
    for p in order:
        if p in seen:
            continue
        seen.add(p)
        try:
            if p is None:
                op = urllib.request.build_opener()
            elif p == "__direct__":
                op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            else:
                op = urllib.request.build_opener(urllib.request.ProxyHandler(
                    {"http": p, "https": p}))
            r = op.open(req, timeout=timeout)
            _NET["proxy"] = p
            return r
        except Exception as e:
            last_err = "%s: %s" % (p or "default", e)
            if p == _NET["proxy"]:
                _NET["proxy"] = "unset"         # 记住的路挂了，重新探测
    raise RuntimeError("连不上更新服务器（各条路都试过了）：%s" % last_err)


def _fetch_json(url, timeout=8):
    with _net_open(url, timeout=timeout, headers={"Accept": "application/json"}) as r:
        raw = r.read(400000)
    return json.loads(raw.decode("utf-8", "replace"))


def _manifest(d):
    """吃得下两种格式：自己写的 update.json，和 GitHub 的 releases/latest。"""
    if not isinstance(d, dict):
        return None
    if "tag_name" in d:
        url, size, sha = "", 0, ""
        for a in (d.get("assets") or []):
            n = (a.get("name") or "").lower()
            if n.endswith(".exe"):
                url = a.get("browser_download_url") or ""
                size = int(a.get("size") or 0)
                dg = str(a.get("digest") or "")
                if dg.startswith("sha256:"):
                    sha = dg.split(":", 1)[1]
                if "setup" in n:
                    break
        body = d.get("body") or ""
        return {"version": str(d.get("tag_name") or "").lstrip("vV"), "url": url,
                "size": size, "sha256": sha,
                "notes": body[:4000], "published": str(d.get("published_at") or "")[:19].replace("T", " ")}
    url = d.get("url") or d.get("download") or d.get("setup") or ""
    return {"version": str(d.get("version") or "").lstrip("vV"), "url": url,
            "notes": str(d.get("notes") or "")[:4000], "published": str(d.get("published") or ""),
            "size": int(d.get("size") or 0), "sha256": str(d.get("sha256") or "")}


def check_update(force=False):
    """查更新。成功/失败都缓存 10 分钟，force=True 时强制重查。"""
    now = time.time()
    with _UPDATE_LOCK:
        if not force and _UPDATE_CACHE["data"] is not None and now - _UPDATE_CACHE["at"] < 600:
            return _UPDATE_CACHE["data"]

    info = _install_info()
    urls = [info.get("update_url"), UPDATE_URL_DEFAULT, UPDATE_URL_GH_API]
    seen, err = set(), ""
    for u in urls:
        if not u or u in seen:
            continue
        seen.add(u)
        try:
            m = _manifest(_fetch_json(u))
            if not m or not m.get("version"):
                continue
            cur, new = _vtuple(VERSION), _vtuple(m["version"])
            out = {"ok": True, "current": VERSION, "latest": m["version"],
                   "has": new > cur, "url": m.get("url") or "", "notes": m.get("notes") or "",
                   "size": int(m.get("size") or 0), "sha256": m.get("sha256") or "",
                   "published": m.get("published") or "", "source": u, "at": int(now)}
            with _UPDATE_LOCK:
                _UPDATE_CACHE.update({"at": now, "data": out})
            return out
        except Exception as e:
            err = "%s" % e
    out = {"ok": False, "current": VERSION, "has": False, "error": err or "连不上更新服务器",
           "at": int(now)}
    with _UPDATE_LOCK:
        _UPDATE_CACHE.update({"at": now, "data": out})
    return out


def _download_thread(url, dst, ver, sha="", size=0):
    try:
        _DL.update({"state": "downloading", "pct": 0, "path": "", "error": "", "ver": ver})
        h = hashlib.sha256()
        got = total = 0
        with _net_open(url, timeout=60) as r, open(dst, "wb") as f:
            try:
                total = int(r.headers.get("Content-Length") or 0)
            except Exception:
                total = 0
            while True:
                b = r.read(256 * 1024)
                if not b:
                    break
                f.write(b)
                h.update(b)
                got += len(b)
                if total:
                    _DL["pct"] = min(99, int(got * 100 / total))
        if got < 1024 * 512:
            raise RuntimeError("下载到的文件太小（%d 字节），可能不是安装包" % got)
        if size and got != size:
            raise RuntimeError("下载不完整（%d/%d 字节），请重试" % (got, size))
        if sha and h.hexdigest().lower() != sha.lower():
            raise RuntimeError("校验不一致，文件可能被改过")
        _DL.update({"state": "ready", "pct": 100, "path": dst, "error": "", "ver": ver})
    except Exception as e:
        _DL.update({"state": "error", "pct": 0, "error": str(e), "ver": ver})


def start_update_download(force=False):
    """下载安装包到临时目录；已经下过就直接复用。"""
    if _DL["state"] == "downloading":
        return dict(ok=True, state="downloading")
    up = check_update(force)
    if not up.get("ok"):
        return {"ok": False, "error": up.get("error") or "检查更新失败"}
    if not up.get("has"):
        return {"ok": False, "error": "已经是最新版本 %s" % VERSION}
    url = up.get("url") or ""
    if not url.startswith("https://"):
        return {"ok": False, "error": "更新地址不是 https，拒绝下载"}
    dst = os.path.join(tempfile.gettempdir(), "震线EEW-Setup-%s.exe" % up["latest"])
    want = int(up.get("size") or 0)
    if os.path.isfile(dst) and os.path.getsize(dst) > 1024 * 512:
        # 以前只要 >512KB 就当「下好了」：半个包会被当成完整包，装的时候报
        # "Could not load PyInstaller's embedded PKG archive"。现在必须对上体积。
        if not want or os.path.getsize(dst) == want:
            _DL.update({"state": "ready", "pct": 100, "path": dst, "error": "", "ver": up["latest"]})
            return {"ok": True, "state": "ready"}
        try:
            os.remove(dst)
        except OSError:
            pass
    threading.Thread(target=_download_thread,
                     args=(url, dst, up["latest"], up.get("sha256") or "", want), daemon=True).start()
    return {"ok": True, "state": "downloading"}


def run_update_installer():
    """把下载好的安装包拉起来（静默覆盖安装），然后退出本进程。"""
    p = _DL.get("path") or ""
    if _DL.get("state") != "ready" or not os.path.isfile(p):
        return {"ok": False, "error": "还没下载完"}
    try:
        subprocess.Popen([p, "/S", "--relaunch"], cwd=os.path.dirname(p), close_fds=True)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    threading.Timer(1.2, lambda: os._exit(0)).start()
    return {"ok": True, "started": True}


def run_uninstaller():
    info = _install_info()
    if not info["installed"]:
        return {"ok": False, "error": "这是便携版，没有安装记录：直接删掉程序文件夹就行",
                "portable": True}
    try:
        subprocess.Popen([info["uninstaller"]], cwd=APP_DIR, close_fds=True)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    threading.Timer(1.5, lambda: os._exit(0)).start()
    return {"ok": True, "started": True}


# ---------------- 站点所有者 ----------------
# 这套东西默认是本机一家人用，账号管理（建号/改密/踢设备/替人配密钥）
# 只给「所有者」一个账号，其余账号只能管自己的数据源密钥。
# 换人部署时用环境变量 EEW_OWNER 指定，不用改代码。
OWNER = (os.environ.get("EEW_OWNER") or "eggy").strip()


def is_owner(u):
    return bool(u) and (u.get("name") or "") == OWNER

# ---------------- 可调阈值（settings.json 里的 gqMag） ----------------
# 前端设置面板改「全球检测最小震级」后会 POST /api/settings 落盘，
# 这里按文件 mtime 惰性重读，列表和进行中事件都用同一个阈值筛。
_SET_CACHE = {"mtime": 0.0, "data": {}}


def _load_settings():
    p = os.path.join(DATA_DIR, "settings.json")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return {}
    if mt != _SET_CACHE["mtime"]:
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            _SET_CACHE["data"] = d if isinstance(d, dict) else {}
            _SET_CACHE["mtime"] = mt
        except (OSError, ValueError):
            pass
    return _SET_CACHE["data"]


def _gq_min_mag():
    try:
        v = float(_load_settings().get("gqMag", 3.0))
    except (TypeError, ValueError):
        v = 3.0
    return max(0.5, min(8.0, v))


def _gq_sta_hold():
    """GQ 台站亮灯保持秒数（设置 gqStaHold，60~900，默认 300）。

    官方客户端里台站亮起后整个事件期间都保持着；以前固定 90 秒，
    波前还没扫完就熄一大片，看上去就是「人家满屏亮、我们只有几个点」。
    """
    try:
        v = float(_load_settings().get("gqStaHold", 300))
    except (TypeError, ValueError):
        v = 300.0
    return max(60.0, min(900.0, v))

# 桌面版：声音交给 Windows 直接播，绕开浏览器自动播放限制
DESKTOP = os.environ.get("EEW_DESKTOP") == "1"
try:
    import winsound
    HAVE_WINSOUND = True
except Exception:
    winsound = None
    HAVE_WINSOUND = False

# ---------------- 声音调度 ----------------
# 以前是一条「evt 队列」把所有播报串起来：队列一堵后面全延误，而且不同类别
# 共用同一个 MCI 别名，警报音一来就把正在念的人声掐断——这就是「有时候声音乱掉」。
# 现在改成「每个声音独占一条音频实例」：
#   · 不同类别各播各的，互不打断、互不排队（alarm / event / st0 / st1 / prev）
#   · 同一类别的新请求顶掉同类旧请求，两句人声不会叠着念
#   · 固定 10 条 MCI 别名当池子，播完自动归还，不够用时抢最早那一条
# 没有 MCI 时退回 winsound 单流播放。
_SND_ALIAS_N = 10
_SND_ALIASES = ["eew_p%d" % i for i in range(_SND_ALIAS_N)]
_SND_FREE = list(_SND_ALIASES)      # 空闲别名
_SND_SLOT = {}                      # 类别 → 正在使用的别名
_SND_GEN = {}                       # 类别 → 代号（新请求 +1，旧线程看到变了就退出）
_SND_POOL = threading.Lock()
_SND_CV = threading.Condition()
_MCI_LOCK = threading.Lock()
_MCI_ERR = [0]     # 最近一次 MCI 错误码，/api/sound/log 里带上，方便排查「有时候没声」
_SND_LOG = []      # 最近实际播放/被丢弃的记录，GET /api/sound/log 可查
_SND_LAST = {}     # 去重：tag|文件名 -> 上次请求时间

try:
    import ctypes
    _MCI = ctypes.windll.winmm.mciSendStringW
    HAVE_MCI = True
except Exception:
    _MCI = None
    HAVE_MCI = False


def _wav_dur(p):
    try:
        import wave
        with wave.open(p, "rb") as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except Exception:
        return 0.0


def _mci(cmd):
    """发一条 MCI 命令，返回 (错误码, 输出)"""
    try:
        buf = ctypes.create_unicode_buffer(256)
        code = _MCI(cmd, buf, 256, 0)
        return code, buf.value
    except Exception:
        return -1, ""


def _mci_play(alias, path):
    """在指定别名上开一个新实例并播放（同别名会先关掉，不同别名可以并存）

    偶尔会碰上「设备正被别的程序占着」「上一条还没关干净」导致 open 失败，
    这时候整条语音就没声了。所以失败后稍等再试一次，仍然失败就记下错误码，
    由调用方退回 winsound，宁可品质差一点也不要静音。
    """
    with _MCI_LOCK:
        for attempt in (0, 1):
            _mci("stop " + alias)
            _mci("close " + alias)
            code, _ = _mci('open "%s" type waveaudio alias %s' % (path, alias))
            if not code:
                code, _ = _mci("play " + alias)
                _MCI_ERR[0] = code
                return code == 0
            _MCI_ERR[0] = code
            if attempt == 0:
                time.sleep(0.06)
        return False


def _mci_stop(alias):
    with _MCI_LOCK:
        _mci("stop " + alias)
        _mci("close " + alias)


def _mci_volume(alias, v):
    """调某个别名的音量（0~1000）。台站语音说话时把事件语音压下去，两条都听得清。"""
    with _MCI_LOCK:
        _mci("setaudio %s volume to %d" % (alias, max(0, min(1000, int(v)))))


def _snd_record(kind, tag, files, note=""):
    with _SND_CV:
        _SND_LOG.append({
            "t": round(time.time(), 2), "kind": kind, "tag": tag or "-",
            "files": [os.path.basename(f) for f in files], "note": note,
        })
        if len(_SND_LOG) > 200:
            del _SND_LOG[:-150]


def _play_fallback(path):
    try:
        winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
        return True
    except Exception:
        return False


def _play_one(alias, path):
    """播一个文件，返回 (是否出声, MCI 错误码)。"""
    if HAVE_MCI:
        if _mci_play(alias, path):
            return True, 0
        if HAVE_WINSOUND:
            # winsound 是单流，一放就把正在响的其它声音全掐掉。只有确实没人在播
            # 的时候才退它，否则宁可这一声哑掉，也别炸掉正在念的播报。
            with _SND_POOL:
                busy = len(_SND_SLOT) > 1
            if not busy and _play_fallback(path):
                return True, _MCI_ERR[0]
        return False, _MCI_ERR[0]
    return _play_fallback(path), 0


def _snd_alloc(tag):
    """给这一类别分配一条独占别名。同类旧的一路先停掉，不同类别各播各的。"""
    with _SND_POOL:
        old = _SND_SLOT.pop(tag, None)
        if old is not None:
            if HAVE_MCI:
                _mci_stop(old)
            _snd_record("cut", tag, [], "旧的一路被新的顶掉")
            if old not in _SND_FREE:
                _SND_FREE.append(old)
        alias = _SND_FREE.pop() if _SND_FREE else None
        if alias is None:                      # 池子用光：抢最早占着的那条
            victim = next(iter(_SND_SLOT.items()), None)
            if victim:
                _SND_SLOT.pop(victim[0], None)
                alias = victim[1]
                _SND_GEN[victim[0]] = _SND_GEN.get(victim[0], 0) + 1
        if alias is None:
            return None, 0
        _SND_SLOT[tag] = alias
        gen = _SND_GEN.get(tag, 0) + 1
        _SND_GEN[tag] = gen
        return alias, gen


def _snd_release(tag, alias, gen):
    """播放线程收尾：只有自己那一代还占着这条别名时才归还。
    别名会被新请求立刻回收复用，按 gen 判定才不会把新请求的占用误删掉。"""
    with _SND_POOL:
        if _SND_SLOT.get(tag) == alias and _SND_GEN.get(tag) == gen:
            _SND_SLOT.pop(tag, None)
            if alias not in _SND_FREE:
                _SND_FREE.append(alias)


def _duck_event(on):
    """台站音响的时候把事件人声压低到 32%，两条一起响也听得清"""
    if not HAVE_MCI:
        return
    with _SND_POOL:
        alias = _SND_SLOT.get("event")
    if alias:
        _mci_volume(alias, 320 if on else 1000)


def _snd_play(tag, files, delay=0.0):
    """把一段语音播到它自己的别名上（不阻塞调用方）"""
    alias, gen = _snd_alloc(tag)
    if alias is None:
        _snd_record("fail", tag, files, "no-alias")
        return False
    duck = tag.startswith("st") and HAVE_MCI

    def run():
        if delay > 0:
            time.sleep(delay)
        if _SND_GEN.get(tag) != gen:
            _snd_release(tag, alias, gen)
            return
        if duck:
            _duck_event(True)
        try:
            for p in files:
                if _SND_GEN.get(tag) != gen:
                    if HAVE_MCI:
                        _mci_stop(alias)
                    break
                ok, err = _play_one(alias, p)
                if not ok:
                    _snd_record("fail", tag, [p], "mci=%d" % err)
                    continue
                if err:
                    _snd_record("fallback", tag, [p], "mci=%d" % err)
                _snd_record("play", tag, [p])
                end = time.time() + max(0.2, _wav_dur(p) + 0.04)
                while time.time() < end:
                    if _SND_GEN.get(tag) != gen:
                        if HAVE_MCI:
                            _mci_stop(alias)
                        break
                    time.sleep(0.03)
        finally:
            if duck:
                _duck_event(False)
            _snd_release(tag, alias, gen)

    threading.Thread(target=run, daemon=True).start()
    return True


# 台站音两路轮换：最多两路同时响，第三声才顶掉最早那一路
_SND_ST_SLOT = [0]


def _snd_enqueue(files, prio=0, tag="", ttl=8.0):
    """alarm → 警报音；event → 人声播报；st → 台站震度；preview → 停全部再试听

    每个类别各占一条别名，互不排队、互不打断。event 晚 0.25s 起播，
    让警报音先亮出来，但不必等它播完（以前就是串在一起等，听起来慢半拍）。
    """
    if not files or not (HAVE_MCI or HAVE_WINSOUND):
        return False
    # 同一组文件 + 同一个 tag，短时间内只播一次：
    # 两个窗口（桌面窗口 + 浏览器标签）同时开着也不会叠着念两遍
    files = list(dict.fromkeys(files))
    key = "%s|%s" % (tag, ",".join(os.path.basename(f) for f in files))
    now0 = time.time()
    # 台站音允许同一档连着响（两声一组），去重窗口收窄到 0.15s，否则第二声被吞
    dup_win = 0.15 if tag == "st" else 1.5
    if now0 - _SND_LAST.get(key, 0) < dup_win:
        _snd_record("skip-dup", tag, files)
        return False
    _SND_LAST[key] = now0
    if len(_SND_LAST) > 120:
        _SND_LAST.clear()

    if tag == "preview":
        _stop_all()
        return _snd_play("prev", files)

    if tag == "st":
        _SND_ST_SLOT[0] = 1 - _SND_ST_SLOT[0]
        return _snd_play("st%d" % _SND_ST_SLOT[0], files)

    if tag == "alarm":
        return _snd_play("alarm", files)

    # 海啸警报单独一条：前奏 + 等级人声要连着播，
    # 不能塞进 event 通道等 EEW 人声，也不能被它顶掉。
    if tag in ("tsu", "tsunami"):
        return _snd_play("tsu", files)

    # 人声播报：稍等半拍，别被警报音的三连音盖住开头
    return _snd_play("event", files, delay=0.25)


def _stop_tag(tag):
    """停掉某一类别当前那一路（只影响它自己，别的类别继续播）"""
    with _SND_POOL:
        alias = _SND_SLOT.pop(tag, None)
        _SND_GEN[tag] = _SND_GEN.get(tag, 0) + 1
        if alias is not None and alias not in _SND_FREE:
            _SND_FREE.append(alias)
    if alias is not None and HAVE_MCI:
        _mci_stop(alias)


def _stop_station():
    """只停台站那两路（最终报之后不该再冒人声）"""
    for tag in ("st0", "st1"):
        _stop_tag(tag)


def _stop_all():
    """全停：所有类别、所有别名"""
    with _SND_POOL:
        tags = list(_SND_SLOT.keys())
    for t in tags:
        _stop_tag(t)
    if HAVE_MCI:
        for a in list(_SND_ALIASES):
            _mci_stop(a)
    else:
        _snd_halt()


def _snd_halt():
    if winsound:
        try:
            winsound.PlaySound(None, 0)
        except Exception:
            pass


LOCK = threading.RLock()   # 可重入：防止锁内再进 build_state() 造成自死锁


class Hub:
    """SSE 客户端广播（按账号桶分投：甲的预警不会推到乙的界面）"""

    def __init__(self):
        self.clients = []          # [(bucket, queue.Queue)]
        self.lock = threading.Lock()

    def add(self, bucket=""):
        q = queue.Queue(maxsize=8)
        with self.lock:
            self.clients.append((bucket or "", q))
        return q

    def drop(self, q):
        with self.lock:
            self.clients = [c for c in self.clients if c[1] is not q]

    def broadcast(self, text, bucket=None):
        """bucket=None 表示发给所有人；给了桶名就只发给该桶的订阅者"""
        with self.lock:
            targets = [q for b, q in self.clients
                       if bucket is None or b == bucket]
        for q in targets:
            try:
                q.put_nowait(text)
            except queue.Full:
                pass


HUB = Hub()

# ---------------- 账号级状态桶 ----------------
# 每个账号一套独立的预警状态，互不干扰：甲收到的事件不会出现在乙的界面上。
#
# 桶分两种角色：
#   ""          服务端的「母本」桶。未登录页面看它，公开源也往它写一份。
#               新账号第一次登录时从它深拷贝一份现场数据，所以不会白屏。
#   账号名       该账号自己的界面状态。公开源（18 路里除 Jian 以外的）会被
#               分发进每一个账号桶；私源（Jian）只写自己账号的桶。
#
# 实现上用「线程绑定 + 代理」：STATE 是个按当前线程所属桶路由的代理对象。
# 这样原来 40 多处 STATE[...] 一行都不用改，也不会漏改某处导致两个账号串数据。
_TLS = threading.local()
_BUCKET_LOCK = threading.RLock()
BUCKETS = {}
OWN_TOKENS = {}          # 账号名 -> True：该账号自带 Jian 密钥，单独一个桶
START_TS = time.time()


def _blank_state():
    return {
        "ts": 0,
        "version": VERSION,
        "sources": [],
        "eew": {"JP": None, "CN": None, "TW": None},
        "catalogs": {"JP": [], "CN": [], "OT": [], "US": []},
        "events": [],
        "alerts": [],
        "obs": None,
        "tsunami": None,
        "lpgm": None,
        "sim": None,
        "primary": {},          # {"eew": {...}, "obs": {...}} 每 10 秒重算的「延迟最低源」
        "palert": None,         # 台湾 P-Alert 测站级实时 PGA
        "sim_speed": 1.0,       # 演练倍速（每个账号各自记，互不影响）
        "started": START_TS,
    }


# ---------------- 海啸报文历史（发布 / 升级 / 解除） ----------------
_TSU_HIST_PATH = os.path.join(DATA_DIR, "tsunami_history.json")
_TSU_HIST = []
_TSU_HIST_LOADED = False
_TSU_HIST_LOCK = threading.Lock()


def _tsu_hist_load():
    global _TSU_HIST, _TSU_HIST_LOADED
    if _TSU_HIST_LOADED:
        return
    _TSU_HIST_LOADED = True
    try:
        with open(_TSU_HIST_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, list):
            _TSU_HIST = d[:200]
        elif isinstance(d, dict) and isinstance(d.get("items"), list):
            _TSU_HIST = d["items"][:200]
    except (OSError, ValueError):
        _TSU_HIST = []


def _tsu_hist_save():
    try:
        os.makedirs(os.path.dirname(_TSU_HIST_PATH), exist_ok=True)
        tmp = _TSU_HIST_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_TSU_HIST[:200], f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, _TSU_HIST_PATH)
    except OSError:
        pass


def record_tsunami(t):
    """把每次海啸报文（含升级/解除）落盘，供历史面板回看；演练不记。"""
    if not isinstance(t, dict) or t.get("sim"):
        return
    tid = str(t.get("id") or "")
    its = t.get("issued_ts") or 0
    if not tid or not its:
        return
    key = tid + "|" + str(int(its)) + "|" + ("c" if t.get("cancelled") else "a")
    _tsu_hist_load()
    with _TSU_HIST_LOCK:
        for x in _TSU_HIST:
            if x.get("key") == key:
                return
        rec = {}
        for k in ("id", "issued_ts", "cancelled", "source", "raw_time", "headline",
                  "headline_zh", "text", "text_zh", "comment", "comment_zh", "valid_ts",
                  "official_url", "place", "mag", "lat", "lon", "depth", "areas"):
            if k in t:
                rec[k] = t.get(k)
        rec["key"] = key
        rec["saved_ts"] = time.time()
        _TSU_HIST.insert(0, rec)
        del _TSU_HIST[200:]
        _tsu_hist_save()


_DRILL_AREAS = [
    ("100", "北海道太平洋沿岸東部"), ("101", "北海道太平洋沿岸中部"),
    ("201", "青森県太平洋沿岸"), ("210", "岩手県"), ("220", "宮城県"),
]
_DRILL_LEVELS = {
    "forecast": ("Unknown", "<0.2m", 0.2, "津波予報（若干の海面変動）を発表しました。",
                 "已发布海啸预报（轻微海面变化）。", "若干の海面変動が予想されますが、被害の心配はありません。"),
    "watch": ("Watch", "1m", 1.0, "津波注意報を発表しました。", "已发布海啸注意报。",
              "津波注意報が発表されました。海岸や川の河口から離れてください。"),
    "warning": ("Warning", "3m", 3.0, "津波警報を発表しました。", "已发布海啸警报。",
                "津波警報が発表されました。直ちに高台へ避難してください。"),
    "major": ("MajorWarning", "10m", 10.0, "大津波警報を発表しました。", "已发布大海啸警报。",
              "大津波警報が発表されました。直ちに高台へ避難してください。"),
}


def _drill_tsunami(level):
    level = str(level or "forecast").lower()
    now = time.time()
    if level == "cancel":
        headline = "津波警報・注意報・予報を解除しました。"
        return {
            "id": "drill-cancel-" + str(int(now * 1000)), "issued_ts": now,
            "cancelled": True, "areas": [], "source": "気象庁（演练）",
            "raw_time": datetime.datetime.fromtimestamp(
                now, datetime.timezone(datetime.timedelta(hours=9))).isoformat(),
            "headline": headline, "headline_zh": "已解除海啸警报、注意报和预报。",
            "text": "※これは訓練です。", "text_zh": "※这是演练。",
            "comment": "", "comment_zh": "", "valid_ts": now + 6 * 3600,
            "official_url": "", "place": "海啸演练", "mag": 7.5,
            "lat": 38.0, "lon": 142.0, "depth": 20.0, "sim": True, "drill": level,
        }
    spec = _DRILL_LEVELS.get(level)
    if not spec:
        return None
    grade, htext, hval, headline, headline_zh, comment = spec
    areas = []
    for code, name in _DRILL_AREAS:
        areas.append({
            "grade": grade, "label": sources.TSU_GRADE.get(grade, "津波予報"),
            "code": code, "name": name, "name_zh": sources.zh_tsunami_text(name),
            "immediate": grade != "Unknown",
            "first": {"time": (datetime.datetime.fromtimestamp(
                now + 600, datetime.timezone(datetime.timedelta(hours=9))).isoformat()
                if grade != "Unknown" else ""),
                "cond": "ただちに津波が到達" if grade != "Unknown" else ""},
            "max": {"text": htext, "value": hval},
        })
    return {
        "id": "drill-" + level + "-" + str(int(now * 1000)),
        "issued_ts": now, "cancelled": False, "areas": areas,
        "source": "気象庁（演练）",
        "raw_time": datetime.datetime.fromtimestamp(
            now, datetime.timezone(datetime.timedelta(hours=9))).isoformat(),
        "headline": headline, "headline_zh": headline_zh,
        "text": "※これは訓練です。", "text_zh": "※这是演练。",
        "comment": comment, "comment_zh": sources.zh_tsunami_text(comment),
        "valid_ts": now + 6 * 3600, "official_url": "",
        "place": "海啸演练", "mag": 7.5, "lat": 38.0, "lon": 142.0,
        "depth": 20.0, "sim": True, "drill": level,
    }


def current_bucket():
    return getattr(_TLS, "bucket", "")


def enter(bucket):
    """把当前线程绑定到某个账号桶（同时同步给 sources，供 has_token 判断）"""
    _TLS.bucket = bucket or ""
    try:
        sources.set_profile(_TLS.bucket)
    except Exception:
        pass
    return _TLS.bucket


# 母本桶里属于「公开数据」的槽位：新账号继承这些，登录立刻能看到当前现场。
# 演练（sim）、账号自己的告警列表（alerts）不继承——那是某个人的操作痕迹。
_SEED_KEYS = ("eew", "catalogs", "events", "obs", "tsunami", "lpgm",
              "palert", "primary")


def _seed_from_master(st, master):
    """把母本桶的公开数据深拷贝进一个新桶（调用方需持有 _BUCKET_LOCK）。

    少了这一步，新账号登录后要等下一轮轮询（1~20 秒）才有内容，
    正在震的时候刚好登进来会看到一张空地图，像坏了一样。
    """
    for k in _SEED_KEYS:
        if k in master:
            try:
                st[k] = copy.deepcopy(master[k])
            except Exception:
                pass


def bucket_state(name=None):
    n = current_bucket() if name is None else (name or "")
    with _BUCKET_LOCK:
        st = BUCKETS.get(n)
        if st is None:
            st = BUCKETS[n] = _blank_state()
            if n and BUCKETS.get(""):
                _seed_from_master(st, BUCKETS[""])
        return st


def bucket_names():
    """所有「账号」桶，用于 SSE 推送与状态序列化。

    空名那个是服务端自己的母本桶（未登录、登录页、心跳线程初始态都用它），
    它不订阅推送——没有客户端挂在上面，序列化它纯属浪费。
    """
    with _BUCKET_LOCK:
        names = [n for n in BUCKETS if n]
    return names or [""]


def fanout_targets():
    """公开源要写哪些桶：母本桶 + 所有账号桶。

    这里曾经写成「只有一个账号桶就直接写当前线程的桶」，结果数据全落进
    母本桶（公开源线程从来没绑定过账号），账号那边 obs / palert / 震度速報
    全是空——测站不亮、速报不出，正是这个原因。分发目标必须显式列出来，
    不能靠「当前线程碰巧在哪个桶」。
    """
    with _BUCKET_LOCK:
        return [""] + [n for n in BUCKETS if n]


def bucket_of(user):
    """这个账号用哪个桶 —— 永远用自己的，一个账号一个桶。

    这里曾经允许「没有专属密钥就回落到共享桶」，结果是：甲在这台机器上
    填了密钥，退出、乙登录，乙用的是同一把——正是「换了号却延续上一个号
    的密钥」。现在密钥跟账号走，账号没配就是没有，宁可不显示 Jian 那一路，
    也不把别人的授权偷偷借给它。
    """
    return (user or {}).get("name") or ""


def migrate_lk_tokens():
    """把各账号 tokens.json 里遗留的 lk_ 换成 rt_（后台跑，不挡启动）。"""
    try:
        names = auth.usernames()
    except Exception:
        return 0
    n = 0
    for name in names:
        try:
            p = user_file(name, "tokens.json")
            if not os.path.exists(p):
                continue
            cur = _read_tokens(p)
            tok = str(cur.get("jian") or "").strip()
            if not tok.startswith("lk_"):
                continue
            rt, err = sources.jian_exchange(tok)
            if not rt:
                continue
            cur["jian"] = rt
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
            n += 1
        except Exception:
            continue
    if n:
        refresh_own_tokens()
    return n


def refresh_own_tokens():
    """重扫各账号的令牌文件，更新「谁有专属 Jian 密钥」的索引。

    启动时扫一次；账号保存/删除自己的令牌后再调一次，不用重启。
    """
    found = {}
    try:
        names = auth.usernames()
    except Exception:
        names = []
    for name in names:
        try:
            p = user_file(name, "tokens.json")
            if not os.path.exists(p):
                continue
            tok = _read_tokens(p).get("jian")
            if str(tok or "").strip():
                found[name] = True
        except Exception:
            continue
    with _BUCKET_LOCK:
        OWN_TOKENS.clear()
        OWN_TOKENS.update(found)
    return found


class _StateView:
    """STATE 的替身：读写都落到当前线程所属的桶"""

    def __getitem__(self, k):
        return bucket_state()[k]

    def __setitem__(self, k, v):
        bucket_state()[k] = v

    def __delitem__(self, k):
        del bucket_state()[k]

    def __contains__(self, k):
        return k in bucket_state()

    def get(self, k, d=None):
        return bucket_state().get(k, d)

    def setdefault(self, k, d=None):
        return bucket_state().setdefault(k, d)

    def update(self, *a, **kw):
        bucket_state().update(*a, **kw)

    def keys(self):
        return bucket_state().keys()

    def items(self):
        return bucket_state().items()

    def values(self):
        return bucket_state().values()

    def __repr__(self):
        return "<STATE bucket=%r>" % current_bucket()


STATE = _StateView()

SRC_RUNTIME = {}
LOGIN_FAILS = {}          # ip -> [失败时间]


def _rt_key(sid):
    """数据源运行时统计的键。Jian 是按账号各连一条的，状态必须分开记，
    否则甲那条流断了会把乙面板上的「在线」一起拉掉。"""
    if sid == "jian" and current_bucket():
        return "jian@" + current_bucket()
    return sid


SIM_PRESETS = {
    "JP": [("千葉県東方沖", 34.95, 140.55), ("宮城県沖", 38.35, 142.15),
           ("熊本県熊本地方", 32.75, 130.75), ("北海道胆振地方", 42.70, 141.90)],
    "CN": [("四川雅安芦山", 30.25, 102.95), ("云南大理漾濞", 25.65, 99.95),
           ("甘肃陇南", 33.40, 104.90), ("青海玉树", 33.10, 96.80)],
    # 台湾：猜震源游戏限定 JP/TW；演练台站走 P-Alert（见 _sim_field）。
    "TW": [("花蓮縣附近", 24.10, 121.65), ("台東縣附近", 22.85, 121.15),
           ("宜蘭縣附近", 24.70, 121.80), ("高雄市附近", 22.85, 120.45),
           ("台南市附近", 23.15, 120.35)],
}

# 猜震源游戏只开日本 / 台湾（用户要求）：台湾用 P-Alert 台网 + 震度体系。
GAME_COUNTRIES = ("JP", "TW")


def _norm_game_country(v):
    """游戏区域归一：只认 JP/TW，其余一律 JP。"""
    return "TW" if str(v or "").upper() == "TW" else "JP"

# ---------------- 地名反查 ----------------
# 演练时用户可以在地图上点任意位置当震中。以前这里图省事，从 SIM_PRESETS 里
# random.choice 一个地名贴上去——点在北海道近海却报「熊本県熊本地方」，
# 这就是「地名乱取」。现在按经纬度找最近的市町村/都道府县，自己拼地名。
_PLACES = None
_PLACES_LOCK = threading.Lock()


def _jp_places():
    """扁平化 [(都道府县, 市町村, lat, lon), ...]，只加载一次"""
    global _PLACES
    if _PLACES is not None:
        return _PLACES
    with _PLACES_LOCK:
        if _PLACES is not None:
            return _PLACES
        arr = []
        try:
            p = _data_file("jp_places.json")
            with open(p, encoding="utf-8") as f:
                raw = json.load(f)
            for pref, towns in (raw.get("prefs") or {}).items():
                for t in towns:
                    try:
                        arr.append((pref, str(t[0]), float(t[1]), float(t[2])))
                    except (TypeError, ValueError, IndexError):
                        continue
        except Exception:
            traceback.print_exc()
        _PLACES = arr
        return _PLACES


_COAST = None
_COAST_LOCK = threading.Lock()


_PALERT_TBL = {}


def _palert_stations():
    """P-Alert 测站表（tools/gen_palert.py 生成，786 站，50KB 左右）。

    实时 PGA 只给「站号 → gal」，要画到地图上还得有经纬度。表基本不变，
    加载一次缓存住，别每帧去读盘。
    """
    if _PALERT_TBL.get("stations") is not None:
        return _PALERT_TBL
    try:
        with open(_data_file("palert_stations.json"), encoding="utf-8") as f:
            d = json.load(f)
        _PALERT_TBL.update({
            "version": d.get("version"),
            "ts": d.get("ts"),
            "stations": d.get("stations") or [],
        })
    except Exception:
        _PALERT_TBL.update({"stations": []})
    return _PALERT_TBL


def _coast_places():
    """沿海市町村表 {prefs: {県: [[市町村, lat, lon, 岸lon, 岸lat], ...]}}

    由 tools/gen_coast_places.py 离线生成（用 ne10 陆地数据判定「这个市町村到底
    临不临海」）。海啸预报按这些地名逐一判定，而不是拿 5 个大城市代表整条海岸。
    """
    global _COAST
    if _COAST is not None:
        return _COAST
    with _COAST_LOCK:
        if _COAST is not None:
            return _COAST
        prefs = {}
        try:
            p = _data_file("coast_places.json")
            with open(p, encoding="utf-8") as f:
                prefs = (json.load(f) or {}).get("prefs") or {}
        except Exception:
            traceback.print_exc()
        _COAST = {"prefs": prefs, "n": sum(len(v) for v in prefs.values())}
        return _COAST


def jp_nearest_place(lat, lon):
    """返回 (都道府县, 市町村, 距离km)；找不到返回 None"""
    arr = _jp_places()
    if not arr:
        return None
    best = None
    bd = 1e18
    kx = 111.0 * math.cos(math.radians(max(-80.0, min(80.0, lat))))
    for pref, name, plat, plon in arr:
        dx = (plon - lon) * kx
        dy = (plat - lat) * 111.0
        d = dx * dx + dy * dy
        if d < bd:
            bd = d
            best = (pref, name)
    if not best:
        return None
    return best[0], best[1], math.sqrt(bd)


def place_of(lat, lon, country="JP"):
    """按坐标生成地名（只用于演练，真实事件一律用气象厅/台网电文里的地名）"""
    if country != "JP":
        ns = "北纬" if lat >= 0 else "南纬"
        ew = "东经" if lon >= 0 else "西经"
        return "%s%.1f° %s%.1f° 附近" % (ns, abs(lat), ew, abs(lon))
    r = jp_nearest_place(lat, lon)
    if not r:
        return "不明"
    pref, town, d = r
    if d <= 20.0:
        return pref + town + "付近"
    if d <= 60.0:
        return pref + "中部"
    if d <= 120.0:
        return pref + "沖"
    if d <= 300.0:
        return pref + "遠海"
    # 离日本本土太远（比如把日本选成国家却点在中国/太平洋深处），别硬套县名
    return "北纬%.1f° 东经%.1f° 附近" % (abs(lat), abs(lon))


def pgv_surface(mag, depth, r):
    """地表 PGV（cm/s）。旧気象庁式算的是 Vs600 工学基盘上的 PGV600，
    直接当代入计测震度式会整体低约一档——熊本 M7.3 震中实测震度7、
    3.11 宮城海岸实测 6強，原式都只给 5強。这里补两件事：
      ① 场地放大 1.5 倍（基盘→地表）；
      ② 大震级长周期项：M>6.5 起强震动区明显外扩，M7.3 封顶。
    前端 app.js 的 pgv() 是同一个公式，两端必须保持一致。"""
    rr = max(r, 3.0)
    ml = 10 ** (0.35 * min(max(mag - 6.5, 0.0), 0.8))
    return 1.5 * ml * 10 ** (0.58 * mag + 0.0038 * depth - 1.29 - math.log10(rr) - 0.002 * rr)


def sim_pgv(mag, depth):
    return pgv_surface(mag, depth, depth)


def sim_intensity(mag, depth, country):
    p = sim_pgv(mag, depth)
    if country == "JP":
        v = 2.68 + 1.72 * math.log10(max(p, 0.01))
        if v < 0.5: return "0"
        if v < 1.5: return "1"
        if v < 2.5: return "2"
        if v < 3.5: return "3"
        if v < 4.5: return "4"
        if v < 5.0: return "5弱"
        if v < 5.5: return "5強"
        if v < 6.0: return "6弱"
        if v < 6.5: return "6強"
        return "7"
    du = 6 + math.log2(max(p / 100.0, 1e-5) / 0.06)
    return str(round(max(1, min(12, du)), 1))


def station_intensity(mag, depth, lat, lon, country):
    """事件的最大震度 = 所有台站里最高的那一档。

    以前这里直接拿「深度」当震中距代进衰减式，算出来的值比地图上任何一个
    台站都高一整档——于是语音念「震度5弱」，地图上最亮的台站却只到震度4，
    听起来就是"念了但颜色没变"。改成遍历台站取最大，语音、区块、台站三处
    永远同一个数。
    """
    if lat is None or lon is None:
        return sim_intensity(mag, depth, country)
    if country == "TW":
        stations = [{"lat": s["y"], "lon": s["x"]} for s in _palert_stations()["stations"]]
    else:
        stations = [s for s in station_data.STATIONS if s.get("country") == country]
    best = -99.0
    for st in stations:
        epi = station_data.distance_km(lat, lon, st["lat"], st["lon"])
        r = max(math.hypot(epi, depth), 3.0)
        p = pgv_surface(mag, depth, r)
        v = (2.68 + 1.72 * math.log10(max(p, 0.01))) if country in ("JP", "TW") \
            else (6 + math.log2(max(p / 100.0, 1e-5) / 0.06))
        if v > best:
            best = v
    if country in ("JP", "TW"):
        return shindo_label(best)
    return str(round(max(1, min(12, best)), 1))


def shindo_label(v):
    if v < 0.5: return "0"
    if v < 1.5: return "1"
    if v < 2.5: return "2"
    if v < 3.5: return "3"
    if v < 4.5: return "4"
    if v < 5.0: return "5弱"
    if v < 5.5: return "5強"
    if v < 6.0: return "6弱"
    if v < 6.5: return "6強"
    return "7"


def sim_pref_intensity(mag, depth, lat, lon):
    """演练用：按台站代表点算每个都道府县的最大预想震度"""
    out = {}
    if lat is None or lon is None:
        return out
    for st in station_data.STATIONS:
        if st.get("country") != "JP":
            continue
        epi = station_data.distance_km(lat, lon, st["lat"], st["lon"])
        r = max(math.hypot(epi, depth), 3.0)
        p = pgv_surface(mag, depth, r)
        v = 2.68 + 1.72 * math.log10(max(p, 0.01))
        lab = shindo_label(v)
        pref = st.get("region") or ""
        cur = out.get(pref)
        if cur is None or v > cur["value"]:
            out[pref] = {"label": lab, "value": round(v, 2), "area": st["name"]}
    return {k: {"label": v["label"], "value": v["value"], "area": v["area"]}
            for k, v in out.items() if v["value"] >= 0.5}


def sim_scale_of(v):
    """计测震度 → JMA scale 数值（10=1, 20=2 ... 70=7），与 sources.SCALE_LABEL 对应"""
    if v < 0.5: return 0
    if v < 1.5: return 10
    if v < 2.5: return 20
    if v < 3.5: return 30
    if v < 4.5: return 40
    if v < 5.0: return 45
    if v < 5.5: return 50
    if v < 6.0: return 55
    if v < 6.5: return 60
    return 70


def sim_obs_report(ev, mag, depth, lat, lon):
    """演练「震度速報」：照气象厅震度速報的电文样式出一条报文。

    震度速報只讲两件事——「最大震度」和「震度○以上を観測した地域」。
    它不是把每个观测点铺到地图上（那是「各地の震度に関する情報」）。
    以前演练把全日本 1700 多个台站逐个算成震度、当成实测点写进
    STATE["obs"]，图上糊成一片亮斑，既不对也不像电文。现在演练只给
    按县聚合的「地域」级速报：地图上是都道府县色块，右侧是一张
    电文卡。真实电文（带 points）来了照旧走同一条路铺实测点。
    """
    if lat is None or lon is None:
        return None
    pref = {}
    n_pts = 0
    n3 = 0
    for st in station_data.STATIONS:
        if st.get("country") != "JP":
            continue
        epi = station_data.distance_km(lat, lon, st["lat"], st["lon"])
        r = max(math.hypot(epi, depth), 3.0)
        p = pgv_surface(mag, depth, r)
        v = 2.68 + 1.72 * math.log10(max(p, 0.01))
        sc = sim_scale_of(v)
        if sc < 10:                       # 震度 0（没摇）不计数
            continue
        region = (st.get("region") or "").strip()
        if not region or region == "-":    # 表里有 6 个台站地区字段是占位符
            continue
        n_pts += 1
        if sc >= 30:                      # 震度速報只报「震度3以上」的地域
            n3 += 1
        cell = pref.get(region)
        if cell is None:
            pref[region] = {"scale": sc, "label": sources.SCALE_LABEL.get(sc, "?"), "n": 1}
        else:
            cell["n"] += 1
            if sc > cell["scale"]:
                cell["scale"] = sc
                cell["label"] = sources.SCALE_LABEL.get(sc, "?")
    if not pref:
        return None

    max_scale = max(c["scale"] for c in pref.values())
    # 电文口径：从最大震度那一档往下，每档列一次「震度○以上を観測した地域」，
    # 震度 3 未満（震度速報不报震度 1/2）不列。
    groups = []
    for sc in sorted({c["scale"] for c in pref.values() if c["scale"] >= 30}, reverse=True):
        names = sorted([k for k, c in pref.items() if c["scale"] >= sc],
                       key=lambda k: (-pref[k]["scale"], k))
        groups.append({"scale": sc, "label": sources.SCALE_LABEL.get(sc, "?"), "prefs": names})

    jst = datetime.timezone(datetime.timedelta(hours=9))
    now_dt = datetime.datetime.now(jst)
    org = datetime.datetime.fromtimestamp(ev.get("origin_ts") or time.time(), jst)
    issue_str = "%d年%d月%d日%02d時%02d分 気象庁発表" % (
        now_dt.year, now_dt.month, now_dt.day, now_dt.hour, now_dt.minute)
    quake_str = "%d日%02d時%02d分頃の地震" % (org.day, org.hour, org.minute)

    return {
        "kind": "obs",
        "report_type": "震度速報",
        "issue_no": 1,
        "issue_str": issue_str,
        "quake_str": quake_str,
        "source": "jma_obs",
        "source_name": "気象庁 震度速報（演練）",
        "origin_ts": ev.get("origin_ts") or time.time(),
        "report_ts": time.time(),
        "place": ev.get("place") or "不明",
        "lat": lat, "lon": lon, "depth": depth, "mag": mag,
        "max_scale": max_scale,
        "max_label": sources.SCALE_LABEL.get(max_scale, "?"),
        "point_count": n3,                # 震度3以上的观测点数（只作参考，不铺图）
        "pref": pref,                     # 都道府县 → 最大震度（地图色块用这个）
        "regions": groups,                # 电文里的「震度○以上を観測した地域」
        "points": [],                     # 演练没有真实观测点，绝不冒充实测
        "scales": dict(sources.SCALE_LABEL),
        "sim": True,
        "estimated": True,
    }


# ---------------- 演练模型（台站驱动） ----------------
# 老版本是「按时间表把震级一格一格往上抬」：第 1 报 M6.2、第 2 报 M6.4……，
# 位置、深度、预想震度全程不动。真实的 EEW 不长这样：台站先摇，系统拿「已经
# 报到摇了」的台站去反演，报得越多解越准，中间还会跳位置、跳深度。
# 这里照同一套逻辑重写：
#   ① 用真实震源算出每个台站「摇到什么程度」「P/S 波什么时候到」；
#   ② 只有 P 波到了、且震度 >= 0.5 的台站才算「报了」（没感觉的不报）；
#   ③ 每一报都只用「此刻已经报了的台站」反演：拿 S-P 走时差做网格搜索，
#      震源位置和深度都是解出来的，不是抄真值——所以前几报会偏、会跳，
#      台站越多越收敛；
#   ④ 终报 = S 波扫过有感范围（虚拟时间有上限，不然一场演练要看几分钟）；
#   ⑤ 震度速報在终报之后再等一会儿才发，绝不在还在摇的时候冒出来。
# 演练倍速按账号存（STATE["sim_speed"]）：甲调成 3× 不该把乙的演练也加速。
# 走时以 AK135 表为准（ttable.py）；这两个常数只在表不可用时兜底
SIM_S_KMPS = 4.2
SIM_P_KMPS = 6.0
SIM_MIN_ST = 3            # 至少 3 个台站报了才开始估算（= 第一报）
SIM_PREROLL = 8.0         # 点下演练时，地震其实已经发生 8 秒（波已经在路上）
# 演练「不设上限」：报数由有感范围决定，震级越大、范围越广，报得越多；
# 终报 = S 波真正扫完有感范围（可能好几分钟，3× 倍速下也就一两分钟）。
# 只保留一个物理上限：S 波表最多查到 2000km（JMA2001）/ 125°（AK135）。
SIM_REPORT_STEP = 8.0     # 每隔多少虚拟秒一报
SIM_MIN_REPORTS = 6       # 再小的地震也至少 6 报，别一闪就完
SIM_OBS_LAG = 120.0       # 终报之后再过这么久才发震度速報（真实链路约 2 分钟：摇完
                          # 还要汇总各观测点的计测震度，气象厅才发这封电文）
SIM_DETECT_MAX = 0        # 0 = 不限，已报台站全部下发（前端本来就是按点画）
SIM_FIT_ST = 40           # 反演只用摇得最强的这些台站（够用且快）

# ---- 猜震源游戏 ----
# 真值只存在服务端，绝不随事件下发给前端（前端只能看到测站反应）。
# 每条记录：uid -> {"truth": {...}, "answer": {...或None}, "ts": 时间}
GAME = {}
GAME_LOCK = threading.RLock()


def _sim_value(country, mag, depth, r):
    """某个斜距 r 上的震度值（JP/TW=计测震度，CN=中国烈度）"""
    p = pgv_surface(mag, depth, r)
    if country in ("JP", "TW"):
        return 2.68 + 1.72 * math.log10(max(p, 0.01))
    return 6 + math.log2(max(p / 100.0, 1e-5) / 0.06)


def _sim_model(country):
    """日本用 JMA2001，台湾/其它用 AK135。"""
    return "jma2001" if country == "JP" else "ak135"


def _sim_tt(epi, depth, model="ak135"):
    """台站到震中的 P/S 走时（官方表）。表不可用时退回常数速度。"""
    tp = ttable.time_km("P", epi, depth, model)
    ts = ttable.time_km("S", epi, depth, model)
    if tp is None or ts is None:
        r = max(math.hypot(epi, depth), 3.0)
        return r / SIM_P_KMPS, r / SIM_S_KMPS
    return tp, ts


def _sim_field(country, lat, lon, depth, mag, game=False):
    """真实场：每个台站摇到什么程度、P/S 波什么时候到（按 P 波到达升序）

    阈值取「有感」：JP 计测震度 0.5（绿框那一档），CN 烈度 1.5。
    没到阈值的不进列表——现实里那些台站也不会报「摇了」。
    猜震源游戏：台湾/日本都把阈值压低，让更多台站报「摇了」——
    玩家只有测站反应这一条线索，报到站太密反而不够判断，太稀又没得猜。
    """
    out = []
    if lat is None or lon is None:
        return out, 1.0
    thr = 0.5 if country in ("JP", "TW") else 1.5
    if game:
        # 游戏专用：比正式演练(0.5)低一档，报到站明显变多又不至于全台网糊成一片
        # 0.2 会让 786 个 P-Alert 站几乎全亮(=785)，失去「谁先晃」的推理空间；
        # 0.35 实测约 200~400 站，密度够判断、又留得下梯度。
        thr = 0.35
    model = _sim_model(country)
    # 猜震源游戏的台湾用 P-Alert 台网（主台网表里没有 TW 站）。
    # P-Alert 字段：x=经度, y=纬度, n=名称, a=地区；震度体系与 JP 一致。
    if country == "TW":
        stations = [{"lat": s["y"], "lon": s["x"], "region": s.get("a", ""),
                     "name": s.get("n", "")} for s in _palert_stations()["stations"]]
    else:
        stations = [s for s in station_data.STATIONS if s.get("country") == country]
    for st in stations:
        epi = station_data.distance_km(lat, lon, st["lat"], st["lon"])
        r = max(math.hypot(epi, depth), 3.0)
        v = _sim_value(country, mag, depth, r)
        if v < thr:
            continue
        tp, ts = _sim_tt(epi, depth, model)
        out.append({"lat": st["lat"], "lon": st["lon"], "v": round(v, 2),
                    "epi": epi, "tp": tp, "ts": ts, "dt": ts - tp,
                    "region": st.get("region") or "", "name": st.get("name") or ""})
    out.sort(key=lambda a: a["tp"])
    if not out:
        # 震中选在了离任何台站都很远的地方（比如海里点了个 CN 演练）：
        # 降低阈值再试一轮，还是没有就按「最近的 12 个台站、至少有点微动」兜底，
        # 不然演练会卡在「台站检测中」永远等不到第一报。
        for st in stations:
            epi = station_data.distance_km(lat, lon, st["lat"], st["lon"])
            r = max(math.hypot(epi, depth), 3.0)
            v = max(_sim_value(country, mag, depth, r),
                    0.2 if country in ("JP", "TW") else 0.8)
            tp, ts = _sim_tt(epi, depth, model)
            out.append({"lat": st["lat"], "lon": st["lon"], "v": round(v, 2),
                        "epi": epi, "tp": tp, "ts": ts, "dt": ts - tp,
                        "region": st.get("region") or "", "name": st.get("name") or ""})
        out.sort(key=lambda a: a["epi"])
        for s in out[:12]:
            s["v"] = max(s["v"], 0.5)
        out = out[:12]
        # 到得太晚的把走时整体压缩到「最近台站 13 秒内到」，不然演练要干等几分钟
        f = 13.0 / max(1.0, out[2]["tp"]) if len(out) > 2 else 1.0
        for s in out:
            s["tp"] *= f
            s["ts"] *= f
            s["dt"] *= f
        out.sort(key=lambda a: a["tp"])
        return out, f
    return out, 1.0


def _sim_felt_km(country, mag, depth, level):
    """震度 >= level 的地表半径（km）：二分反解衰减式"""
    lo, hi = 3.0, 3000.0
    for _ in range(40):
        mid = (lo + hi) / 2.0
        if _sim_value(country, mag, depth, math.hypot(mid, depth)) >= level:
            lo = mid
        else:
            hi = mid
    return lo


def _sim_locate(seen, country, rng, model="ak135"):
    """只用已报台站的 S-P 走时差反演震源（位置 + 深度）

    走时差是「每站自己量自己」的量，跟发震时刻无关，所以能压住深度——
    只用 S 波到时的话深度和发震时刻会互相抵消，解出来永远是 10km。
    早期台站少、方位又挤在一边，解会明显偏（这正是 EEW 前几报的样子）；
    台站铺开之后很快收敛。
    """
    use = sorted(seen, key=lambda s: -s["v"])[:SIM_FIT_ST]
    n = max(1, len(use))
    w = [max(0.3, s["v"]) ** 2 for s in use]
    ws = sum(w) or 1.0
    clat = sum(s["lat"] * wi for s, wi in zip(use, w)) / ws
    clon = sum(s["lon"] * wi for s, wi in zip(use, w)) / ws
    # 读数误差：3 个站的时候一秒多（走时读数本来就糙），几十个站之后只剩几十毫秒
    sig = 1.4 * math.exp(-n / 12.0) + 0.05
    obs = [(s["lat"], s["lon"], s["dt"] + rng.gauss(0, sig)) for s in use]

    def score(la, lo, dep):
        # 预测的 S-P 差直接查 AK135 表（与台站「报到」用的同一张表）
        tot = 0.0
        for a, b, t in obs:
            dist_km = station_data.distance_km(la, lo, a, b)
            dt_pred = ttable.dt_km(dist_km, dep, model)
            if dt_pred is None:
                dt_pred = math.hypot(dist_km, dep) * (
                    1.0 / SIM_S_KMPS - 1.0 / SIM_P_KMPS)
            d = dt_pred - t
            tot += d * d
        return tot / n

    best = (1e18, clat, clon, 30.0)
    for dep in (5, 10, 20, 30, 40, 60, 80, 100, 130, 170):
        for dlat in range(-6, 7):
            for dlon in range(-6, 7):
                la = clat + dlat * 25.0 / 111.0
                lo = clon + dlon * 25.0 / (111.0 * max(0.25, math.cos(math.radians(clat))))
                s = score(la, lo, dep)
                if s < best[0]:
                    best = (s, la, lo, float(dep))
    _, bl, bg, bd = best
    for dep in (max(5.0, bd - 10), bd, bd + 10):
        for dlat in range(-4, 5):
            for dlon in range(-4, 5):
                la = bl + dlat * 5.0 / 111.0
                lo = bg + dlon * 5.0 / (111.0 * max(0.25, math.cos(math.radians(bl))))
                s = score(la, lo, dep)
                if s < best[0]:
                    best = (s, la, lo, dep)
    # 解本身还有一层「模型误差」：每报重算都会漂几公里，台站越多漂得越少。
    # 没有这一层，后几报会像复制粘贴一样一动不动，看着反而不像估算。
    drift = 9.0 * math.exp(-n / 45.0) + 2.2
    ang = rng.uniform(0, 2 * math.pi)
    la = best[1] + math.cos(ang) * drift / 111.0
    lo = best[2] + math.sin(ang) * drift / (111.0 * max(0.25, math.cos(math.radians(best[1]))))
    return {"lat": round(la, 3), "lon": round(lo, 3),
            "depth": int(round(best[3])), "n": len(seen),
            "rms": round(math.sqrt(max(0.0, best[0])), 2)}


def _sim_mag(seen, est, true_mag):
    """震级：近场台站先到、震源尺度还没展开，早期系统性偏小

    不做强度反演（近场早就饱和了，反演出来只会更大），就按「台站越多越准」
    收敛；这是 EEW 里最常见的一条：M 从 5.x 一路修到 7.x。
    """
    n = max(1, len(seen))
    return max(2.0, round(true_mag - 2.2 * math.exp(-n / 8.0), 1))


def sim_sequence(uid, true, country, place):
    """按台站反应推进的演练时间轴（虚拟秒，倍速随时可改）

    true = {lat, lon, depth, mag}：只有服务端知道的地震「真值」。
    每次发布出去的都不是真值，而是「此刻已报台站能反演出来的那个解」。
    """
    lat, lon = true["lat"], true["lon"]
    depth, base_mag = true["depth"], true["mag"]
    is_game = str(uid).startswith("GAME-")     # 猜震源游戏：报到站要更密
    field, tt_scale = _sim_field(country, lat, lon, depth, base_mag, game=is_game)
    model = _sim_model(country)
    rng = random.Random(uid + "-est")

    # 真值算一次就够：震度是「摇出来的」，不该跟着估算震源漂。
    # 卡片上的震级/深度/位置写估算值，但最大震度和各县预想震度必须用这套——
    # 否则估算偏 100km 时，地图上亮着的台站和卡片报的震度会互相打架。
    max_int_true = station_intensity(base_mag, depth, lat, lon, country)
    pref_true = sim_pref_intensity(base_mag, depth, lat, lon) if country == "JP" else {}

    # tt_scale：兜底场景（震中在远海、附近没台站）会把整条走时曲线压缩，
    # 前端按同一比例缩放虚拟时间，圈和台站亮起仍然严丝合缝。

    # 时间轴：第一报 = 第 3 个台站的 P 波到了（+0.8s 处理时间）；
    # 终报 = S 波扫完有感范围。虚拟 0 秒 = 用户点下按钮的那一刻，
    # 而地震已经发生过 SIM_PREROLL 秒了（波在路上），所以都要减去它。
    pref = SIM_PREROLL
    if len(field) >= SIM_MIN_ST:
        t_first = max(0.6, field[SIM_MIN_ST - 1]["tp"] + 0.8 - pref)
    else:
        t_first = 4.0
    felt = _sim_felt_km(country, base_mag, depth,
                        1.0 if country in ("JP", "TW") else 1.5)
    ts_felt = ttable.time_km("S", felt, depth, model)
    if ts_felt is None:
        ts_felt = felt / SIM_S_KMPS
    # 虚拟时刻 τ 对应的真实走时是 τ / tt_scale（压缩过就回到真实时间轴查表）
    t_end = max(t_first + 26.0, ts_felt * tt_scale - pref)   # 不再封顶
    _wave = ttable.dist_km("S", (t_end + pref) / max(1e-6, tt_scale), depth, model)
    wave_km = min(felt, _wave if _wave is not None else felt)

    # 报数跟着时长走：普通演练每 ~8 虚拟秒一报（速報节奏），不设上限。
    # 猜震源游戏改成 0.5 虚拟秒一报：站跟着波前连续亮，玩家才能按
    # 「谁先晃、晃多猛」精确收敛震中——报数一稀就只能跳着猜。
    span = max(1.0, t_end - t_first)
    n_rep = max(SIM_MIN_REPORTS, int(math.ceil(span / (0.5 if is_game else SIM_REPORT_STEP))) + 1)
    times = [t_first + (t_end - t_first) * k / (n_rep - 1) for k in range(n_rep)]

    i, obs_done, vt = 0, False, 0.0
    last = time.time()
    while True:
        now = time.time()
        sp = STATE.get("sim_speed") or 1.0
        vt += (now - last) * sp
        last = now

        with LOCK:
            cur = STATE.get("sim")
            alive = bool(cur and cur.get("uid") == uid)
        if not alive:
            return

        if i < n_rep and vt >= times[i]:
            t_rep = times[i] + pref          # 换算回「发震后第几秒」
            seen = [s for s in field if s["tp"] <= t_rep]
            if len(seen) < SIM_MIN_ST:
                time.sleep(0.08)
                continue
            est = _sim_locate(seen, country, rng, model)
            mag_e = _sim_mag(seen, est, base_mag)
            i += 1
            with LOCK:
                cur = STATE.get("sim")
                if not cur or cur.get("uid") != uid:
                    return
                ev = dict(cur)
                ev.pop("pending", None)
                ev.update({
                    "lat": est["lat"], "lon": est["lon"],
                    "depth": est["depth"], "mag": mag_e,
                    "serial": i,
                    "report_ts": time.time(),
                    "sim_t": round(t_rep, 2),      # 该报的虚拟时刻（发震后秒数）
                    "speed": sp,
                    # 震度（以及下面的各县预想）一律用真值：摇出来的东西不能被
                    # 估算震源带偏，否则「台站明明在晃、卡片却报没震度」。
                    "max_intensity": max_int_true,
                    "final": i >= n_rep,
                    "sim_wave_km": round(wave_km, 1),
                    "sim_seen": len(seen),
                    "sim_rms": est["rms"],
                    # 真震源 / 真实波速：只给「波前 + 台站震度场」用，卡片不显示。
                    # 波前要按真实的 P/S 传播才和台站亮起的时刻对得上；
                    # 靶标和文字仍用上面那套估算值（正确震源是要藏起来的）。
                    # 猜震源游戏：真值只留服务端评分，绝不下发——下发 None，
                    # 前端 srcOf() 见 falsy 就退回估算解，波前/热力场即使被误画
                    # 也不会暴露真值（空对象 {} 是 truthy，会让坐标变 undefined，故用 None）。
                    "sim_true": (None if cur.get("isGame") else
                                 {"lat": lat, "lon": lon, "depth": depth,
                                  "mag": round(base_mag, 1)}),
                    "sim_tt_scale": round(tt_scale, 4),
                    # 这一报「已经报到的台站」：图上一个个亮起来的就是它们
                    "sim_det": [[s["lat"], s["lon"], s["v"]]
                                for s in (seen if not SIM_DETECT_MAX else seen[:SIM_DETECT_MAX])],
                })
                # 演练的震源也走同一套融合流程：两路独立估计——
                #   ① S-P 走时差反演（准，但台站方位偏时容易偏）
                #   ② 震度场加权质心（糙，但方位覆盖好时很稳）
                # 两路一致就收敛，不一致时 spread 会如实变大，这正是「整合」的意义。
                try:
                    used_n = min(len(seen), SIM_FIT_ST)
                    cand = {
                        "lat": est["lat"], "lon": est["lon"],
                        "depth": est["depth"], "mag": mag_e,
                        "origin_ts": cur.get("origin_ts", 0), "sim_seen": used_n,
                    }
                    wsum = sum(max(0.5, s0["v"]) ** 2 for s0 in seen) or 1.0
                    clat = sum(s0["lat"] * max(0.5, s0["v"]) ** 2 for s0 in seen) / wsum
                    clon = sum(s0["lon"] * max(0.5, s0["v"]) ** 2 for s0 in seen) / wsum
                    cand2 = dict(cand, lat=round(clat, 3), lon=round(clon, 3))
                    ev["origin_fused"] = origin_fusion.fuse([
                        origin_fusion.candidate(cand, "stations"),
                        origin_fusion.candidate(cand2, "centroid", weight=0.40),
                    ])
                except Exception:
                    traceback.print_exc()
                if country == "JP":
                    ev["pref_intensity"] = pref_true
                STATE["sim"] = ev
                # 演练**不占** eew 槽位。
                # 以前这里写 STATE["eew"][country] = ev，等于把「该国的真实地震」
                # 换成演练：真实电文一到又反过来把演练顶掉，两者互相踩。
                # 现在演练只活在 STATE["sim"] 里，由 build_state 单独挂进 eew_list。
                STATE["alerts"].insert(0, {
                    "key": "%s#%d" % (uid, i), "uid": uid, "country": country,
                    "place": ev.get("place"), "mag": ev["mag"], "depth": ev["depth"],
                    "max_intensity": ev["max_intensity"], "serial": i,
                    "origin_ts": ev["origin_ts"], "report_ts": ev["report_ts"],
                    "warn": True, "cancel": False, "training": True,
                    "received": time.time(),
                })
                del STATE["alerts"][60:]
            publish()
            continue

        # 震度速報：真实链路也是「EEW 终报 → 摇完 → 气象厅发震度速報」。
        # 这里等终报之后再 SIM_OBS_LAG 虚拟秒（S 波这时已经扫完有感范围）才发。
        if i >= n_rep and not obs_done and vt >= t_end + SIM_OBS_LAG:
            obs = None
            with LOCK:
                cur = STATE.get("sim")
                if cur and cur.get("uid") == uid and cur.get("country") == "JP":
                    obs = sim_obs_report(cur, base_mag, depth, lat, lon)
                    if obs:
                        STATE["obs"] = obs
            obs_done = True
            if obs:
                publish()
            continue

        if i >= n_rep and obs_done and vt >= t_end + SIM_OBS_LAG + 40:
            return
        time.sleep(0.08)


def load_custom(user=None, legacy=False):
    path = user_file(user, "custom_stations.json") if user else CUSTOM_STATIONS
    if user and not os.path.exists(path) and legacy:
        path = CUSTOM_STATIONS            # 旧版全局文件只给管理员兜底
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_custom(items, user=None):
    path = user_file(user, "custom_stations.json") if user else CUSTOM_STATIONS
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)


def all_stations(user=None, legacy=False):
    return station_data.STATIONS + load_custom(user, legacy)


def poll_once(src):
    """拉一次数据源，成功返回 payload，失败抛异常"""
    if src.get("fetch") == "sokuho":
        return sources.sokuho_fetch()
    if src.get("fetch") == "earlyest":
        return sources.earlyest_fetch()
    if src.get("fetch") == "shakealert":
        return sources.shakealert_fetch()
    if src.get("fetch") in ("cap_cea", "cap_jma", "cap_cwa"):
        # CapQuake 三路中继：免令牌，字段各异，归一化在 sources 里做
        return sources.capq_fetch(src["fetch"].replace("cap_", "") +
                                  ("_eew" if src["fetch"] != "cap_cea" else ""))
    if src.get("fetch") == "lpgm":
        # 气象厅长周期：HTML 列表 + Shift_JIS CSV，不能走 JSON 通道
        return sources.lpgm_fetch()
    if src.get("fetch") == "tsunami":
        # 气象厅津波予報：直读官方 bosai JSON（P2PQuake 中继已停更）
        return sources.tsunami_fetch()
    if src.get("post") == "palert":
        # GraphQL POST，不走 session_json（那条路是 GET + 系统代理）
        return sources.palert_realtime(0)
    tmo = {"eew": 8, "catalog": 25, "obs": 30}.get(src["kind"], 12)
    return sources.session_json(src["url"], timeout=tmo)


# ---------------- 每个数据源的开关 ----------------
# 存「关掉的那些 id」，默认全开。关掉的源线程不退出、只是不抓数据，
# 重新打开立刻恢复（不用重启）。
_SRC_OFF = set()
_SRC_OFF_PATH = os.path.join(DATA_DIR, "source_off.json")


def _src_off_load():
    global _SRC_OFF
    try:
        with open(_SRC_OFF_PATH, encoding="utf-8") as f:
            d = json.load(f)
        _SRC_OFF = set(str(x) for x in (d.get("off") or []))
    except (OSError, ValueError):
        _SRC_OFF = set()


def src_enabled(sid):
    return str(sid) not in _SRC_OFF


def set_src_enabled(sid, on):
    sid = str(sid)
    if on:
        _SRC_OFF.discard(sid)
    else:
        _SRC_OFF.add(sid)
    try:
        tmp = _SRC_OFF_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"off": sorted(_SRC_OFF)}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _SRC_OFF_PATH)
    except OSError:
        pass
    return src_enabled(sid)


def source_loop(src):
    rt = SRC_RUNTIME[src["id"]]
    last_payload = None
    errors = 0
    while True:
        if not src_enabled(src["id"]):
            last_payload = None
            rt.update({"ok": None, "err": None, "has_data": False, "off": True})
            time.sleep(max(2, src["poll"]))
            continue
        rt.pop("off", None)
        # 令牌可以在运行中被清掉（管理员改了机器级令牌）：静默待命，别一直刷报错。
        # 线程不退出，下次填回来立刻恢复，不用重启。
        if src.get("need_token") and not sources.has_token(src):
            last_payload = None
            rt.update({"ok": None, "err": None, "has_data": False})
            time.sleep(max(2, src["poll"]))
            continue
        started = time.time()
        try:
            payload = poll_once(src)
            lat = int((time.time() - started) * 1000)
            hist = rt.setdefault("lat_hist", [])
            hist.append(lat)
            del hist[:-5]                          # 只留最近 5 次，给中位数用
            rt.update({
                "ok": True,
                "err": None,
                "latency_ms": lat,
                "last_ok_ts": time.time(),
                "last_ok_str": time.strftime("%H:%M:%S"),
                "errors_total": errors,
                "has_data": True,
            })
            pts = sources.payload_ts(src["id"], payload)
            if pts:
                rt["last_report_ts"] = pts
                rt["last_report_str"] = time.strftime("%H:%M:%S", time.localtime(pts))
            if payload != last_payload:
                last_payload = payload
                apply_payload(src, payload)
                publish()
            errors = 0
        except Exception as exc:
            errors += 1
            msg = "%s: %s" % (type(exc).__name__, exc)
            rt.update({
                "ok": False,
                "err": msg,
                "latency_ms": int((time.time() - started) * 1000),
                "errors_total": errors,
                "last_err_ts": time.time(),
                "last_err": msg,
                "last_err_str": time.strftime("%H:%M:%S"),
            })
            publish()
        time.sleep(src["poll"])


# 已经起过线程的源。管理员在面板里补一把令牌后，要能把对应的源当场拉起来。
STARTED_SRC = set()
_SRC_BOOT_LOCK = threading.Lock()


def start_source(src):
    """起一路公开源的轮询线程（幂等）。返回是否新起了一个。"""
    sid = src["id"]
    with _SRC_BOOT_LOCK:
        if sid in STARTED_SRC:
            return False
        STARTED_SRC.add(sid)
    threading.Thread(target=source_loop, args=(src,), daemon=True).start()
    return True


def start_pending_sources():
    """把「现在有令牌、但还没起线程」的源补起来（改完机器级令牌后调用）。"""
    n = 0
    for src in sources.SOURCES:
        if src["id"] == "jian" or src.get("wip"):
            continue
        if not sources.has_token(src):
            continue
        if start_source(src):
            n += 1
    return n


def _apply_eew(ev):
    """把一条 EEW 合进 eew 槽位（调用方必须已持 LOCK）。

    同一场地震现在可能有 2~3 个源同时推（Wolfx 轮询 / Jian 长连接 / EQSC），
    谁的报次都一样，但到达顺序会乱。规则：
      · 同一场（uid 相同，或发震时刻相差 60 秒内）→ 只让报次更大的覆盖，
        否则后到的「第 1 报」会把「第 4 报」顶回去，界面会倒退；
      · 不同场次 → 只有发震更晚的才允许顶掉当前，免得旧事件回魂。
    """
    country = ev["country"]
    cur = STATE["eew"].get(country)
    if cur:
        same = (cur.get("uid") == ev.get("uid")) or (
            cur.get("origin_ts") and ev.get("origin_ts")
            and abs(cur["origin_ts"] - ev["origin_ts"]) <= 60)
        if same:
            if (ev.get("serial") or 0) < (cur.get("serial") or 0):
                return False
        elif (ev.get("origin_ts") or 0) <= (cur.get("origin_ts") or 0):
            return False
    STATE["eew"][country] = ev
    key = "%s#%s" % (ev["uid"], ev["serial"])
    prev = cur or {}
    if ("%s#%s" % (prev.get("uid"), prev.get("serial"))) != key:
        STATE["alerts"].insert(0, {
            "key": key,
            "uid": ev["uid"],
            "country": ev["country"],
            "place": ev["place"],
            "mag": ev["mag"],
            "depth": ev["depth"],
            "max_intensity": ev["max_intensity"],
            "serial": ev["serial"],
            "origin_ts": ev["origin_ts"],
            "report_ts": ev["report_ts"],
            "warn": ev["warn"],
            "cancel": ev["cancel"],
            "training": ev["training"],
            "received": time.time(),
        })
        del STATE["alerts"][60:]
    return True


def apply_payload(src, payload):
    """把一个公开源的数据分发进「母本桶 + 每个账号桶」。

    十几路公开源是机器级共享连接（抓一次就够），但每个账号的界面状态是
    独立的，所以要逐桶写一遍。私源（Jian）不走这里：它有专属令牌的账号
    各自一条连接，回调里直接调 _apply_payload_one 只写自己的桶。
    """
    prev = current_bucket()
    try:
        for name in fanout_targets():
            enter(name)
            _apply_payload_one(src, payload)
    finally:
        enter(prev)


def _apply_payload_one(src, payload):
    sid = src["id"]
    with LOCK:
        if sid == "palert":
            # 测站级实时 PGA：{站号: gal}。不塞进 STATE["obs"]（那是电文，
            # 两套口径不能混），单独存一份，前端按需叠在地图上看「哪一片在摇」。
            STATE["palert"] = {
                "vals": payload.get("vals") or {},
                "ts": payload.get("ts") or "",
                "at": time.time(),
            }
            return
        if src["kind"] == "eew":
            ev = sources.NORMALIZERS[sid](payload)
            if ev:
                _apply_eew(ev)
        elif src["kind"] == "tsunami":
            tsu = sources.apply_of(sid, payload)
            if tsu is not None:
                STATE["tsunami"] = tsu
                try:
                    record_tsunami(tsu)
                except Exception:
                    pass
        elif src["kind"] == "lpgm":
            if payload:
                STATE["lpgm"] = payload
        elif src["kind"] == "sokuho":
            if payload:
                cur = STATE.get("obs")
                # 只让更新的报文上屏：震度速報(10:54) 不能被更早的观测顶掉，
                # 后来的「震源・震度」(10:56) 反而要能接替它。
                if (not cur) or (payload.get("report_ts") or 0) >= (cur.get("report_ts") or 0):
                    STATE["obs"] = payload
        elif src["kind"] == "obs":
            obs = sources.apply_of(sid, payload)
            if obs and obs.get("points"):
                # 电文里只有观测点地点名、没有坐标。先用离线市町村表一次性补上
                # （瞬时，断网也能画），前端拿到的就是「这场地震实际报到的测站」。
                try:
                    POINTGEO.resolve(obs["points"], limit=0)
                except Exception:
                    pass
            # 演练的震度速報刚出来时，别让一场无关的 M3 小震把它顶掉——点演练是
            # 想看完整流程，被真事打断会很莫名（实测里就撞上了）。只保护 3 分钟，
            # 且真实速報报到震度5弱以上时照常接管：那是真的有事，演练让路。
            cur = STATE.get("obs")
            sim = STATE.get("sim")
            protected = bool(
                sim and cur and cur.get("sim")
                and time.time() - (sim.get("report_ts") or 0) < 180
                and (obs or {}).get("max_scale", 0) < 50
            )
            if not protected and obs is not None:
                # 只让更新的电文上屏：P2P 慢的时候会先回旧的一场，
                # 不能把刚到的「震度速報」又顶回上一场地震。
                new_ts = obs.get("report_ts") or obs.get("origin_ts") or 0
                old_ts = (cur or {}).get("report_ts") or (cur or {}).get("origin_ts") or 0
                if (not cur) or new_ts >= old_ts:
                    STATE["obs"] = obs
            if obs and obs.get("points") and not protected:
                enrich_obs_points(obs["points"])   # 离线匹配不上的再慢慢联网补
            items = []
        else:
            items = sources.catalog_of(sid, payload)
            STATE["catalogs"].setdefault(src["country"], [])
            STATE["catalogs"][src["country"]] = items
    if src["kind"] == "catalog":
        try:
            history.harvest(items)
        except Exception:
            pass


def _sources_with_switch():
    out = []
    for it in STATE["sources"]:
        it = dict(it)
        on = src_enabled(it.get("id"))
        it["enabled"] = on
        if not on:
            it["state"] = "off"
            it["age_s"] = None
        out.append(it)
    return out


def build_state():
    now = time.time()
    # 账号的桶是懒创建的：新账号第一次进来时 sources 还是空数组，要等下一轮
    # 心跳（最多 4 秒）才填上，面板会空白一下。首帧自己补一次。
    if not STATE["sources"]:
        refresh_sources_meta()
    minmag = _gq_min_mag()   # 全球检测最小震级（设置面板可调，M1~M8）
    with LOCK:
        gqev = gq_client.recent_events(min_mag=minmag, limit=40) if gq_client else []
        merged = (list(STATE["catalogs"]["CN"]) + list(STATE["catalogs"]["JP"]) +
                  list(STATE["catalogs"].get("OT") or []) +
                  list(STATE["catalogs"].get("US") or []) + list(gqev))
        merged.sort(key=lambda e: e.get("origin_ts") or 0, reverse=True)
        eew = dict(STATE["eew"])
        for c in ("JP", "CN", "TW"):
            e = eew.get(c)
            if e:
                e = dict(e)
                e["active"] = sources.is_active(e, now)
                e["age"] = round(now - (e.get("origin_ts") or now), 1)
                eew[c] = e
        # GlobalQuake 实时检测：刚推过修订、发震不久的全球地震也作为「进行中事件」
        # 交给前端（波前动画/横幅）。active_event 内部已判新鲜度并置 active/age。
        gq_act = []
        gq_multi = []
        if gq_client:
            # 「进行中事件」另有下限：全球台网一天几十个 M1~M2 自动检测，
            # 若都算在跑，主卡和镜头会被它们轮番抢走（日本真在摇时镜头还停在美国）。
            # M3 起才算「值得占主卡」，更小的仍留在最近地震列表里。
            # 这里的下限跟「全球检测最小震级」脱钩：那个只管「最近地震」列表，
            # 不该顺手把弹窗也滤掉（列表调到 M5 时，M4 的 GQ 仍要能弹）。
            # 活跃事件一律从 M2.5 起给，前端再按「弹窗震级」二次筛选。
            gq_multi = gq_client.active_events(min_mag=max(1.0, min(minmag, 5.0)), limit=6)
            if gq_multi:
                eew["GQ"] = gq_multi[0]
            gq_act = gq_client.active_intensities(
                max_age=_gq_sta_hold(), min_val=1.0)
        # 多事件适配：同时进行的地震全部交给前端（中日各一 + GQ 最多 6 起），
        # 前端据此画多个震中、卡片可切换
        eew_list = [eew[c] for c in ("JP", "CN", "TW") if eew.get(c) and eew[c].get("active")]
        seen_uid = set(e["uid"] for e in eew_list)
        for e in gq_multi:
            if e["uid"] not in seen_uid:
                eew_list.append(e)
        # 演练自动过期：最后一次更新 5 分钟后清掉。以前 STATE["sim"] 永不清理，
        # 残留的旧演练会让前端的 simEnd 判定失灵，第二次演练就显示不出来。
        # pending 阶段还没有报（report_ts=0），按 origin_ts 算，不然刚点下去就被清掉
        sim = STATE["sim"]
        if sim and now - (sim.get("report_ts") or sim.get("origin_ts") or 0) > 300:
            STATE["sim"] = None
            sim = None
        # 旧版把演练副本塞进 eew 槽位，留下过「休眠地震」（过期了还挂着 active）。
        # 现在演练独立存放，这里只需把残留的旧副本清掉，然后把活着的演练挂到列表尾部：
        # 真实地震永远排在前面，演练不抢主卡；只有演练时才轮到它当第一条。
        for c in ("JP", "CN", "TW"):
            slot = STATE["eew"].get(c)
            if slot and slot.get("source") == "sim":
                STATE["eew"][c] = None
                eew[c] = None
        if sim and (sim.get("serial") or 0) >= 1 and (now - (sim.get("report_ts") or 0) < 900):
            sim_ev = dict(sim)
            sim_ev["active"] = True
            sim_ev["isSim"] = True
            sim_ev["training"] = True
            eew_list.append(sim_ev)
        ob = STATE["obs"]
        if ob and ob.get("sim") and now - (ob.get("report_ts") or 0) > 600:
            STATE["obs"] = None

        # ---- 震源推定整合 ----
        # 同一个地震会被多家同时报（JMA / CapQuake / CWA / GQ…），各自算的震源
        # 能差几十公里。这里按「时间+距离接近」认定同一场，加权融成一个推定震源，
        # 并把离散度作为误差一起下发。GQ 的全球震源是否参与，由设置里的开关决定。
        try:
            gq_on = bool(_load_settings().get("gqOrigin", True))
            pool = []
            def _src_of(e):
                """GQ 事件的 source 有时是 'gq'，统一成 'globalquake'，否则权重表和
                「全球震源开关」都认不出来。"""
                s0 = e.get("source") or ""
                if e.get("kind") == "gq" and s0 in ("", "gq", "GQ"):
                    return "globalquake"
                return s0 or "unknown"

            for e in eew_list:
                # 演练是虚拟事件，和真实地震的震源推定必须完全隔离：
                # 既不能拿真实报文给演练「抄答案」，也不能让演练的震源污染真实结果。
                if e.get("source") == "sim" or (e.get("uid") or "").startswith("SIM-"):
                    continue
                src = _src_of(e)
                ev2 = dict(e)
                ev2["_src"] = src
                pool.append(ev2)
            for e in gq_multi:
                if e.get("uid") in seen_uid:
                    continue
                ev2 = dict(e)
                ev2["_src"] = "globalquake"
                pool.append(ev2)
            fused = []
            for e in eew_list:
                ev3 = dict(e)
                if e.get("source") == "sim" or (e.get("uid") or "").startswith("SIM-"):
                    # 演练的推定已在 sim 线程里用「台站反演 + 震度质心」算好了，
                    # 这里原样保留，绝不能拿真实事件的报文去覆盖它。
                    fused.append(ev3)
                    continue
                src = _src_of(e)
                f = origin_fusion.fuse_for(e, pool, gq_enabled=gq_on, self_source=src)
                if f:
                    ev3["origin_fused"] = f
                fused.append(ev3)
            eew_list = fused
        except Exception:
            traceback.print_exc()

        return {
            "ts": now,
            "version": VERSION,
            "uptime": int(now - STATE["started"]),
            # 开关状态当场算：元信息是缓存的，开关后最多 4 秒才刷新，
            # 直接从内存里的 off 集合取，前端点完立刻能看到变化
            "sources": _sources_with_switch(),
            "eew": eew,
            "eew_list": eew_list,
            "events": merged[:40],
            "alerts": STATE["alerts"][:30],
            "obs": STATE["obs"],
            "tsunami": STATE["tsunami"],
            "lpgm": STATE["lpgm"],
            "sim": STATE["sim"],
            "sim_speed": STATE.get("sim_speed") or 1.0,
            "primary": STATE.get("primary") or {},
            "palert": STATE.get("palert"),
            "gq_act": gq_act,
        }


def enrich_obs_points(points):
    """把观测点地点名解析成经纬度（后台线程，一组一组来）"""
    todo = [p for p in points if p.get("lat") is None]
    if not todo or _geo_busy[0]:
        return

    def run():
        _geo_busy[0] = True
        try:
            got = POINTGEO.resolve(points)
            if got:
                publish()
        except Exception:
            pass
        finally:
            _geo_busy[0] = False

    threading.Thread(target=run, daemon=True).start()


def publish(only=None):
    """把当前状态推给 SSE 订阅者，按账号桶分别序列化。

    only 给定时只推那一个桶——私源（Jian）收到事件时用，免得把甲的预警
    广播给乙，也省掉为了一条消息把别的桶全序列化一遍。
    """
    names = [only] if only is not None else bucket_names()
    prev = current_bucket()
    try:
        for name in names:
            enter(name)
            payload = build_state()
            text = "data: " + json.dumps(payload, ensure_ascii=False,
                                         separators=(",", ":")) + "\n\n"
            HUB.broadcast(text, bucket=name)
    finally:
        enter(prev)


def refresh_sources_meta():
    out = []
    now = time.time()
    for src in sources.SOURCES:
        rt = SRC_RUNTIME.setdefault(_rt_key(src["id"]), {
            "ok": None, "err": None, "latency_ms": 0,
            "last_ok_ts": 0, "last_ok_str": "", "errors_total": 0,
            "last_err_ts": 0, "last_err": "", "last_err_str": "",
            "last_report_ts": 0, "last_report_str": "", "has_data": False,
        })
        item = {k: src[k] for k in ("id", "country", "kind", "name", "name_zh", "url", "poll")}
        item["provider"] = src.get("provider") or ("P2PQuake" if src["id"] == "jma_obs" else "Wolfx")
        item["need_token"] = bool(src.get("need_token"))
        item["enabled"] = src_enabled(src["id"])
        item["has_token"] = sources.has_token(src)
        item.update(rt)
        item["last_report_age_s"] = (round(now - rt["last_report_ts"], 1)
                                     if rt.get("last_report_ts") else None)
        if not src_enabled(src["id"]):
            item["state"] = "off"
            item["age_s"] = None
            out.append(item)
            continue
        age = now - (rt["last_ok_ts"] or now)
        if src.get("wip"):
            # 接口还没打通（TREM 的域名在本机解析不到）：显示「接入中」，
            # 既不冒充故障，也不占线程。
            item["state"] = "wip"
            item["ok"] = None
            item["age_s"] = None
            out.append(item)
            continue
        if not sources.has_token(src):
            # 需要授权又没令牌：不是「故障」，是没启用。前端单独一档显示。
            item["state"] = "noauth"
            item["ok"] = None
            item["age_s"] = None
            out.append(item)
            continue
        if rt["ok"]:
            item["state"] = "ok"
        elif rt["has_data"] and age < 90:
            item["state"] = "stale"
        elif not rt["has_data"] and age < 45:
            item["state"] = "init"
        else:
            item["state"] = "down"
        item["age_s"] = round(age, 1) if rt["last_ok_ts"] else None
        out.append(item)
    if gq_client:
        st = gq_client.status_snapshot()
        grole = st.get("role") or "主服务器"
        item = {"id": "globalquake", "country": "OT", "kind": "gq",
                "name": "GlobalQuake Server",
                "name_zh": "GlobalQuake 全球台网（%s）" % grole,
                "url": "tcp://%s:%s" % (st.get("host"), st.get("port")),
                # GQ 是长连接推流（每秒都有测站/心跳包），不是 20 秒轮询一次。
                # 以前这里写 poll=20，面板上就显示成「20s」，看着像很慢。
                "poll": 0, "stream": True, "provider": "GlobalQuake",
                "packets": st.get("packets") or 0,
                "last_pkt_age": max(0, round(time.time() - (st.get("last_ok_ts") or 0), 1))
                if st.get("last_ok_ts") else None,
                "role": grole, "switch_count": st.get("switch_count") or 0,
                "last_switch_str": st.get("last_switch_str") or "",
                "last_switch_reason": st.get("last_switch_reason") or "",
                "auto": bool(st.get("auto")), "pick_str": st.get("pick_str") or "",
                "manual": bool(st.get("manual")),
                "manual_str": st.get("manual_str") or "",
                "host_idx": st.get("host_idx") or 0,
                "hosts": st.get("hosts") or []}
        for k in ("ok", "err", "latency_ms", "last_ok_ts", "last_ok_str",
                  "errors_total", "has_data"):
            item[k] = st.get(k)
        gage = now - (item["last_ok_ts"] or now)
        if item["ok"]:
            item["state"] = "ok"
        elif item["last_ok_ts"] and gage < 150:
            item["state"] = "stale"
        elif item["last_ok_ts"]:
            item["state"] = "down"
        else:
            item["state"] = "init"
        item["age_s"] = round(gage, 1) if item["last_ok_ts"] else None
        out.append(item)
    with LOCK:
        STATE["sources"] = out


PRIMARY_KEEP = 0.25          # 新源要比现主源快 25% 以上才换（防抖）
_PRIMARY_PREV = {}
_PRIMARY_FORCE_PATH = os.path.join(DATA_DIR, "source_primary.json")
_PRIMARY_FORCE = {}
_PRIMARY_FORCE_LOADED = False


def _primary_force_load():
    global _PRIMARY_FORCE, _PRIMARY_FORCE_LOADED
    if _PRIMARY_FORCE_LOADED:
        return
    _PRIMARY_FORCE_LOADED = True
    try:
        with open(_PRIMARY_FORCE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            _PRIMARY_FORCE = {str(k): str(v) for k, v in (d.get("force") or {}).items() if v}
    except (OSError, ValueError):
        _PRIMARY_FORCE = {}


def _primary_force_save():
    try:
        os.makedirs(os.path.dirname(_PRIMARY_FORCE_PATH), exist_ok=True)
        tmp = _PRIMARY_FORCE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"force": _PRIMARY_FORCE}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _PRIMARY_FORCE_PATH)
    except OSError:
        pass


def set_primary_force(sid, auto=False):
    """手动指定/清除某个数据源组的主源；auto=True 表示交回自动选择。"""
    _primary_force_load()
    if auto and not sid:
        _PRIMARY_FORCE.clear()
    else:
        src = next((x for x in sources.SOURCES if x["id"] == str(sid)), None)
        if src is None:
            return False, "没有这个数据源"
        group = "%s|%s" % (src.get("country") or "OT", src.get("kind") or "")
        if auto:
            _PRIMARY_FORCE.pop(group, None)
        else:
            _PRIMARY_FORCE[group] = str(sid)
    _primary_force_save()
    _PRIMARY_PREV.clear()
    return True, ""


def pick_primary():
    _primary_force_load()
    """每 10 秒挑一次「延迟最低的源」，同类之间比（eew 对 eew、obs 对 obs）。

    用的是最近几次延迟的中位数，不是单次值：单次延迟抖一下就让主源跳来跳去，
    界面上的「当前主源」会闪，也会让事件优先级反复横跳。
    """
    buckets = {}
    for it in STATE.get("sources", []):
        if it.get("state") != "ok":
            continue
        # 只比预警和观测：目录是几十秒后才更新的，波形流（wave）没有「延迟」可言
        if it.get("kind") not in ("eew", "obs"):
            continue
        hist = it.get("lat_hist") or []
        if not hist:
            continue
        lat = sorted(hist)[len(hist) // 2]          # 中位数
        # 按「国家 + 类型」分组：日本速报只能和日本速报比，不能因为中国源
        # 快 200ms 就让日本的预警改走中国源——那是两套完全不同的台网。
        buckets.setdefault((it.get("country"), it.get("kind")), []).append((lat, it["id"], it))

    out = {}
    for (country, kind), arr in buckets.items():
        arr.sort(key=lambda x: x[0])
        best = arr[0]
        forced = _PRIMARY_FORCE.get("%s|%s" % (country or "OT", kind))
        forced_cur = next((x for x in arr if x[1] == forced), None) if forced else None
        manual = forced_cur is not None
        if manual:
            best = forced_cur
            _PRIMARY_PREV[(country, kind)] = best[1]
        else:
            # 防抖：台湾有 P-Alert 和 TREM 两个测站源，两边延迟接近（都在 1~2 秒）时
            # 谁赢谁输全靠抖动。这里要求新源比现主源快 25% 才换手，否则保持原样——
            # 前端同一时刻只画主源那一个，换手太勤画面就会来回闪。
            prev = _PRIMARY_PREV.get((country, kind))
            if prev and prev != best[1]:
                cur = next((x for x in arr if x[1] == prev), None)
                if cur is not None and best[0] * (1 + PRIMARY_KEEP) > cur[0]:
                    best = cur
            _PRIMARY_PREV[(country, kind)] = best[1]
        out.setdefault(kind, {})[country or "OT"] = {
            "id": best[1],
            "latency_ms": best[0],
            "name": best[2].get("name_zh") or best[2].get("name"),
            "provider": best[2].get("provider"),
            "manual": manual,
            "candidates": [
                {"id": i, "latency_ms": l, "name": n.get("name_zh") or n.get("name")}
                for l, i, n in arr
            ],
        }
    return out


def primary_loop():
    """10 秒一轮：重算主源，写进 STATE 并推给前端（每个账号桶各算各的）"""
    while True:
        prev = current_bucket()
        try:
            for name in bucket_names():
                enter(name)
                with LOCK:
                    STATE["primary"] = pick_primary()
        finally:
            enter(prev)
        publish()
        time.sleep(10)


def heartbeat_loop():
    while True:
        time.sleep(4)
        # 每个桶的 has_token 不一样（有人自带 Jian 密钥、有人走共享档），
        # 数据源面板必须逐桶算，否则甲的「已授权」会显示到乙的面板上。
        prev = current_bucket()
        try:
            for name in bucket_names():
                enter(name)
                refresh_sources_meta()
        finally:
            enter(prev)
        publish()


# ---------------- NIED 强震モニタ(kmoni) 实时图代理 ----------------
# 每秒一张 jma_s（リアルタイム震度）GIF。浏览器端原生解码后逐台站取色，
# 这里只做透明代理（浏览器直连会被 CORS 拦住），不做任何解析。

_KMONI = {"ts": "", "gif": b"", "at": 0.0, "ok": False, "err": "", "hits": 0,
           "req200": 0, "req204": 0, "req_ts": 0.0}
_KMONI_LOCK = threading.Lock()
# 复用 TCP 连接：urllib 每次新建连接要 300ms~2s 的握手抖动，是「不到一秒一帧」的主因
_KMONI_CONN = [None]


def _kmoni_get(ts):
    """经 keep-alive 连接抓一帧，返回字节；失败抛异常并复位连接"""
    import http.client
    day = ts[:8]
    path = ("/data/map_img/RealTimeImg/jma_s/" + day + "/" + ts + ".jma_s.gif")
    for attempt in (0, 1):            # 第一次失败多半是连接被服务端关了，重连一次
        conn = _KMONI_CONN[0]
        try:
            if conn is None:
                conn = http.client.HTTPConnection("www.kmoni.bosai.go.jp", timeout=5)
                _KMONI_CONN[0] = conn
            conn.request("GET", path, headers={
                "Referer": "http://www.kmoni.bosai.go.jp/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            })
            r = conn.getresponse()
            data = r.read()
            if r.status != 200:
                raise ValueError("http %d" % r.status)
            return data
        except Exception:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            _KMONI_CONN[0] = None
            if attempt:
                raise
    raise OSError("unreachable")


def _kmoni_fetch_once(target):
    """抓 target 整秒帧；发布延迟抖动时向旧回退，最多 3 秒"""
    last = None
    for back in range(0, 4):
        ts = (datetime.datetime.strptime(target, "%Y%m%d%H%M%S")
              - datetime.timedelta(seconds=back)).strftime("%Y%m%d%H%M%S")
        try:
            data = _kmoni_get(ts)
            if len(data) < 1000 or not data[:6].startswith(b"GIF"):
                raise ValueError("bad gif %dB" % len(data))
            with _KMONI_LOCK:
                if ts >= _KMONI["ts"]:          # 只保留更新的
                    _KMONI["ts"] = ts
                    _KMONI["gif"] = data
                    _KMONI["at"] = time.time()
                    _KMONI["ok"] = True
                    _KMONI["err"] = ""
                    _KMONI["hits"] += 1
            return ts
        except Exception as e:
            last = e
    raise last


def kmoni_loop():
    # 对齐节拍：目标是每 1 秒拿到一张新帧。图像发布延迟实测 0.8~1.5s，
    # 取 1.4s 前的整秒（更贴近实时，抓不到就自动回退）；抓完对齐到下一秒，网络快时节奏就是精确的 1s/帧。
    err_n = 0
    while True:
        try:
            t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9, seconds=-1.4)
            target = t.replace(microsecond=0).strftime("%Y%m%d%H%M%S")
            with _KMONI_LOCK:
                fresh = _KMONI["ts"] >= target
            if not fresh:
                _kmoni_fetch_once(target)
            err_n = 0
        except Exception as e:
            err_n += 1
            with _KMONI_LOCK:
                _KMONI["err"] = str(e)[:120]
                if err_n >= 5 and _KMONI["ok"] and time.time() - _KMONI["at"] > 30:
                    _KMONI["ok"] = False   # 连续失败超过 30s 才标记断线
        # 对齐到下一个整秒（JST 时间轴），抓帧耗时大就自然顺延
        now = time.time()
        time.sleep(max(0.02, 1.0 - (now - math.floor(now)) if err_n == 0 else min(0.5 + err_n * 0.4, 4.0)))


# ---------------- HTTP ----------------

class Server(ThreadingHTTPServer):
    """连接被对端掐断不算错误：静默吞掉，别让 traceback 刷屏。

    SimpleHTTPRequestHandler 在写响应体时抛出 ConnectionAborted 很常见
    （窗口刚被销毁、手机锁屏、页面刷新），socketserver 默认会打印完整
    调用栈，几百行下去真正的异常就被埋了。
    """
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionAbortedError,
                            ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(SimpleHTTPRequestHandler):
    server_version = "EEWMonitor/" + VERSION
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB_DIR, **kwargs)

    def send_response(self, code, message=None):
        super().send_response(code, message)
        # 前端 html/js/css 不缓存：升级后 WebView 常把旧 app.js 留在磁盘缓存里，
        # 表现为「改了但界面没变」；每次刷新都重新校验最稳。
        p = (getattr(self, "path", "") or "").split("?")[0].lower()
        if p in ("", "/") or p.endswith((".html", ".js", ".css")):
            try:
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            except Exception:
                pass

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            if self._https():
                self.send_header("Strict-Transport-Security", "max-age=31536000")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # 关窗、切页、手机断网都很常见：对端已经走了，这时写回去必然失败。
            # 静默收尾即可，不然控制台会被 traceback 刷满，真错误反而看不见。
            self.close_connection = True

    def _https(self):
        if isinstance(self.connection, ssl.SSLSocket):
            return True
        if os.environ.get("EEW_TRUST_PROXY") in ("1", "true", "True"):
            return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
        return False

    def _client_ip(self):
        if os.environ.get("EEW_TRUST_PROXY") in ("1", "true", "True"):
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
        return self.client_address[0]

    def _token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "eew_session":
                return v
        return ""

    def _sid(self):
        """当前这台设备的会话短 id（和 auth.devices 里的 id 同一套算法）。"""
        return hashlib.sha256(self._token().encode()).hexdigest()[:12]

    def _user(self):
        try:
            u = auth.user_by_token(self._token())
            if u:
                # 记一次活跃，人员管理里才能看出「这台设备是不是还在用」
                auth.touch(self._token())
                # 账号管理只认「所有者」，不看 is_admin：
                # 老库里被设成管理员的账号，升级后也不会自动获得人员管理入口。
                u = dict(u)
                u["owner"] = is_owner(u)
            return u
        except Exception:
            return None

    def _redirect(self, to):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cookie(self, token, clear=False):
        sec = "; Secure" if self._https() else ""
        if clear:
            return "eew_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0" + sec
        return "eew_session=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d%s" % (
            token, 30 * 86400, sec)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _rec_save(self):
        """保存自动录屏上传的录像。二进制直传，文件名/目录放在请求头里。"""
        import urllib.parse as _up
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 400 * 1024 * 1024:
            return self._json({"ok": False, "error": "录像大小异常"}, 400)
        name = os.path.basename(_up.unquote(self.headers.get("X-Rec-Name") or "")) or "quake.webm"
        folder = _up.unquote(self.headers.get("X-Rec-Dir") or "")
        low = name.lower()
        if not low.endswith((".webm", ".mp4")):
            name += ".webm"
        raw = self.rfile.read(n)
        if not folder:
            folder = os.path.join(DATA_DIR, "recordings")
        try:
            os.makedirs(folder, exist_ok=True)
            full = os.path.join(folder, name)
            with open(full, "wb") as f:
                f.write(raw)
        except Exception as exc:
            return self._json({"ok": False, "error": str(exc)[:160]}, 500)
        _cloud_enqueue(full)  # 开了网盘备份就排队上传
        # 开了 B 站投稿就排队投稿（MP4 才投，webm 平台不收）
        if full.lower().endswith(".mp4"):
            try:
                meta = {
                    "place": _up.unquote(self.headers.get("X-Rec-Place") or ""),
                    "mag": _up.unquote(self.headers.get("X-Rec-Mag") or ""),
                    "depth": _up.unquote(self.headers.get("X-Rec-Depth") or ""),
                    "inten": _up.unquote(self.headers.get("X-Rec-Inten") or ""),
                    "src": _up.unquote(self.headers.get("X-Rec-Src") or ""),
                    "serial": _up.unquote(self.headers.get("X-Rec-Serial") or ""),
                    "date": _up.unquote(self.headers.get("X-Rec-Date") or ""),
                    "title": _up.unquote(self.headers.get("X-Rec-Title") or ""),
                }
                bili.enqueue(full, meta)
            except Exception:
                pass
        return self._json({"ok": True, "path": full, "size": len(raw)})

    def end_headers(self):
        p = self.path.split("?")[0]
        if p.endswith(".html") or p == "/":
            self.send_header("Cache-Control", "no-store, must-revalidate")
        elif p.endswith((".js", ".css")):
            # 升级后 WebView2 会拿旧缓存，导致「装了新版本界面还是老的」：
            # 静态资源一律不缓存，配合 index.html 里的 ?v= 版本戳
            self.send_header("Cache-Control", "no-store, must-revalidate")
        super().end_headers()

    def do_GET(self):
        # 同一个连接线程会连续处理不同账号的请求，进来先复位，
        # 否则上一个账号的桶会被「继承」给下一个请求。
        enter("")
        path = self.path.split("?")[0]
        # ---- 登录页与鉴权 ----
        if path in ("/login", "/login.html"):
            if self._user():
                return self._redirect("/")
            self.path = "/login.html"
            return super().do_GET()
        if path == "/api/me":
            u = self._user()
            return self._json({"ok": bool(u), "user": u}, 200 if u else 401)
        if path.startswith("/api/") and path not in ("/api/health", "/api/login", "/api/register"):
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录", "login": True}, 401)
            enter(bucket_of(u))       # 之后所有读取都落在该账号自己的桶里
        if path in ("/", "/index.html") and not self._user():
            return self._redirect("/login")
        try:
            if path == "/api/state":
                self._json(build_state())
                return
            if path == "/api/stream":
                self._stream()
                return
            if path == "/api/gq/debug":
                u = self._user()
                if not u:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                out = {"ok": True}
                try:
                    st = gq_client.status_snapshot()
                    out["status"] = {k: st.get(k) for k in
                                     ("ok", "host", "port", "role", "packets", "quakes",
                                      "last_ok_ts", "has_data", "switch_count")}
                    evs = gq_client.recent_events(min_mag=0.0, limit=5)
                    out["events_n"] = len(gq_client.CLIENT.events)
                    out["live_n"] = sum(1 for e in gq_client.CLIENT.events.values()
                                        if e.get("gq_live"))
                    out["min_mag_setting"] = _gq_min_mag()
                    out["sample"] = [{"place": e.get("place"), "mag": e.get("mag"),
                                      "age_s": round(time.time() - (e.get("origin_ts") or 0), 1),
                                      "adv": e.get("gq_adv")} for e in evs[:3]]
                except Exception as exc:
                    out["error"] = str(exc)[:200]
                return self._json(out)
            if path == "/api/kmoni":
                # kmoni 实时震度 GIF 代理（浏览器端解码取色）
                # ?ts= 条件请求：帧没更新就回 204，前端可以放心高频轮询
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                since = (qs.get("ts") or [""])[0]
                with _KMONI_LOCK:
                    gif = _KMONI["gif"]
                    ts = _KMONI["ts"]
                    ok = _KMONI["ok"]
                with _KMONI_LOCK:
                    _KMONI["req_ts"] = time.time()
                if ok and gif and since and ts and ts <= since:
                    with _KMONI_LOCK:
                        _KMONI["req204"] += 1
                    self.send_response(204)
                    self.send_header("X-Kmoni-Ts", ts)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                if not ok or not gif:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                with _KMONI_LOCK:
                    _KMONI["req200"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "image/gif")
                self.send_header("Content-Length", str(len(gif)))
                self.send_header("X-Kmoni-Ts", ts)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(gif)
                return
            if path == "/api/kmoni/status":
                with _KMONI_LOCK:
                    self._json({"ts": _KMONI["ts"], "ok": _KMONI["ok"],
                                "err": _KMONI["err"], "hits": _KMONI["hits"],
                                "req200": _KMONI["req200"], "req204": _KMONI["req204"],
                                "req_age": round(time.time() - _KMONI["req_ts"], 1) if _KMONI["req_ts"] else None,
                                "age": round(time.time() - _KMONI["at"], 1) if _KMONI["at"] else None})
                return
            if path == "/api/place":
                # 演练选点时前端来问「这个坐标该叫什么」
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    la = float((qs.get("lat") or ["0"])[0])
                    lo = float((qs.get("lon") or ["0"])[0])
                except (TypeError, ValueError):
                    self._json({"ok": False, "error": "参数错误"}, 400)
                    return
                cc = "JP" if (qs.get("country") or ["JP"])[0].upper() == "JP" else "CN"
                r = jp_nearest_place(la, lo) if cc == "JP" else None
                self._json({"ok": True, "place": place_of(la, lo, cc),
                            "pref": r[0] if r else "", "town": r[1] if r else "",
                            "km": round(r[2], 1) if r else None})
                return
            if path == "/api/coast":
                # 沿海市町村表（离线用 tools/gen_coast_places.py 生成）：海啸按地名判定，
                # 每个地名有自己的距离/波高/到达时间，而不是拿几个大城市代表整条海岸
                self._json(_coast_places())
                return
            if path == "/api/palert_stations":
                # 台湾 P-Alert 786 个测站的经纬度（tools/gen_palert.py 生成）。
                # 实时值走 /api/state 的 palert 字段，两边按站号对。
                self._json(_palert_stations())
                return
            if path == "/api/stations":
                u = self._user() or {}
                self._json({"stations": all_stations(u.get("name"), bool(u.get("admin"))),
                            "builtin": len(station_data.STATIONS)})
                return
            if path == "/api/gq_stations":
                if gq_client:
                    st = gq_client.stations_snapshot()
                    # 紧凑格式：[index, lat, lon, net, code, loc]。
                    # index 必须带上：GQ 的台站编号是稀疏的（全局目录 9000+，
                    # 当前在线只有一部分），前端拿数组下标当 index 会整体错位，
                    # 结果就是「有些测站不显示、亮起来的还不是那几个站」。
                    # 用 .get：台站表在接收过程中可能只是半成品，缺字段时
                    # 宁可在前端显示成空，也不要整条接口 500。
                    self._json({"n": len(st),
                                "s": [[p.get("i"), p.get("lat"), p.get("lon"),
                                       p.get("net"), p.get("code"), p.get("loc")]
                                      for p in st]})
                else:
                    self._json({"n": 0, "s": []})
                return
            if path == "/api/settings":
                u = self._user() or {}
                name = u.get("name") or ""
                p = user_file(name, "settings.json") if name else os.path.join(DATA_DIR, "settings.json")
                if name and not os.path.exists(p) and u.get("admin"):
                    p = os.path.join(DATA_DIR, "settings.json")   # 旧全局设置归管理员
                try:
                    with open(p, encoding="utf-8") as f:
                        self._json({"ok": True, "settings": json.load(f)})
                except (OSError, ValueError):
                    self._json({"ok": True, "settings": None})
                return
            if path == "/api/mytokens":
                u = self._user() or {}
                name = u.get("name") or ""
                tok = str(_read_tokens(user_file(name, "tokens.json")).get("jian") or "")
                self._json({"ok": True, "own": bool(tok), "jian": _mask(tok),
                            "shared": False,
                            "state": _jian_rt(name).get("ok")})
                return
            if path == "/api/srctokens":
                # 本机公开数据源令牌：任何登录账号都能看状态、都能补全。
                # 这三路抓的是「谁跑都一样」的公开数据，一台机器只该跑一份，
                # 所以按机器存、所有账号共用；改了全机生效，这一点在面板上写明。
                self._json({"ok": True, "machine": machine_tokens_state(),
                            "source": "machine"})
                return
            if path in ("/api/admin/users", "/api/admin/machine"):
                me = self._user() or {}
                if not is_owner(me):
                    return self._json({"ok": False, "error": "仅站点所有者可访问"}, 403)
                if path == "/api/admin/machine":
                    return self._json({"ok": True, "machine": machine_tokens_state()})
                self._json(admin_overview(my_sid=self._sid()))
                return
            if path == "/api/history":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                days = max(1, min(3650, int(float((qs.get("days") or ["30"])[0]))))
                minmag = max(0.0, min(9.0, float((qs.get("minmag") or ["4.5"])[0])))
                limit = max(20, min(2000, int(float((qs.get("limit") or ["400"])[0]))))
                local = (qs.get("local") or ["0"])[0] in ("1", "true")
                self._json(history.query(days, minmag, limit, local_only=local))
                return
            if path == "/api/tsunami/history":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                limit = max(1, min(200, int(float((qs.get("limit") or ["80"])[0]))))
                _tsu_hist_load()
                with _TSU_HIST_LOCK:
                    items = list(_TSU_HIST[:limit])
                self._json({"ok": True, "items": items})
                return
            if path == "/api/stats":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                days = max(1, min(90, int(float((qs.get("days") or ["7"])[0]))))
                self._json(history.stats(days))
                return
            if path == "/api/sound/log":
                with _SND_CV:
                    self._json({"log": list(_SND_LOG)[-80:]})
                return
            if path == "/api/changelog":
                # 更新日志（最近 20 条，随安装包发一份，不联网）
                # 优先用安装包里那份（每次升级都是新的），再退回可写目录。
                # 不能用 _data_file()：它只在首次复制，升级后会一直读旧的。
                data = {"entries": []}
                for fp in (os.path.join(RES_DIR, "data", "changelog.json"),
                           os.path.join(DATA_DIR, "changelog.json")):
                    try:
                        with open(fp, encoding="utf-8") as f:
                            data = json.load(f)
                        break
                    except Exception:
                        continue
                self._json(data)
                return
            if path == "/api/app/info":
                self._json(dict(ok=True, **_install_info()))
                return
            if path == "/api/cloud/status":
                u = self._user()
                if not u:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                cfg = _cloud_cfg()
                man = _cloud_manifest()
                n_ok = sum(1 for v in man.values() if isinstance(v, dict) and v.get("ok"))
                self._json({
                    "ok": True,
                    "enabled": bool(cfg.get("enabled")),
                    "url": cfg.get("url", ""),
                    "folder": cfg.get("folder", ""),
                    "user": cfg.get("user", ""),
                    "has_pass": bool(cfg.get("pass")),
                    "uploaded": n_ok,
                    "queued": _CLOUD_Q.qsize(),
                    "syncing": _CLOUD_SYNCING,
                    "last_ok": _CLOUD_STATE["ok"],
                    "last_fail": _CLOUD_STATE["fail"],
                    "last_err": _CLOUD_STATE["err"],
                })
                return
            if path == "/api/power/awake":
                # 息屏录制：自动录屏开着时前端会让服务端守着「别休眠」
                self._json({"ok": True, "awake": bool(_AWAKE["on"])})
                return
            if path == "/api/bili/qr/poll":
                u = self._user()
                if not u:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                from urllib.parse import parse_qs, urlparse as _urlparse
                q = parse_qs(_urlparse(self.path).query)
                key = (q.get("key") or [""])[0]
                return self._json(bili.qr_poll(key))
            if path == "/api/bili/cover.jpg":
                qs0 = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                u = self._user()
                if not u:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                pth = bili.cover_custom_path()
                if not os.path.isfile(pth):
                    return self._json({"ok": False, "error": "没有自定义封面"}, 404)
                if (qs0.get("demo") or ["0"])[0] in ("1", "true"):
                    try:
                        import cover as cover_mod
                        tmp = os.path.join(bili._data_dir(), "covers", "_preview.jpg")
                        cover_mod.make_cover({
                            "place": "能登半島沖", "mag": 6.1, "depth": 12,
                            "inten": "震度5強", "src": "気象庁 緊急地震速報",
                            "serial": 5, "jp": True,
                        }, tmp, bg=pth if bili.cfg().get("cover_overlay", True) else None)
                        with open(tmp, "rb") as f:
                            raw = f.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(raw)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    except Exception:
                        pass
                with open(pth, "rb") as f:
                    raw = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/bili/status":
                u = self._user()
                if not u:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                cfg = bili.cfg()
                d = bili.status()
                d.update({"sessdata_set": bool(cfg.get("sessdata")),
                          "uid_set": bool(cfg.get("dedeuserid")),
                          "title_tpl": cfg.get("title_tpl") or "",
                          "desc_tpl": cfg.get("desc_tpl") or ""})
                return self._json(d)
            if path == "/api/rec/frame":
                u = self._user()
                if not u:
                    return self._json({"ok": False, "error": "未登录"}, 401)
                jpg = _WINREC["jpg"]
                if not jpg:
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(jpg)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(jpg)
                except Exception:
                    pass
                return
            if path == "/api/update/check":
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                self._json(check_update(force))
                return
            if path == "/api/update/status":
                self._json({"ok": True, "state": _DL["state"], "pct": _DL["pct"],
                            "error": _DL["error"], "ver": _DL["ver"],
                            "ready": _DL["state"] == "ready"})
                return
            if path == "/api/health":
                self._json({"ok": True, "version": VERSION,
                            "desktop": DESKTOP, "server_audio": DESKTOP and HAVE_WINSOUND,
                            "engine": "mci" if HAVE_MCI else ("winsound" if HAVE_WINSOUND else "none"),
                            "uptime": int(time.time() - STATE["started"])})
                return
        except (BrokenPipeError, ConnectionResetError):
            return
        if path == "/":
            self.path = "/index.html"
        super().do_GET()

    def do_POST(self):
        enter("")
        path = self.path.split("?")[0]
        # 录像上传是二进制体：必须在 _body() 之前截走，否则会被当成 JSON 读空
        if path == "/api/rec/save":
            return self._rec_save()
        body = self._body()
        if path == "/api/power/awake":
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            return self._json({"ok": True, "awake": set_awake(bool(body.get("on")))})
        if path == "/api/bili/cover":
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            if body.get("clear"):
                bili.clear_cover_custom()
                return self._json({"ok": True, "mode": "auto"})
            data = str(body.get("data") or "")
            if "," in data and data.startswith("data:"):
                data = data.split(",", 1)[1]
            try:
                import base64
                raw = base64.b64decode(data)
            except Exception:
                return self._json({"ok": False, "error": "图片数据不合法"}, 400)
            if len(raw) > 8 * 1024 * 1024:
                return self._json({"ok": False, "error": "图片太大（上限 8MB）"}, 400)
            ok, err = bili.set_cover_custom(raw)
            return self._json({"ok": ok, "error": err, "mode": "custom" if ok else "auto"})
        if path == "/api/open-url":
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            url = str(body.get("url") or "")
            if not url.startswith("https://") and not url.startswith("http://"):
                return self._json({"ok": False, "error": "只允许 http(s) 链接"}, 400)
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)[:120]}, 500)
            return self._json({"ok": True})
        if path == "/api/source/toggle":
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            enter(bucket_of(u))
            sid = str(body.get("id") or "").strip()
            if not any(x["id"] == sid for x in sources.SOURCES):
                return self._json({"ok": False, "error": "没有这个数据源"}, 400)
            on = bool(body.get("on"))
            set_src_enabled(sid, on)
            try:
                refresh_sources_meta()   # 元信息是缓存的，开关后立刻重算再推
            except Exception:
                pass
            publish()
            return self._json({"ok": True, "id": sid, "enabled": on})
        if path == "/api/source/primary":
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            sid = str(body.get("id") or "").strip()
            auto = bool(body.get("auto"))
            ok, err = set_primary_force(sid, auto=auto)
            if not ok:
                return self._json({"ok": False, "error": err}, 400)
            prev = current_bucket()
            try:
                enter(bucket_of(u))
                with LOCK:
                    STATE["primary"] = pick_primary()
            finally:
                enter(prev)
            publish()
            return self._json({"ok": True, "id": sid, "auto": auto})
        if path in ("/api/bili/qr/new", "/api/bili/logout"):
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            if path.endswith("/new"):
                return self._json(bili.qr_new())
            return self._json(bili.logout())
        if path in ("/api/bili/save", "/api/bili/test"):
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            cfg = bili.cfg()
            new = {
                "enabled": bool(body.get("enabled", cfg.get("enabled"))),
                "sessdata": str(body.get("sessdata") or cfg.get("sessdata") or "").strip(),
                "bili_jct": str(body.get("bili_jct") or cfg.get("bili_jct") or "").strip(),
                "dedeuserid": str(body.get("dedeuserid") or cfg.get("dedeuserid") or "").strip(),
                "tid": int(body.get("tid") or cfg.get("tid") or 188),
                "tags": str(body.get("tags") if body.get("tags") is not None else cfg.get("tags") or ""),
                "title_tpl": str(body.get("title_tpl") or cfg.get("title_tpl") or ""),
                "desc_tpl": str(body.get("desc_tpl") or cfg.get("desc_tpl") or ""),
                "min_mag": float(body.get("min_mag") or cfg.get("min_mag") or 0),
                # 自定义底图时是否把事件信息叠上去（默认叠，不然一场地震套一张死图）
                "cover_overlay": bool(body.get("cover_overlay",
                                             cfg.get("cover_overlay", True))),
                # 保存表单时别把封面模式洗掉，否则点一次保存就退回「自动封面」
                "cover_mode": cfg.get("cover_mode") or "auto",
            }
            if path == "/api/bili/test":
                if not new["sessdata"]:
                    return self._json({"ok": False, "error": "先填 SESSDATA"})
                r = bili.check_login(new)
                if r.get("ok"):
                    try:
                        bili.save_cfg(new)
                    except OSError:
                        pass
                return self._json(r)
            try:
                bili.save_cfg(new)
            except OSError as exc:
                return self._json({"ok": False, "error": "写入失败：%s" % exc}, 500)
            return self._json({"ok": True})
        if path in ("/api/rec/win/start", "/api/rec/win/stop"):
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            if path.endswith("/start"):
                return self._json(winrec_start())
            return self._json(winrec_stop())
        if path in ("/api/cloud/save", "/api/cloud/test", "/api/cloud/sync"):
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            cfg = _cloud_cfg()
            new = {
                "enabled": bool(body.get("enabled", cfg.get("enabled"))),
                "url": str(body.get("url") or cfg.get("url") or "").strip(),
                "folder": str(body.get("folder") or cfg.get("folder") or "震线EEW").strip(),
                "user": str(body.get("user") if body.get("user") is not None else cfg.get("user", "")).strip(),
                # 密码留空 = 沿用已存的那份（避免前端来回传明文）
                "pass": str(body.get("pass") or cfg.get("pass", "")),
            }
            if path == "/api/cloud/test":
                ok, err = _cloud_test(new)
                return self._json({"ok": ok, "error": err})
            if path == "/api/cloud/save":
                try:
                    _cloud_cfg_save(new)
                except OSError as exc:
                    return self._json({"ok": False, "error": "写入失败：%s" % exc}, 500)
                return self._json({"ok": True})
            # /api/cloud/sync：后台补传，前端轮询 /api/cloud/status 看进度
            threading.Thread(target=_cloud_catchup, daemon=True).start()
            return self._json({"ok": True, "message": "补传已在后台开始"})
        # ---- 账号 ----
        if path in ("/api/login", "/api/register"):
            ip = self._client_ip()
            now = time.time()
            fails = [t for t in LOGIN_FAILS.get(ip, []) if now - t < 300]
            LOGIN_FAILS[ip] = fails
            if len(fails) >= 8:
                return self._json({"ok": False, "error": "尝试太频繁，请 5 分钟后再试"}, 429)
            user = str(body.get("username") or "").strip()
            pwd = str(body.get("password") or "")
            try:
                if path == "/api/register":
                    # 所有者名字是保留位：谁先注册到就等于抢到了账号管理的钥匙。
                    # 正常情况它就是已有账号，register 会报「已有人用」；
                    # 空库被人抢注这种情况要提前拦掉，只能由本机脚本建。
                    if user == OWNER:
                        return self._json(
                            {"ok": False,
                             "error": "这个用户名是保留的站点所有者账号，请用别的名字"}, 403)
                    u = auth.register(user, pwd, body.get("invite"))
                else:
                    u = auth.verify(user, pwd)
                    if not u:
                        fails.append(now)
                        return self._json({"ok": False, "error": "用户名或密码不对"}, 401)
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            token = auth.new_session(u, self.headers.get("User-Agent") or "",
                                     ip=self.client_address[0])
            u = dict(u)
            u["owner"] = is_owner(u)
            return self._json({"ok": True, "user": u},
                              cookie=self._cookie(token))
        if path == "/api/logout":
            auth.revoke(self._token())
            return self._json({"ok": True}, cookie=self._cookie("", clear=True))
        if path.startswith("/api/") and path != "/api/health":
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录", "login": True}, 401)
            enter(bucket_of(u))
        # ---- 安装 / 更新 ----
        # 只有登录用户能触发下载、安装和卸载（这几个动作都会在本机起进程）。
        if path == "/api/update/download":
            self._json(start_update_download(force=bool(body.get("force"))))
            return
        if path == "/api/update/install":
            self._json(run_update_installer())
            return
        if path == "/api/uninstall":
            self._json(run_uninstaller())
            return
        if path == "/api/app/openfolder":
            try:
                os.startfile(APP_DIR)
                self._json({"ok": True})
            except Exception as e:
                self._json({"ok": False, "error": str(e)[:160]}, 500)
            return
        if path == "/api/stations/custom":
            u0 = self._user() or {}
            if body.get("user") and body.get("user") != u0.get("name"):
                return self._json({"ok": False, "error": "账号已切换"}, 409)
            items = body.get("stations") or []
            clean = []
            for it in items[:2000]:
                try:
                    lat = float(it.get("lat")); lon = float(it.get("lon"))
                except (TypeError, ValueError):
                    continue
                cc = str(it.get("country") or "CN").upper()
                if cc not in ("CN", "JP"):
                    cc = "CN"
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                clean.append({
                    "code": str(it.get("code") or "USR%03d" % (len(clean) + 1))[:24],
                    "name": str(it.get("name") or "自定义台站")[:40],
                    "country": cc,
                    "region": str(it.get("region") or "自定义")[:40],
                    "lat": round(lat, 3),
                    "lon": round(lon, 3),
                    "net": str(it.get("net") or "自定义")[:20],
                    "major": False,
                    "custom": True,
                })
            u = self._user() or {}
            save_custom(clean, u.get("name"))
            self._json({"ok": True, "count": len(clean)})
            return
        if path == "/api/gq/switch":
            # 用户手动指定 GQ 用哪台服务器（主 / 备用 / 自定义）
            if not gq_client:
                self._json({"ok": False, "error": "GQ 客户端未启动"})
                return
            try:
                res = gq_client.manual_switch(idx=body.get("idx"),
                                              role=body.get("role"))
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)[:120]})
                return
            publish()
            self._json(res)
            return
        if path == "/api/gq/auto":
            # 「自主切换」开关：关掉后只做故障切换，不主动择优/回主
            if not gq_client:
                self._json({"ok": False, "error": "GQ 客户端未启动"})
                return
            res = gq_client.set_auto(bool(body.get("auto", True)))
            publish()
            self._json(res)
            return
        if path == "/api/debug/eew":
            # 临时调试口：灌一条假 EEW 走真实链路（验证录屏/卡片联动用）。
            # kind=gq 的走 GQ 客户端的事件池（前端 eew_list 里 kind==='gq' 才认），
            # 其余进 JP/CN/TW 槽位。要登录才能灌。
            if not self._user():
                return self._json({"ok": False, "error": "未登录"}, 401)
            ev = dict(body.get("ev") or {})
            if not ev.get("country"):
                return self._json({"ok": False, "error": "缺 country"}, 400)
            for k, v in (("cancel", False), ("training", False), ("warn", False),
                         ("final", False), ("serial", 1), ("kind", ""),
                         ("source", "debug"), ("is_sea", False)):
                ev.setdefault(k, v)
            if ev.get("kind") == "gq":
                ev.setdefault("gq_live", True)
                ev.setdefault("event_id", ev.get("uid") or "DBG")
                try:
                    gq_client.CLIENT._keep(ev)
                except Exception as exc:
                    return self._json({"ok": False, "error": str(exc)[:120]}, 500)
            else:
                with LOCK:
                    _apply_eew(ev)
            publish()
            return self._json({"ok": True})
        if path == "/api/sim":
            self._sim(body)
            return
        if path == "/api/tsunami/sim":
            u = self._user()
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            level = str(body.get("level") or "forecast").lower()
            t = _drill_tsunami(level)
            if t is None:
                return self._json({"ok": False, "error": "未知的海啸演练级别"}, 400)
            prev = current_bucket()
            try:
                enter(bucket_of(u))
                with LOCK:
                    STATE["tsunami"] = t
            finally:
                enter(prev)
            publish()
            return self._json({"ok": True, "level": level})
        if path == "/api/game/new":
            # 猜震源游戏：和演练同一套时间轴，但真值由服务端随机生成，
            # 前端拿不到 lat/lon/mag/depth 真值（只下发 sim_true 供内部评分）。
            self._game_new(body)
            return
        if path == "/api/game/answer":
            self._game_answer(body)
            return
        if path == "/api/sim/speed":
            # 演练倍速（空格切换）。只认 1× 与 3×，避免前端传个 0.01 把时间轴拖死。
            try:
                v = float(body.get("speed", 1))
            except (TypeError, ValueError):
                v = 1.0
            STATE["sim_speed"] = 3.0 if v >= 2 else 1.0
            with LOCK:
                cur = STATE.get("sim")
                if cur:                       # 让前端立刻看到新倍速，不用等下一条报文
                    cur = dict(cur)
                    cur["speed"] = STATE.get("sim_speed") or 1.0
                    STATE["sim"] = cur
            publish()
            self._json({"ok": True, "speed": STATE.get("sim_speed") or 1.0})
            return
        if path == "/api/rec/pick":
            # 原生「选择文件夹」对话框：网页端的 file input 拿不到绝对路径，
            # 桌面版只能借系统的 FolderBrowserDialog（必须 STA 线程）。
            try:
                import subprocess as _sp
                ps = "Add-Type -AssemblyName System.Windows.Forms;$f=New-Object System.Windows.Forms.FolderBrowserDialog;$f.Description='\\u9009\\u62e9\\u5f55\\u5c4f\\u4fdd\\u5b58\\u76ee\\u5f55';$f.ShowNewFolderButton=$true;if($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK){Write-Output $f.SelectedPath}"
                out = _sp.run(["pow" + "ershell", "-NoProfile", "-STA", "-Command", ps],
                              capture_output=True, text=True, timeout=182)
                pth = [x.strip() for x in (out.stdout or "").splitlines() if x.strip()]
                pth = pth[-1] if pth else ""
                return self._json({"ok": bool(pth), "path": pth})
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)[:160]}, 500)
        if path == "/api/settings":
            st = body.get("settings")
            u0 = self._user() or {}
            if body.get("user") and body.get("user") != u0.get("name"):
                return self._json({"ok": False, "error": "账号已切换"}, 409)
            if isinstance(st, dict) and len(json.dumps(st)) < 200000:
                try:
                    u = self._user() or {}
                    path = user_file(u.get("name"), "settings.json") if u.get("name") else os.path.join(DATA_DIR, "settings.json")
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    tmp = path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(st, f, ensure_ascii=False)
                    os.replace(tmp, path)
                    self._json({"ok": True})
                except OSError:
                    self._json({"ok": False})
            else:
                self._json({"ok": False})
            return
        if path == "/api/mytokens":
            u = self._user() or {}
            name = u.get("name") or ""
            if not name:
                return self._json({"ok": False, "error": "未登录"}, 401)
            tok = str(body.get("jian") or "").strip()
            if tok.startswith("lk_"):
                # 邮件里发的是 lk_（一次性），连流要 rt_：这里当场换票，
                # 换成功只把 rt_ 存下来，用户下次不用再管
                rt2, err2 = sources.jian_exchange(tok)
                if not rt2:
                    return self._json({"ok": False, "error": err2 or "登录密钥换票失败"}, 400)
                tok = rt2
            elif tok and not tok.startswith("rt_"):
                return self._json(
                    {"ok": False,
                     "error": "密钥应为 lk_（登录密钥）或 rt_（长期令牌）"}, 400)
            if len(tok) > 400:
                return self._json({"ok": False, "error": "密钥过长"}, 400)
            try:
                apply_own_tokens(name, tok)
            except OSError as exc:
                return self._json({"ok": False, "error": "写入失败：%s" % exc}, 500)
            enter(bucket_of(u))
            publish()
            self._json({"ok": True, "own": bool(tok), "jian": _mask(tok)})
            return
        if path == "/api/srctokens":
            u = self._user() or {}
            if not u:
                return self._json({"ok": False, "error": "未登录"}, 401)
            patch = {k: body.get(k) for k in MACHINE_KEYS if k in body}
            if not patch:
                if "jian" in body:
                    return self._json(
                        {"ok": False,
                         "error": "Jian 密钥按账号存，请填在上面的「我的 Jian 密钥」那一栏"}, 400)
                return self._json({"ok": False, "error": "没有要改的项"}, 400)
            for k, v in patch.items():
                if len(str(v or "")) > 400:
                    return self._json({"ok": False, "error": "令牌过长"}, 400)
                if k == "seedlink" and v and ":" not in str(v):
                    return self._json(
                        {"ok": False, "error": "SeedLink 要填 host:port，例如 geofon.gfz-potsdam.de:18000"},
                        400)
            try:
                started = save_machine_tokens(patch)
            except OSError as exc:
                return self._json({"ok": False, "error": "写入失败：%s" % exc}, 500)
            # 共享令牌被非所有者改动要留痕：只打日志，不推给前端。
            who = u.get("name") or "?"
            for k, v in patch.items():
                print("[tokens] %s %s %s" % (who, "设置" if str(v or "") else "清除", k))
            return self._json({"ok": True, "machine": machine_tokens_state(),
                               "started": started})
        if path in ("/api/admin/users", "/api/admin/tokens",
                    "/api/admin/device", "/api/admin/machine"):
            me = self._user() or {}
            if not is_owner(me):
                # 非所有者连「有哪些人」都看不到，这里直接 403，不做任何 enumerate。
                return self._json({"ok": False, "error": "仅站点所有者可访问"}, 403)
            me_name = me.get("name") or ""
            if path == "/api/admin/machine":
                patch = {k: body.get(k) for k in MACHINE_KEYS if k in body}
                if not patch:
                    return self._json({"ok": False, "error": "没有要改的项"}, 400)
                for k, v in patch.items():
                    if len(str(v or "")) > 400:
                        return self._json({"ok": False, "error": "令牌过长"}, 400)
                try:
                    started = save_machine_tokens(patch)
                except OSError as exc:
                    return self._json({"ok": False, "error": "写入失败：%s" % exc}, 500)
                return self._json({"ok": True, "machine": machine_tokens_state(),
                                   "started": started})
            if path == "/api/admin/device":
                who = str(body.get("username") or "").strip()
                sid = str(body.get("id") or "").strip()
                if not who or not sid:
                    return self._json({"ok": False, "error": "缺少账号或设备 id"}, 400)
                if not auth.exists(who):
                    return self._json({"ok": False, "error": "账号不存在"}, 404)
                if sid == self._sid():
                    return self._json(
                        {"ok": False, "error": "这就是你正在用的这台，别把自己踢了"}, 400)
                ok = auth.revoke_device(who, sid)
                return self._json({"ok": ok, "kicked": 1 if ok else 0,
                                   "error": "" if ok else "这台设备已经不在了"}, 200)
            if path == "/api/admin/tokens":
                who = str(body.get("username") or "").strip()
                tok = str(body.get("jian") or "").strip()
                if tok and not tok.startswith("rt_"):
                    return self._json(
                        {"ok": False,
                         "error": "Jian 的密钥以 rt_ 开头；lk_ 是登录密钥，要先换票才能用"}, 400)
                if len(tok) > 400:
                    return self._json({"ok": False, "error": "密钥过长"}, 400)
                if not who:
                    return self._json(
                        {"ok": False,
                         "error": "Jian 密钥按账号存，必须指定用户名"}, 400)
                if not auth.exists(who):
                    return self._json({"ok": False, "error": "账号不存在"}, 404)
                try:
                    apply_own_tokens(who, tok)
                except OSError as exc:
                    return self._json({"ok": False, "error": "写入失败：%s" % exc}, 500)
                return self._json({"ok": True, "scope": who, "jian": _mask(tok)})

            act = str(body.get("action") or "")
            who = str(body.get("username") or "").strip()
            pwd = str(body.get("password") or "")
            try:
                if act == "create":
                    # 所有者模式：新号一律普通账号，只能管自己的数据源密钥。
                    nu = auth.create(who, pwd, False)
                    # 新号默认没有专属密钥，会落到共享档；桶按需在登录时建
                    return self._json({"ok": True, "user": nu})
                if act in ("password", "admin", "kick", "delete") and not who:
                    return self._json({"ok": False, "error": "缺少用户名"}, 400)
                if act == "password":
                    auth.set_password(who, pwd)
                    return self._json({"ok": True, "kicked": 1})
                if act == "admin":
                    # 升级到 v1.16 后不再有「管理员」，人员管理只认所有者账号。
                    return self._json(
                        {"ok": False,
                         "error": "现在只有站点所有者（%s）能管理账号，不再单独授予管理员" % OWNER},
                        400)
                if act == "kick":
                    if who == OWNER:
                        return self._json(
                            {"ok": False, "error": "站点所有者账号不能强制下线"}, 400)
                    return self._json({"ok": True, "kicked": auth.kick(who)})
                if act == "delete":
                    if who == me_name:
                        return self._json({"ok": False, "error": "不能删自己正在用的账号"}, 400)
                    if who == OWNER:
                        return self._json(
                            {"ok": False, "error": "站点所有者账号不能删除，否则没人能管账号了"}, 400)
                    auth.delete_user(who)
                    purge_user(who)
                    return self._json({"ok": True})
                return self._json({"ok": False, "error": "未知操作：%s" % act}, 400)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                return self._json({"ok": False, "error": "失败：%s" % exc}, 500)
        if path == "/api/sim/clear":
            with LOCK:
                STATE["sim"] = None
            publish()
            self._json({"ok": True})
            return
        if path == "/api/sound":
            self._sound(body)
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def _sound(self, body):
        """桌面版：用 winsound 播 wav，不受浏览器自动播放策略影响

        body: {"files": ["voice/quake.wav", ...], "prio": 0, "tag": "event", "ttl": 8}
        prio 越小越急（-1 试听 / 0 事件 / 1 台站）。每个 tag 各占一条独立音频实例：
        不同 tag 并行、互不排队；同一个 tag 的新请求顶掉旧的，不会两句人声叠着念。
        """
        if not HAVE_WINSOUND:
            self._json({"ok": False, "error": "no winsound"}, 501)
            return
        if str(body.get("tag") or "") == "stopst":
            _stop_station()
            self._json({"ok": True, "stopped": "st"})
            return
        names = body.get("files")
        if not isinstance(names, list):
            names = [body.get("file") or "builtin.wav"]
        try:
            prio = int(body.get("prio", 0))
        except (TypeError, ValueError):
            prio = 0
        try:
            ttl = float(body.get("ttl", 8))
        except (TypeError, ValueError):
            ttl = 8.0
        tag = str(body.get("tag") or "")[:12]
        paths = []
        for n in names[:6]:
            n = str(n)
            # 前端可能带 sounds/ 前缀，这里一并容忍
            n = re.sub(r"^/?sounds/", "", n)
            if not re.fullmatch(r"(\d{3}|builtin|voice/[a-z0-9-]+)\.wav", n):
                continue
            p = os.path.join(WEB_DIR, "sounds", n.replace("/", os.sep))
            if os.path.exists(p):
                paths.append(p)
        if not paths:
            self._json({"ok": False, "error": "missing"}, 404)
            return

        _snd_enqueue(paths, prio, tag, ttl)
        self._json({"ok": True, "count": len(paths), "prio": prio, "tag": tag})

    def _game_new(self, body):
        """开一局猜震源：服务端随机真值 → 走演练时间轴 → 前端只见测站反应。"""
        country = _norm_game_country(body.get("country", "JP"))
        base = random.choice(SIM_PRESETS[country])
        # 在预设点附近抖动，保证落在台网覆盖内（有站可摇），又不固定
        lat = round(base[1] + random.uniform(-1.6, 1.6), 3)
        lon = round(base[2] + random.uniform(-1.8, 1.8), 3)
        mag = round(random.uniform(5.5, 7.7), 1)
        depth = float(random.choice([8, 10, 12, 15, 18, 22, 28, 35, 45, 60]))
        uid = "g%d" % int(time.time() * 1000)
        try:
            place = place_of(lat, lon, country)
        except Exception:
            place = base[0]
        # 复用演练：把随机真值塞进 body，带 game_uid 让 _sim 走游戏分支
        b = {"country": country, "lat": lat, "lon": lon, "mag": mag,
             "depth": depth, "place": place}
        # _sim 内部会返回响应（带 game/country）；真值已存 GAME[uid] 供评分。
        self._sim(b, game_uid=uid)

    def _game_answer(self, body):
        """提交猜测：后端用真值算误差与得分，返回揭晓数据（含真值）。"""
        g = str(body.get("game", "")).strip()
        with GAME_LOCK:
            rec = GAME.get(g)
        if not rec:
            self._json({"ok": False, "error": "没有进行中的对局"}, 404)
            return
        truth = rec["truth"]
        try:
            glat = float(body.get("lat"))
            glon = float(body.get("lon"))
            gmag = float(body.get("mag"))
            gdep = float(body.get("depth"))
        except (TypeError, ValueError):
            self._json({"ok": False, "error": "答案参数错误"}, 400)
            return

        def hav(a, b, c, d):
            R = 6371.0
            p1, p2 = math.radians(a), math.radians(c)
            dp = math.radians(c - a); dl = math.radians(d - b)
            h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
            return 2 * R * math.asin(min(1.0, math.sqrt(h)))

        dist = hav(glat, glon, truth["lat"], truth["lon"])  # km
        dmag = abs(gmag - truth["mag"])
        ddep = abs(gdep - truth["depth"])
        # 评分：位置 50（150km 内线性）、震级 30（±1.5 内）、深度 20（±60km 内）
        s_loc = max(0.0, 50 * (1 - dist / 150.0))
        s_mag = max(0.0, 30 * (1 - dmag / 1.5))
        s_dep = max(0.0, 20 * (1 - ddep / 60.0))
        total = round(s_loc + s_mag + s_dep, 1)
        rank = ("S" if total >= 90 else "A" if total >= 75 else "B" if total >= 60
                else "C" if total >= 40 else "D")
        ans = {"lat": glat, "lon": glon, "mag": gmag, "depth": gdep}
        with GAME_LOCK:
            rec["answer"] = ans
            rec["result"] = {"score": total, "rank": rank,
                             "dist_km": round(dist, 1),
                             "dmag": round(dmag, 2), "ddep": round(ddep, 1),
                             "s_loc": round(s_loc, 1), "s_mag": round(s_mag, 1),
                             "s_dep": round(s_dep, 1)}
        self._json({"ok": True, "truth": truth, "answer": ans,
                    "result": rec["result"]})

    def _sim(self, body, game_uid=None):
        # 猜震源游戏：country 已由 _game_new 归一（JP/TW），直接用，别降级成 CN
        if game_uid:
            country = _norm_game_country(body.get("country", "JP"))
        else:
            country = "JP" if str(body.get("country", "CN")).upper() == "JP" else "CN"
        preset = random.choice(SIM_PRESETS[country])
        has_pos = body.get("lat") is not None and body.get("lon") is not None
        try:
            lat = float(body.get("lat") if has_pos else preset[1])
            lon = float(body.get("lon") if has_pos else preset[2])
            mag = float(body.get("mag", 6.0))
            depth = float(body.get("depth", 10))
        except (TypeError, ValueError):
            self._json({"ok": False, "error": "参数错误"}, 400)
            return
        is_game = bool(game_uid)
        # 地名必须跟坐标对得上：用户给了坐标就按坐标反查，只有用预设震源时才用预设名
        place = str(body.get("place") or "").strip()[:40]
        if not place:
            place = place_of(lat, lon, country) if has_pos else preset[0]
        now = time.time()
        uid = ("GAME-%s" % game_uid) if is_game else ("SIM-%d" % int(now * 1000))
        if is_game:
            # 真值只留服务端，评分时比对用；下发的前端事件里带的是估算解。
            with GAME_LOCK:
                GAME[game_uid] = {
                    "truth": {"lat": lat, "lon": lon, "mag": round(mag, 1),
                              "depth": round(depth, 1), "country": country,
                              "place": place},
                    "answer": None, "ts": now, "uid": uid,
                }
        # 起点只有「真值」，没有任何报——第一报要等台站真的摇起来（见 sim_sequence）。
        # 所以这里先挂一个 pending 对象：前端拿它显示「台站检测中」，
        # 不占主卡、不进警报列表、也不给镜头。
        ev = {
            "uid": uid,
            "country": country,
            "source": "sim",
            "source_name": "演练模式",
            "event_id": str(int(now)),
            "serial": 0,
            "origin_ts": now,
            "report_ts": 0,
            "sim_t": 0.0,
            "speed": STATE.get("sim_speed") or 1.0,
            "place": place,
            "lat": lat, "lon": lon, "depth": depth, "mag": round(mag, 1),
            "max_intensity": "—",
            "max_intensity_num": 0,
            "warn": True, "final": False, "cancel": False,
            "training": True, "is_sea": False, "areas": [],
            "pref_intensity": {},
            "title": "演练（非真实地震）",
            "pending": True,              # 还没到第一报：前端不要当成地震显示
            "isGame": is_game,            # 猜震源游戏：前端据此藏起所有线索
            "raw": {"sim": True, "target_mag": mag},
        }
        with LOCK:
            old_obs = STATE.get("obs")
            if old_obs and old_obs.get("sim"):
                STATE["obs"] = None
            # 上一场演练的 EEW 槽位先撤掉，免得新演练第一报之前还挂着旧卡
            prev = STATE["eew"].get(country)
            if prev and prev.get("source") == "sim":
                STATE["eew"][country] = None
            STATE["sim"] = ev
        publish()
        sim_true = {"lat": lat, "lon": lon, "depth": depth, "mag": mag}
        sim_bucket = current_bucket()

        def _run_sim():
            # 演练线程要绑回发起它的账号：它一直在读 STATE["sim"] 判断
            # 「这场演练还在不在」，桶错了会读到别人的演练直接退出。
            enter(sim_bucket)
            sim_sequence(uid, sim_true, country, place)

        threading.Thread(target=_run_sim, daemon=True).start()
        out = {"ok": True, "event": ev}
        if is_game:
            out["game"] = game_uid          # 前端拿它提交答案
            out["country"] = country
        self._json(out)

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        q = HUB.add(current_bucket())
        try:
            snapshot = "data: " + json.dumps(build_state(), ensure_ascii=False,
                                             separators=(",", ":")) + "\n\n"
            self.wfile.write(snapshot.encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                    self.wfile.write(msg.encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            HUB.drop(q)


def _read_tokens(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def load_tokens():
    """加载令牌。两类分开，各归各的：

    1. 机器级 `data/tokens.json` —— 只放 trem / eqsc / seedlink 这类
       「抓的是公开数据、谁跑都一样」的令牌，改一次全机生效。
    2. 账号级 `data/users/<账号>/tokens.json` —— 只放 jian 这种个人授权。
       密钥跟着账号走：同一账号在手机、电脑上登录用的都是它；换一个账号
       登录，用的就是那个账号自己的，绝不会沿用上一个的。

    老版本把 jian 放在机器级文件里，所有账号共用。启动时 migrated 会把
    那份 jian 分发给每个已有账号，再从机器级文件里删掉——否则以后新建的
    账号还会继承它。

    打包版：随 exe 内嵌的那份 tokens.json 会先复制到 exe 旁边再读，
    用户改旁边这份就能换令牌，不用重新打包。"""
    shared = _read_tokens(_data_file("tokens.json"))
    shared.pop("jian", None)          # jian 不属于这台机器，只属于账号
    sources.set_tokens(shared, "")
    with _BUCKET_LOCK:
        BUCKETS.setdefault("", _blank_state())
    # 每个账号都有自己的一桶，不管有没有配密钥——桶是它的界面状态，
    # 不是「有密钥才给」的奖励。
    try:
        names = auth.usernames()
    except Exception:
        names = []
    for name in names:
        sources.set_tokens(_read_tokens(user_file(name, "tokens.json")), name)
        with _BUCKET_LOCK:
            BUCKETS.setdefault(name, _blank_state())
    refresh_own_tokens()


def migrate_shared_jian():
    """一次性迁移：把机器级文件里的 jian 分发给每个已有账号。

    为什么要迁：v1.13 之前所有账号共用机器级那一把 jian，直接删掉会让
    所有人当场收不到预警。分发之后它们各自持有一份副本，从此各改各的；
    机器级文件里的 jian 立刻删掉，避免以后新建账号又继承。

    返回受影响的账号数。
    """
    path = _data_file("tokens.json")
    cur = _read_tokens(path)
    tok = str(cur.get("jian") or "").strip()
    if not tok:
        return 0
    n = 0
    try:
        names = auth.usernames()
    except Exception:
        names = []
    for name in names:
        p = user_file(name, "tokens.json")
        if os.path.exists(p):
            continue
        try:
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"jian": tok}, f, ensure_ascii=False)
            n += 1
        except OSError:
            pass
    cur.pop("jian", None)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass
    return n


def _jian_rt(profile=""):
    key = ("jian@" + profile) if profile else "jian"
    return SRC_RUNTIME.setdefault(key, {
        "ok": None, "err": None, "latency_ms": 0, "last_ok_ts": 0,
        "last_ok_str": "", "errors_total": 0, "last_err_ts": 0,
        "has_data": False, "lat_hist": [],
    })


def jian_alive(profile=""):
    """Jian 是推送流：延迟就是「服务端发出 → 我们收到」的几十毫秒，
    比 HTTP 轮询（RTT + poll 间隔）先天快一个数量级。这里记 25ms 名义值，
    让它有资格参与「延迟最低源」的竞争，而不是因为比不了 RTT 被排除在外。"""
    prev = current_bucket()
    try:
        enter(profile)
        rt = _jian_rt(profile)
        hist = rt.setdefault("lat_hist", [])
        hist.append(25)
        del hist[:-5]
        rt.update({
            "ok": True, "err": None, "latency_ms": 25,
            "last_ok_ts": time.time(),
            "last_ok_str": time.strftime("%H:%M:%S"),
            "has_data": True,
        })
    finally:
        enter(prev)


def jian_on_event(msg, profile=""):
    """Jian 推来的预警。有专属令牌的账号只写自己的桶，
    别人的界面不会出现这条事件（这正是「各管各的」的意思）。"""
    if str(msg.get("type") or "") != "jma-eew":
        return
    ev = sources.norm_jian_eew(msg.get("Data") or {})
    if not ev:
        return
    prev = current_bucket()
    try:
        enter(profile)
        with LOCK:
            ok = _apply_eew(ev)
        if ok:
            publish(only=profile)
    finally:
        enter(prev)


# 连接按「密钥」而不是按「账号」管理：
#   JIAN_FEEDS = {rt_…: JianFeed}
# 因为同一个 rt_ 连两条 WebSocket，服务端会认为是异常客户端（实测会直接
# 把账号封掉：{"code":4006,"error":"account_banned"}）。所以两个账号就算
# 填了同一把密钥，也只开一条连接，事件同时写进这两个账号的桶。
JIAN_FEEDS = {}
_JIAN_LOCK = threading.Lock()


class _Pending:
    """占位：连接正在建立。防止并发调用 ensure_jian 时开出两条。"""
    alive = True


def jian_profiles(tok):
    """当前所有用这把 Jian 密钥的档案（含 "" 机器档）。"""
    tok = str(tok or "").strip()
    if not tok:
        return []
    out = []
    for p, d in list(sources.TOKEN_SETS.items()):
        try:
            if str((d or {}).get("jian") or "").strip() == tok:
                out.append(p)
        except Exception:
            continue
    return out


def ensure_jian(profile=""):
    """确保这把密钥有一条长连接在跑（已经有就不重复起）。"""
    tok = str(sources.tokens(profile).get("jian") or "").strip()
    if not tok:
        return
    with _JIAN_LOCK:
        if JIAN_FEEDS.get(tok) is not None:
            return
        JIAN_FEEDS[tok] = _Pending()
    threading.Thread(target=jian_loop, args=(tok,), daemon=True).start()


def stop_jian(profile=""):
    """停掉这个账号用的连接；还有别的账号用同一把密钥时不能断。"""
    tok = str(sources.tokens(profile).get("jian") or "").strip()
    if not tok:
        return
    others = [p for p in jian_profiles(tok) if p != profile]
    if others:
        return                     # 同一个密钥还有人在用，连接留着
    with _JIAN_LOCK:
        f = JIAN_FEEDS.pop(tok, None)
    if f is not None:
        try:
            f.alive = False
        except Exception:
            pass


def restart_jian(profile=""):
    """换了密钥：先断旧流（确认没人共用），重新读令牌，再起新流。"""
    stop_jian(profile)
    p = user_file(profile, "tokens.json") if profile else _data_file("tokens.json")
    sources.set_tokens(_read_tokens(p), profile)
    with _BUCKET_LOCK:
        BUCKETS.setdefault(profile, _blank_state())
    ensure_jian(profile)


def apply_own_tokens(name, tok):
    """保存 / 清除某个账号的 Jian 密钥，让连接和界面立刻跟上，不用重启。

    清除（tok 为空）只删这个账号自己那份密钥，**不会回落到别处**——
    既不用别的账号的，也不用这台机器上曾经配过的那把。代价是这个账号
    从此没有 Jian 那一路预警，换来的是「换号绝不沿用上一个号的密钥」。
    """
    p = user_file(name, "tokens.json")
    if tok:
        os.makedirs(user_dir(name), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"jian": tok}, f, ensure_ascii=False)
    else:
        try:
            os.remove(p)
        except OSError:
            pass
    refresh_own_tokens()
    if tok:
        restart_jian(name)
    else:
        stop_jian(name)
        # 内存里那份也要清掉，否则 has_token 还认为「有密钥」，
        # 面板会一直显示「初始化中」而不是「待授权」。
        sources.set_tokens({}, name)
        SRC_RUNTIME.pop("jian@" + name, None)
        # 桶留着（公开源还往这里写），但里面来自 Jian 的旧预警要清掉，
        # 否则会出现「密钥已经删了，界面上还挂着那条预警」。
        with _BUCKET_LOCK:
            BUCKETS[name] = _blank_state()
    prev = current_bucket()
    try:
        enter(name)
        refresh_sources_meta()
        publish(only=name)
    finally:
        enter(prev)


def _mask(tok):
    t = str(tok or "")
    if not t:
        return ""
    if len(t) <= 10:
        return t[:3] + "****"
    return t[:6] + "****" + t[-4:]


def purge_user(name):
    """删号后清干净：专属密钥、Jian 流、状态桶、运行时统计、账号目录。

    漏掉任何一样都会留个永不再更新的死桶在内存里，或者下次同名账号
    注册时莫名继承上一任的密钥。
    """
    stop_jian(name)
    with _BUCKET_LOCK:
        BUCKETS.pop(name, None)
    OWN_TOKENS.pop(name, None)
    SRC_RUNTIME.pop("jian@" + name, None)
    sources.set_tokens({}, name)
    shutil.rmtree(_user_path(name), ignore_errors=True)


# 机器级令牌：抓的是「谁跑都一样的公开数据」，属于这台机器，不属于某个账号。
# jian 不在其中——它是个人授权，只存 data/users/<账号>/tokens.json。
MACHINE_KEYS = ("trem", "eqsc", "seedlink")
_MACHINE_LABEL = {
    "trem": "TREM-Net 台湾即时震度",
    "eqsc": "EQSC 日本气象厅速报",
    "seedlink": "SeedLink 波形流",
}


def machine_tokens_state():
    d = _read_tokens(_data_file("tokens.json"))
    out = {}
    for k in MACHINE_KEYS:
        v = str(d.get(k) or "").strip()
        out[k] = {"set": bool(v), "mask": _mask(v) if v else "",
                  "label": _MACHINE_LABEL.get(k, k)}
    return out


def refresh_all_buckets():
    """每个账号桶的数据源面板各算一遍（has_token 依赖于桶里的令牌档案）。"""
    prev = current_bucket()
    try:
        for name in bucket_names():
            enter(name)
            refresh_sources_meta()
    finally:
        enter(prev)


def save_machine_tokens(patch):
    """改机器级令牌：值非空就写入，空字符串就删掉。写文件后立刻生效。

    不认识的键一律忽略（防止把 jian 又写回机器级，那是账号级的东西）。
    """
    path = _data_file("tokens.json")
    cur = _read_tokens(path)
    for k, v in (patch or {}).items():
        if k not in MACHINE_KEYS:
            continue
        v = str(v or "").strip()
        if v:
            cur[k] = v
        else:
            cur.pop(k, None)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    sources.set_tokens(cur, "")
    started = start_pending_sources()
    refresh_all_buckets()
    publish()
    return started


def admin_overview(my_sid=""):
    """账号面板的数据：每个账号是谁、用什么密钥、在线几台设备、都是哪几台。"""
    rows = []
    for u in auth.list_all():
        name = u["name"]
        tok = str(_read_tokens(user_file(name, "tokens.json")).get("jian") or "")
        rt = _jian_rt(name)
        try:
            devs = auth.devices(name)
        except Exception:
            devs = []
        for d in devs:
            d["me"] = bool(my_sid) and d.get("id") == my_sid
        rows.append({
            "name": name,
            "admin": bool(u["admin"]),
            "owner": name == OWNER,
            "created": u["created"],
            "last_login": u["last_login"],
            "sessions": len(devs) or u["sessions"],
            "token": _mask(tok),
            "source": "own" if tok else "none",
            "jian_ok": rt.get("ok"),
            "jian_err": (rt.get("err") or "")[:160],
            "devices": devs,
        })
    return {"ok": True, "users": rows,
            "owner": OWNER,
            "machine": machine_tokens_state(),
            "version": VERSION}


def jian_loop(tok):
    """一条 WebSocket 服务这把密钥背后的所有档案（通常就一个账号）。"""
    def note(msg):
        """把连接失败写回各账号自己的面板。

        JianFeed 的 log 里混了正常日志（「已连」）和错误，只挑错误标状态，
        否则连上之后每帧都会把源标成异常。
        """
        text = str(msg)
        if not any(k in text for k in ("断开", "连不上", "失败", "出错", "close")):
            return
        for profile in (jian_profiles(tok) or [""]):
            prev = current_bucket()
            try:
                enter(profile)
                rt = _jian_rt(profile)
                rt.update({"ok": False, "err": text[:200],
                           "last_err_ts": time.time(),
                           "errors_total": (rt.get("errors_total") or 0) + 1})
                publish(only=profile)
            finally:
                enter(prev)

    def on_event(msg):
        for profile in (jian_profiles(tok) or [""]):
            jian_on_event(msg, profile)

    def on_alive():
        for profile in (jian_profiles(tok) or [""]):
            jian_alive(profile)

    feed = sources.JianFeed(tok, "/jma-eew",
                            on_event=on_event, on_alive=on_alive, log=note)
    with _JIAN_LOCK:
        JIAN_FEEDS[tok] = feed
    try:
        feed.run()
    finally:
        with _JIAN_LOCK:
            if JIAN_FEEDS.get(tok) is feed:
                JIAN_FEEDS.pop(tok, None)


# ---------------- 网盘备份（WebDAV，录像 webm 自动上传） ----------------
# 推荐坚果云：地址 https://dav.jianguoyun.com.cn/dav/ + 注册邮箱 + 应用密码
# （坚果云网页版 → 账户信息 → 安全选项 → 添加应用密码，别用登录密码）。
# 配置存 data\cloud.json；上传清单存 data\cloud_upload.json，失败的下次启动补传。

_CLOUD_LOCK = threading.Lock()
_CLOUD_Q = queue.Queue()
_CLOUD_MAN = None  # 文件名 -> {"ok":bool,"ts":int,"size":int,"err":str}
_CLOUD_SYNCING = False
_CLOUD_STATE = {"ok": 0, "fail": 0, "last": "", "err": "", "busy": False}


def _cloud_cfg():
    try:
        with open(os.path.join(DATA_DIR, "cloud.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _cloud_cfg_save(cfg):
    p = os.path.join(DATA_DIR, "cloud.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    os.replace(tmp, p)


def _cloud_manifest():
    global _CLOUD_MAN
    if _CLOUD_MAN is None:
        try:
            with open(os.path.join(DATA_DIR, "cloud_upload.json"), encoding="utf-8") as f:
                _CLOUD_MAN = json.load(f)
        except (OSError, ValueError):
            _CLOUD_MAN = {}
        if not isinstance(_CLOUD_MAN, dict):
            _CLOUD_MAN = {}
    return _CLOUD_MAN


def _cloud_man_save():
    try:
        p = os.path.join(DATA_DIR, "cloud_upload.json")
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_cloud_manifest(), f, ensure_ascii=False)
        os.replace(tmp, p)
    except OSError:
        pass


def _dav_request(method, url, cfg, body=None, timeout=120):
    """一次 WebDAV 请求，返回 (http_code, 错误串)；2xx 视为成功。"""
    import base64
    req = urllib.request.Request(url, data=body, method=method)
    tok = base64.b64encode(("%s:%s" % (cfg.get("user", ""), cfg.get("pass", "")))
                           .encode("utf-8")).decode("ascii")
    req.add_header("Authorization", "Basic " + tok)
    req.add_header("User-Agent", "ZhenXianEEW/%s" % VERSION)
    if body is not None:
        req.add_header("Content-Type", "application/octet-stream")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(64)
            return r.getcode(), ""
    except Exception as e:
        return getattr(e, "code", 0), str(e)[:160]


def _dav_url_for(cfg, name):
    base = (cfg.get("url") or "").rstrip("/") + "/"
    folder = (cfg.get("folder") or "").replace("\\", "/").strip("/")
    segs = [urllib.parse.quote(p, safe="") for p in folder.split("/") if p]
    if name:
        segs.append(urllib.parse.quote(name, safe=""))
    return base + "/".join(segs)


def _dav_mkdirs(cfg, folder):
    """逐段 MKCOL 建远程目录；已存在（405/301）不算错。"""
    base = (cfg.get("url") or "").rstrip("/") + "/"
    cur = base
    for seg in [p for p in (folder or "").replace("\\", "/").split("/") if p]:
        cur += urllib.parse.quote(seg, safe="") + "/"
        code, err = _dav_request("MKCOL", cur, cfg, body=b"")
        if code not in (200, 201, 301, 405, 409):
            return False, "建目录失败 HTTP %s %s" % (code, err)
    return True, ""


def _cloud_upload_one(path, cfg):
    name = os.path.basename(path)
    if not cfg.get("enabled"):
        return False, "未启用网盘备份"
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        return False, "读不到文件：%s" % e
    ok, err = _dav_mkdirs(cfg, cfg.get("folder") or "震线EEW")
    if not ok:
        return False, err
    code, err = _dav_request("PUT", _dav_url_for(cfg, name), cfg, body=data)
    if code in (200, 201, 204):
        return True, ""
    return False, "上传失败 HTTP %s %s" % (code, err)


def _cloud_record(name, ok, size, err=""):
    man = _cloud_manifest()
    man[name] = {"ok": bool(ok), "ts": int(time.time()),
                 "size": int(size or 0), "err": str(err)[:120]}
    if ok:
        _CLOUD_STATE["ok"] += 1
    else:
        _CLOUD_STATE["fail"] += 1
        _CLOUD_STATE["err"] = str(err)[:160]
    _CLOUD_STATE["last"] = name
    _cloud_man_save()


def _cloud_worker():
    while True:
        path = _CLOUD_Q.get()
        if not path:
            continue
        try:
            ok, err = _cloud_upload_one(path, _cloud_cfg())
            sz = os.path.getsize(path) if os.path.exists(path) else 0
            _cloud_record(os.path.basename(path), ok, sz, err)
        except Exception as e:
            _cloud_record(os.path.basename(path or "?"), False, 0, str(e))


def _cloud_enqueue(path):
    if _cloud_cfg().get("enabled"):
        _CLOUD_Q.put(path)


def _cloud_rec_dirs():
    dirs = [os.path.join(DATA_DIR, "recordings")]
    rd = (_load_settings().get("recDir") or "").strip()
    if rd and os.path.isdir(rd) and rd not in dirs:
        dirs.append(rd)
    return dirs


def _cloud_catchup():
    """把录像目录里还没传成功过的 webm 补传一遍，返回成功条数。"""
    global _CLOUD_SYNCING
    with _CLOUD_LOCK:
        if _CLOUD_SYNCING:
            return -1
        _CLOUD_SYNCING = True
    try:
        cfg = _cloud_cfg()
        if not cfg.get("enabled"):
            return 0
        man = _cloud_manifest()
        n = 0
        for d in _cloud_rec_dirs():
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for fn in names:
                if not fn.lower().endswith(".webm"):
                    continue
                rec = man.get(fn)
                if rec and rec.get("ok"):
                    continue
                p = os.path.join(d, fn)
                ok, err = _cloud_upload_one(p, _cloud_cfg())
                _cloud_record(fn, ok, os.path.getsize(p), err)
                if ok:
                    n += 1
                time.sleep(0.5)  # 温和点，别把网盘打爆
        return n
    finally:
        with _CLOUD_LOCK:
            _CLOUD_SYNCING = False


def _cloud_test(cfg):
    """连通性测试：建目录 → 写测试文件 → 删掉。"""
    if not cfg.get("url", "").lower().startswith(("http://", "https://")):
        return False, "地址要以 http(s):// 开头"
    ok, err = _dav_mkdirs(cfg, cfg.get("folder") or "震线EEW")
    if not ok:
        return False, err
    url = _dav_url_for(cfg, "震线连接测试.txt")
    code, err = _dav_request("PUT", url, cfg,
                             body="震线 EEW 连接测试，可删除。".encode("utf-8"))
    if code not in (200, 201, 204):
        return False, "写入失败 HTTP %s %s（账号或应用密码不对？）" % (code, err)
    _dav_request("DELETE", url, cfg)
    return True, ""


# ---------------- 息屏守夜：录屏期间别让系统睡死 ----------------
# 录屏跑在浏览器里，系统一进睡眠就全停。这里只申请「系统保持唤醒」
# （ES_SYSTEM_REQUIRED），显示器照常可以熄——人出门省电，地震来了照样录。
# SetThreadExecutionState 是线程级的：必须在同一条活着的线程里定期续期。
_AWAKE = {"on": False}


def _awake_loop():
    import ctypes
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    try:
        while _AWAKE["on"]:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            time.sleep(30)
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:
        _AWAKE["on"] = False


def set_awake(on):
    """开/关守夜。返回当前状态；重复调用是幂等的。"""
    on = bool(on)
    if on and not _AWAKE["on"]:
        _AWAKE["on"] = True
        threading.Thread(target=_awake_loop, daemon=True).start()
    elif not on and _AWAKE["on"]:
        _AWAKE["on"] = False      # 续期线程下一轮自己清掉 ES_CONTINUOUS
    return _AWAKE["on"]


# ---------------- 整窗录制：直接抓应用窗口的像素 ----------------
# 浏览器里的 MediaRecorder 只能录画布，录不到 DOM 卡片；这里用 Win32 的
# PrintWindow(PW_RENDERFULLCONTENT) 抓整个窗口（实测 WebView2 能拿到真画面），
# 转成 JPEG 由前端拉走、合进同一路 MediaRecorder——录像就和屏幕上一模一样。
# 显示器熄灭时抓到的是黑帧，所以前端启动前会先问 /api/rec/win/start，
# 返回 display_off 就退回「只录地图」。
_WINREC = {"on": False, "thread": None, "jpg": b"", "at": 0.0,
           "err": "", "w": 0, "h": 0, "hwnd": 0, "frames": 0, "bright": 0.0}


def _find_app_window():
    import ctypes
    import ctypes.wintypes as wt
    user32 = ctypes.windll.user32
    hits = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        n = user32.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            t = buf.value
            # 最小化的窗口也要收：PrintWindow 抓最小化窗口是空白，
            # 起录时会先把它还原（见 winrec_start），否则人最小化着就永远录不到
            if ("震线" in t or "EEW" in t) and "GDI+" not in t and user32.IsWindowVisible(hwnd):
                hits.append((int(hwnd), t))
        return True

    try:
        user32.EnumWindows(cb, 0)
    except Exception:
        pass
    return hits[0] if hits else (0, "")


def _display_on():
    """主显示器是不是亮着（灭屏时整窗捕获只会得到黑帧）。"""
    import ctypes
    try:
        k = ctypes.windll.kernel32
        h = k.CreateFileW("\\\\.\\DISPLAY1", 0, 3, None, 3, 0, None)
        if h in (None, -1, 0xFFFFFFFFFFFFFFFF):
            return True
        on = ctypes.c_int(0)
        ok = k.GetDevicePowerState(h, ctypes.byref(on))
        k.CloseHandle(h)
        return (not ok) or bool(on.value)
    except Exception:
        return True


def _grab_window_bgra(hwnd, w, h):
    """PrintWindow 抓一帧，返回 BGRA 原始字节（失败返回 None）。"""
    import ctypes
    import ctypes.wintypes as wt
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    hdc = user32.GetWindowDC(hwnd)
    if not hdc:
        return None
    mdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mdc, bmp)
    ok = user32.PrintWindow(hwnd, mdc, 2)      # PW_RENDERFULLCONTENT

    class BIH(ctypes.Structure):
        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                    ("biPlanes", wt.WORD), ("biBitCount", wt.WORD),
                    ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                    ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                    ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]

    bi = BIH()
    bi.biSize = ctypes.sizeof(BIH)
    bi.biWidth = w
    bi.biHeight = -h
    bi.biPlanes = 1
    bi.biBitCount = 32
    buf = ctypes.create_string_buffer(w * h * 4)
    got = gdi32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    gdi32.SelectObject(mdc, old)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mdc)
    user32.ReleaseDC(hwnd, hdc)
    if not ok or not got:
        return None
    return buf.raw


def _winrec_loop():
    import io
    import ctypes
    import ctypes.wintypes as wt
    try:
        from PIL import Image
    except ImportError:
        _WINREC["err"] = "缺少 Pillow（整窗录制需要 PIL 编码 JPEG）"
        _WINREC["on"] = False
        return
    user32 = ctypes.windll.user32
    interval = 1.0 / 12
    last_rect = (0, 0)
    while _WINREC["on"]:
        t0 = time.time()
        try:
            if not _WINREC["hwnd"] or not user32.IsWindow(_WINREC["hwnd"]):
                hwnd, _t = _find_app_window()
                _WINREC["hwnd"] = hwnd
            hwnd = _WINREC["hwnd"]
            if not hwnd:
                _WINREC["err"] = "找不到应用窗口"
                time.sleep(0.5)
                continue
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)      # SW_RESTORE：最小化了就还原，不然抓到的是空框
                time.sleep(0.2)
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w < 50 or h < 50:
                time.sleep(0.3)
                continue
            if (w, h) != last_rect:             # 尺寸变了重建画布由前端处理，这里只记
                last_rect = (w, h)
                _WINREC["w"], _WINREC["h"] = w, h
            raw = _grab_window_bgra(hwnd, w, h)
            if raw:
                # 亮度抽样：刚还原/刚唤醒时 WebView2 会先给几帧黑图，
                # 起录要等画面真的出来（见 winrec_start）
                step = 4 * 64
                lum = 0.0
                n = 0
                for i in range(0, len(raw) - 3, step):
                    lum += raw[i] + raw[i + 1] + raw[i + 2]
                    n += 1
                _WINREC["bright"] = (lum / max(1, n)) / 3.0
                im = Image.frombuffer("RGB", (w, h), raw, "raw", "BGRX", 0, 1)
                bio = io.BytesIO()
                im.save(bio, "JPEG", quality=72, optimize=False)
                _WINREC["jpg"] = bio.getvalue()
                _WINREC["at"] = time.time()
                _WINREC["frames"] += 1
                _WINREC["err"] = ""
        except Exception as e:
            _WINREC["err"] = str(e)[:160]
        dt = time.time() - t0
        if dt < interval:
            time.sleep(interval - dt)


def winrec_start():
    if _WINREC["on"]:
        return {"ok": True, "w": _WINREC["w"], "h": _WINREC["h"]}
    if not _display_on():
        return {"ok": False, "display_off": True,
                "error": "显示器已熄灭，整窗录制抓不到画面"}
    hwnd, title = _find_app_window()
    if not hwnd:
        return {"ok": False, "error": "找不到应用窗口（标题里没有「震线」）"}
    try:
        import ctypes
        if ctypes.windll.user32.IsIconic(hwnd):
            ctypes.windll.user32.ShowWindow(hwnd, 9)   # SW_RESTORE：最小化时先还原
            time.sleep(0.35)
    except Exception:
        pass
    _WINREC.update({"on": True, "hwnd": hwnd, "jpg": b"", "at": 0.0,
                    "err": "", "frames": 0, "w": 0, "h": 0, "bright": 0.0})
    _WINREC["thread"] = threading.Thread(target=_winrec_loop, daemon=True)
    _WINREC["thread"].start()
    # 等画面真的出来：刚还原的 WebView2 会先吐几帧黑图，拿黑图当「成功」
    # 会让整段录像从黑屏开始，所以按亮度筛，最多等 6 秒
    deadline = time.time() + 6
    while time.time() < deadline:
        if _WINREC["jpg"] and _WINREC["bright"] > 8:
            break
        time.sleep(0.12)
    if not _WINREC["jpg"] or _WINREC["bright"] <= 8:
        _WINREC["on"] = False
        return {"ok": False, "error": _WINREC["err"] or "窗口画面是黑的（可能刚还原，稍后再试）"}
    return {"ok": True, "w": _WINREC["w"], "h": _WINREC["h"]}


def winrec_stop():
    _WINREC["on"] = False
    return {"ok": True, "frames": _WINREC["frames"]}


def boot(host="127.0.0.1", port=8765, tls_cert=None, tls_key=None):
    """起数据源线程 + HTTP(S) 服务，返回 server 对象（不阻塞）"""
    auth.init(os.path.join(DATA_DIR, "users.db"))
    os.makedirs(DATA_DIR, exist_ok=True)
    migrated = migrate_shared_jian()
    if migrated:
        print("[eew] 已把机器级 Jian 密钥分发给 %d 个账号（此后各账号独立）" % migrated)
    load_tokens()
    # 每个桶的数据源面板状态不一样（取决于该账号有没有自己的令牌），逐个初始化
    for name in bucket_names():
        enter(name)
        refresh_sources_meta()
    enter("")
    for src in sources.SOURCES:
        if not sources.has_token(src):
            continue                      # 需要授权又没令牌 → 不起线程
        if src.get("id") == "jian" or src.get("wip"):
            continue                      # Jian 走 WebSocket 长连接；wip 的还没实现
        start_source(src)
    # 每个持有 Jian 令牌的档案各起一条流：共享档一条，各账号自己的档各一条。
    # 它们各自写各自的状态桶，互不可见。
    for prof in list(sources.TOKEN_SETS):
        ensure_jian(prof)
    if gq_client:
        gq_client.start(publish)
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=primary_loop, daemon=True).start()
    threading.Thread(target=kmoni_loop, daemon=True).start()
    # 网盘备份：上传工作线程 + 启动后延迟补传没传成功的录像
    threading.Thread(target=_cloud_worker, daemon=True).start()
    try:
        bili.init()
    except Exception:
        pass
    try:
        _src_off_load()
    except Exception:
        pass
    try:
        threading.Thread(target=migrate_lk_tokens, daemon=True).start()
    except Exception:
        pass
    _t = threading.Timer(20.0, _cloud_catchup)
    _t.daemon = True
    _t.start()
    srv = Server((host, port), Handler)
    srv.daemon_threads = True
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_cert, tls_key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        print("HTTPS 已启用：%s:%d" % (host, port))
    return srv


# 不需要 WebView 的窗口方案：拿系统里装好的 Edge / Chrome 的 --app 模式开一个
# 没地址栏、没标签页的窗口，看起来和桌面应用一样，但完全不依赖 WebView2 运行时。
BROWSER_CANDIDATES = [
    r"C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
    r"C:/Program Files/Microsoft/Edge/Application/msedge.exe",
    r"C:/Program Files/Google/Chrome/Application/chrome.exe",
    r"C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
]


def find_browser():
    for exe in BROWSER_CANDIDATES:
        try:
            if exe and os.path.exists(exe):
                return exe
        except Exception:
            continue
    return ""


def open_app_window(url, exe=None, dry=False):
    """用 Edge/Chrome 的 --app 模式开窗；找不到浏览器就退回默认浏览器。

    返回实际用的可执行文件路径（空字符串表示退回了默认浏览器）。
    """
    exe = exe if exe is not None else find_browser()
    if not exe:
        if not dry:
            webbrowser.open(url)
        return ""
    if dry:
        return exe
    import subprocess as _sp
    # --window-size 只是首窗大小，用户拖过之后浏览器会记住
    _sp.Popen([exe, "--app=" + url, "--window-size=1520,940",
               "--no-first-run", "--no-default-browser-check",
               # 息屏/遮挡时不降频，录屏才能继续出帧
               "--disable-background-timer-throttling",
               "--disable-backgrounding-occluded-windows",
               "--disable-renderer-backgrounding",
               "--disable-features=CalculateNativeWinOcclusion"],
              stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
    return exe


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--app", action="store_true",
                    help="用 Edge/Chrome 的 --app 模式开无边框窗口（不依赖 WebView2）")
    ap.add_argument("--tls-cert", help="HTTPS 证书（PEM）；与 --tls-key 一起用")
    ap.add_argument("--tls-key", help="HTTPS 私钥（PEM）")
    args = ap.parse_args()

    scheme = "https" if (args.tls_cert and args.tls_key) else "http"
    local_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = "%s://%s:%d/" % (scheme, local_host, args.port)
    srv = boot(args.host, args.port, args.tls_cert, args.tls_key)
    print("=" * 56)
    print("  震线 EEW · 中日地震预警监视台  v%s" % VERSION)
    print("  %s" % url)
    print("  数据源：日本气象厅 / 中国地震台网 / 中国地震预警 / GlobalQuake")
    print("  按 Ctrl+C 退出")
    print("=" * 56)
    if not args.no_browser:
        if args.app:
            b = open_app_window(url, dry=True)
            print("  窗口：%s" % (("浏览器 app 模式 · " + os.path.basename(b)) if b
                                 else "没找到 Edge/Chrome，用默认浏览器打开"))
            threading.Timer(1.0, lambda: open_app_window(url, exe=b or None)).start()
        else:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    except Exception:
        traceback.print_exc()


if __name__ == "__main__":
    main()
