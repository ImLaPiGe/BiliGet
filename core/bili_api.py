# -*- coding: utf-8 -*-
"""Bilibili 数据接口层：URL 解析、收藏夹/合集/系列/UP主枚举、WBI 签名。

只依赖 requests。所有请求带浏览器 UA + Referer，可选 cookies（Netscape 格式）。
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import re
import time
import urllib.parse
from pathlib import Path

import requests

# 注意：B 站会对过旧的浏览器 UA 直接返回 412。Chrome 126 已会被拦，
# 所以这里用较新的版本号；UA 轮换在 _get() 里做，遇到 412 自动换下一个。
UAS = [
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
     "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
     "Gecko/20100101 Firefox/133.0"),
]
UA = UAS[0]

# WBI mixin key 置换表（B 站前端固定常量）
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]


class BiliError(Exception):
    """接口返回非 0 code 或网络失败。"""


def _strip_bad(text: str) -> str:
    return "".join(ch for ch in str(text) if ch not in "!'()*")


class BiliClient:
    def __init__(self, cookie_file: Path | None = None, timeout: int = 20):
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        self.cookie_file = cookie_file if cookie_file and Path(cookie_file).exists() else None
        if self.cookie_file:
            jar = http.cookiejar.MozillaCookieJar(str(self.cookie_file))
            jar.load(ignore_discard=True, ignore_expires=True)
            self.s.cookies = jar  # type: ignore[assignment]
        self._wbi: tuple[str, str] | None = None
        self._wbi_at = 0.0
        self._last_req = 0.0

    # ---------------- 基础请求 ----------------
    def _get(self, url: str, params: dict | None = None, *, wbi: bool = False,
             tries: int = 5) -> dict:
        raw_params = dict(params or {})
        params = self.sign(dict(raw_params)) if wbi else raw_params
        last = "unknown"
        ua_slot = 0
        for attempt in range(tries):
            try:
                # 每次请求之间留一点间隔，批量解析时避免触发风控
                gap = time.time() - self._last_req
                if 0 < gap < 0.25:
                    time.sleep(0.25 - gap)
                self._last_req = time.time()

                r = self.s.get(url, params=params, timeout=self.timeout)
                if r.status_code == 412:
                    # UA 太旧也会 412，换一个再试
                    ua_slot = (ua_slot + 1) % len(UAS)
                    self.s.headers["User-Agent"] = UAS[ua_slot]
                    last = "HTTP 412 被风控（已切换 UA 重试）"
                    time.sleep(1.5 * (attempt + 1))
                    if wbi:
                        params = self.sign(dict(raw_params))
                    continue
                if r.status_code != 200:
                    last = f"HTTP {r.status_code}"
                    time.sleep(2 * (attempt + 1))
                    if wbi:
                        params = self.sign(dict(raw_params))
                    continue
                data = r.json()
                code = data.get("code")
                if code == 0:
                    return data.get("data") or {}
                if code in (-101, -400):
                    raise BiliError(f"需要登录或参数错误：{data.get('message')}（code {code}）")
                if code == -403:
                    # 常见两种原因：WBI 签名密钥过期，或请求太频繁
                    if wbi:
                        self._wbi = None      # 强制刷新密钥后重试
                        self._wbi_at = 0.0
                        last = "访问权限不足（code -403），已刷新签名重试"
                    else:
                        last = "访问权限不足（code -403），可能需要 cookies 或稍后重试"
                    time.sleep(2 * (attempt + 1))
                    if wbi:
                        # 必须基于未签名的原始参数重新签名：params 里已带有上一次的
                        # w_rid，若拿它再签一次，旧 w_rid 会参与 md5 导致签名永远不匹配
                        params = self.sign(dict(raw_params))
                    continue
                if code == -352:
                    last = f"风控校验失败（code -352）：{data.get('message')}"
                    time.sleep(3 * (attempt + 1))
                    continue
                if code == -404:
                    raise BiliError(f"内容不存在或已失效：{data.get('message')}")
                raise BiliError(f"接口错误 code={code} {data.get('message')}")
            except BiliError:
                raise
            except requests.RequestException as exc:
                last = f"网络错误：{exc}"
                time.sleep(2 * (attempt + 1))
        raise BiliError(self._friendly_error(last))

    # ---------------- WBI 签名 ----------------
    @staticmethod
    def _friendly_error(last: str) -> str:
        """把技术性错误翻成用户能看懂、能照做的提示。"""
        low = last.lower()
        if "412" in last:
            return ("请求被 B 站风控拦下了（HTTP 412）。\n\n"
                    "可以试试：\n"
                    "· 在右上角 Cookies 里导入有效的登录 cookies\n"
                    "· 降低并发数（改成 1~2）\n"
                    "· 等几分钟再试，或换个网络")
        if "-352" in last or "风控校验失败" in last:
            return ("触发 B 站风控校验（code -352）。该接口短时间内请求过多。\n\n"
                    "建议等 1~2 分钟后再试；导入 cookies 后会宽松很多。")
        if "-403" in last:
            return ("访问权限不足（code -403）。\n\n"
                    "通常是签名过期或请求过密，已自动重试仍失败。\n"
                    "可以试试：导入登录 cookies，或稍后重试。")
        if "-101" in last:
            return "需要登录（code -101）：请在 Cookies 里导入有效的登录信息。"
        return f"请求失败：{last}"

    def _wbi_keys(self) -> tuple[str, str]:
        if self._wbi and time.time() - self._wbi_at < 1800:
            return self._wbi
        try:
            d = self.s.get("https://api.bilibili.com/x/web-interface/nav",
                           timeout=self.timeout).json()
            wbi = (d.get("data") or {}).get("wbi_img") or {}
            img = wbi.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
            sub = wbi.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
            if not img or not sub:
                raise ValueError("nav 未返回 wbi_img")
            self._wbi = (img, sub)
            self._wbi_at = time.time()
        except Exception:  # noqa: BLE001 - 退化到无签名
            self._wbi = ("", "")
            self._wbi_at = time.time()
        return self._wbi

    def sign(self, params: dict) -> dict:
        img, sub = self._wbi_keys()
        if not img:
            return params
        raw = img + sub
        mixin = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw))[:32]
        p = {k: _strip_bad(v) for k, v in params.items() if v is not None}
        p["wts"] = int(time.time())
        p = dict(sorted(p.items()))
        query = urllib.parse.urlencode(p)
        p["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
        return p

    # ---------------- 账号 ----------------
    def nav(self) -> dict:
        try:
            d = self.s.get("https://api.bilibili.com/x/web-interface/nav",
                           timeout=self.timeout).json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        data = d.get("data") or {}
        return {
            "ok": bool(data.get("isLogin")),
            "mid": data.get("mid") or 0,
            "uname": data.get("uname") or "",
            "vip": bool((data.get("vipStatus") or 0) == 1),
            "code": d.get("code"),
        }

    # ---------------- 视频 ----------------
    def view(self, bvid: str) -> dict:
        return self._get("https://api.bilibili.com/x/web-interface/view",
                         {"bvid": bvid})

    def video_pages(self, bvid: str) -> tuple[dict, list[dict]]:
        data = self.view(bvid)
        pages = []
        for p in data.get("pages") or []:
            pages.append({
                "page": p.get("page"),
                "title": p.get("part") or data.get("title") or "",
                "duration": p.get("duration") or 0,
                "cid": p.get("cid"),
            })
        return data, pages

    # ---------------- 收藏夹 ----------------
    def fav_folders(self, mid: int) -> list[dict]:
        d = self._get("https://api.bilibili.com/x/v3/fav/folder/created/list-all",
                      {"up_mid": mid, "web_location": "333.1387"})
        out = []
        for f in d.get("list") or []:
            out.append({
                "media_id": f.get("id"),
                "title": f.get("title") or "",
                "count": f.get("media_count") or 0,
                "public": (f.get("attr") or 0) == 0,
            })
        return out

    def fav_items(self, media_id: int, progress=None) -> tuple[dict, list[dict]]:
        items: list[dict] = []
        seen: set[str] = set()
        pn, empty, meta = 1, 0, {}
        while pn <= 200:
            d = self._get("https://api.bilibili.com/x/v3/fav/resource/list", {
                "media_id": media_id, "pn": pn, "ps": 20, "platform": "web",
                "order": "mtime", "web_location": "333.1387",
            })
            meta = d.get("info") or meta
            medias = d.get("medias") or []
            if not medias:
                empty += 1
                if empty >= 2:
                    break
            else:
                empty = 0
            for m in medias:
                bvid = m.get("bvid")
                if not bvid or bvid in seen:
                    continue
                seen.add(bvid)
                items.append({
                    "bvid": bvid,
                    "title": m.get("title") or "",
                    "cover": m.get("cover") or "",
                    "duration": m.get("duration") or 0,
                    "upper": (m.get("upper") or {}).get("name") or "",
                    "type": m.get("type"),
                    "attr": m.get("attr"),
                    "valid": (m.get("attr") or 0) == 0 and m.get("type") == 2,
                })
            if progress:
                progress(len(items), int(meta.get("media_count") or 0))
            if not d.get("has_more"):
                break
            pn += 1
            time.sleep(0.35)
        return meta, items

    # ---------------- 合集 / 系列 ----------------
    def season_items(self, mid: int, season_id: int, progress=None) -> tuple[dict, list[dict]]:
        items: list[dict] = []
        meta: dict = {}
        pn = 1
        while pn <= 200:
            d = self._get(
                "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list",
                {"mid": mid, "season_id": season_id, "sort_reverse": "false",
                 "page_num": pn, "page_size": 30}, wbi=True)
            meta = meta or {"title": (d.get("meta") or {}).get("name") or ""}
            archives = d.get("archives") or []
            for a in archives:
                items.append({
                    "bvid": a.get("bvid"),
                    "title": a.get("title") or "",
                    "cover": a.get("pic") or "",
                    "duration": a.get("duration") or 0,
                    "upper": "",
                    "type": 2,
                    "attr": 0 if a.get("state") in (0, None) else a.get("state"),
                    "valid": True,
                })
            if progress:
                progress(len(items), int((d.get("page") or {}).get("total") or 0))
            total = int((d.get("page") or {}).get("total") or 0)
            if len(archives) == 0 or (total and len(items) >= total):
                break
            pn += 1
            time.sleep(0.35)
        return meta, items

    def series_items(self, mid: int, series_id: int, progress=None) -> tuple[dict, list[dict]]:
        items: list[dict] = []
        meta: dict = {}
        pn = 1
        while pn <= 200:
            d = self._get("https://api.bilibili.com/x/series/archives", {
                "mid": mid, "series_id": series_id, "only_normal": "true",
                "sort": "desc", "pn": pn, "ps": 30,
            })
            meta = meta or {"title": (d.get("meta") or {}).get("name") or ""}
            archives = d.get("archives") or []
            for a in archives:
                items.append({
                    "bvid": a.get("bvid"),
                    "title": a.get("title") or "",
                    "cover": a.get("pic") or "",
                    "duration": a.get("duration") or 0,
                    "upper": "",
                    "type": 2,
                    "attr": 0,
                    "valid": True,
                })
            total = int((d.get("page") or {}).get("total") or 0)
            if progress:
                progress(len(items), total)
            if not archives or (total and len(items) >= total):
                break
            pn += 1
            time.sleep(0.35)
        return meta, items

    def space_videos(self, mid: int, progress=None) -> tuple[dict, list[dict]]:
        """UP 主投稿列表。

        这个接口风控很严（长时间不用/频繁请求会 412 或 -352），
        所以这里翻页间隔加大，并对首屏失败做一次长退避重试。
        """
        items: list[dict] = []
        meta: dict = {}
        pn = 1
        while pn <= 50:
            params = {"mid": mid, "ps": 30, "pn": pn, "order": "pubdate",
                      "platform": "web", "web_location": "1550101"}
            d = None
            for attempt in range(3):
                try:
                    d = self._get("https://api.bilibili.com/x/space/wbi/arc/search",
                                  params, wbi=True)
                    break
                except BiliError as exc:
                    msg = str(exc)
                    if attempt == 2 or not any(
                            k in msg for k in ("412", "-352", "-403", "风控", "权限")):
                        raise
                    wait = 8 * (attempt + 1)
                    time.sleep(wait)
                    self._wbi = None  # 刷新签名再试
                    self._wbi_at = 0.0
            if d is None:
                break
            meta = meta or {
                "title": ((d.get("list") or {}).get("vlist") or [{}])[0].get("author", ""),
                "count": (d.get("page") or {}).get("count") or 0,
            }
            vlist = ((d.get("list") or {}).get("vlist") or [])
            for a in vlist:
                items.append({
                    "bvid": a.get("bvid"),
                    "title": a.get("title") or "",
                    "cover": a.get("pic") or "",
                    "duration": _hms_to_sec(a.get("length") or "0"),
                    "upper": a.get("author") or "",
                    "type": 2, "attr": 0, "valid": True,
                })
            if progress:
                progress(len(items), int((d.get("page") or {}).get("count") or 0))
            if not vlist:
                break
            pn += 1
            time.sleep(1.2)  # 这个接口翻页要慢
        return meta, items


def _hms_to_sec(text: str) -> int:
    try:
        parts = [int(x) for x in str(text).split(":")]
    except ValueError:
        return 0
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


# ---------------- URL 解析 ----------------
_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AV_RE = re.compile(r"av(\d+)", re.I)


def normalize_input(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return raw
    if raw.startswith("//"):
        raw = "https:" + raw
    if not re.match(r"^https?://", raw, re.I) and (
            "bilibili.com" in raw or "b23.tv" in raw or "bili" in raw.lower()):
        raw = "https://" + raw.lstrip("/")
    return raw


def expand_short_url(text: str) -> str:
    """b23.tv 短链 → 真实地址。"""
    if "b23.tv" not in text:
        return text
    try:
        r = requests.get(text, headers={"User-Agent": UA}, timeout=15,
                         allow_redirects=True)
        return r.url or text
    except requests.RequestException:
        return text


def parse_target(raw: str, client: BiliClient | None = None) -> dict:
    """把用户输入解析成 {kind, ...}。

    kind: video | favlist | season | series | space | search
    """
    text = normalize_input(raw)
    text = expand_short_url(text)
    parsed = urllib.parse.urlparse(text) if text.startswith("http") else urllib.parse.urlparse("")
    qs = urllib.parse.parse_qs(parsed.query)
    path = parsed.path or ""

    # 纯 BV / av 号
    if not text.startswith("http"):
        m = _BV_RE.search(text)
        if m:
            return {"kind": "video", "bvid": m.group(1)}
        m = _AV_RE.search(text)
        if m:
            return {"kind": "video", "aid": int(m.group(1))}

    # 新版合集/系列链接：space.bilibili.com/{mid}/lists/{sid}?type=season|series
    m = re.search(r"/(\d+)/lists/(\d+)", path)
    if m:
        mid, sid = int(m.group(1)), int(m.group(2))
        typ = str((qs.get("type") or ["season"])[0]).lower()
        if typ == "series":
            return {"kind": "series", "series_id": sid, "mid": mid}
        return {"kind": "season", "season_id": sid, "mid": mid}

    # 收藏夹
    if "favlist" in path or "favlist" in text:
        media_id = (qs.get("fid") or qs.get("media_id") or [None])[0]
        mid = _mid_from_path(path)
        if media_id:
            if not str(media_id).isdigit():
                raise BiliError(f"链接里的收藏夹 fid 不是有效数字：{media_id}")
            return {"kind": "favlist", "media_id": int(media_id), "mid": mid}
        if mid:
            return {"kind": "favlist", "media_id": None, "mid": mid}

    # 合集 / 系列
    if "collectiondetail" in path or "/channel/collection" in path:
        sid = (qs.get("sid") or qs.get("season_id") or [None])[0]
        mid = (qs.get("mid") or [None])[0] or _mid_from_path(path)
        if sid and mid:
            if not str(sid).isdigit() or not str(mid).isdigit():
                raise BiliError("合集链接里的 sid / mid 不是有效数字")
            return {"kind": "season", "season_id": int(sid), "mid": int(mid)}
    if "seriesdetail" in path:
        sid = (qs.get("sid") or qs.get("series_id") or [None])[0]
        mid = (qs.get("mid") or [None])[0] or _mid_from_path(path)
        if sid and mid:
            if not str(sid).isdigit() or not str(mid).isdigit():
                raise BiliError("系列链接里的 sid / mid 不是有效数字")
            return {"kind": "series", "series_id": int(sid), "mid": int(mid)}

    # 视频页（含 ?p= 分P、?sid= 属于某合集）
    if "/video/" in path:
        m = _BV_RE.search(path) or _BV_RE.search(text)
        p = (qs.get("p") or [None])[0]
        if m:
            return {"kind": "video", "bvid": m.group(1),
                    "page": int(p) if p and p.isdigit() else None}
        m = _AV_RE.search(text)
        if m:
            return {"kind": "video", "aid": int(m.group(1)),
                    "page": int(p) if p and p.isdigit() else None}

    # 空间
    mid = _mid_from_path(path)
    if mid:
        return {"kind": "space", "mid": mid}

    raise BiliError("无法识别的链接，请粘贴视频 / 收藏夹 / 合集 / UP主空间的完整地址")


def split_links(raw: str) -> list[str]:
    """把多行 / 空格 / 中文逗号分隔的输入拆成链接列表。"""
    text = raw or ""
    text = text.replace("\r", "\n")
    # 空白、中英文逗号、分号都当作分隔符
    parts = re.split(r"[\s,，;；]+", text)
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        p = p.strip().strip("<>\"'")
        if not p:
            continue
        key = p.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _mid_from_path(path: str) -> int | None:
    m = re.search(r"space\.bilibili\.com/(\d+)", path)
    if not m:
        m = re.search(r"/(\d+)(?:/|$)", path)
    return int(m.group(1)) if m else None


def resolve(raw: str, client: BiliClient, progress=None) -> dict:
    """解析任意输入，返回统一的条目列表。"""
    target = parse_target(raw, client)
    kind = target["kind"]

    if kind == "video":
        bvid = target.get("bvid")
        if not bvid and target.get("aid"):
            d = client._get("https://api.bilibili.com/x/web-interface/view",
                            {"aid": target["aid"]})
            bvid = d.get("bvid")
        data, pages = client.video_pages(bvid)
        owner = data.get("owner") or {}
        season = data.get("ugc_season") or {}
        items = []
        for p in pages:
            items.append({
                "bvid": bvid,
                "page": p["page"],
                "title": p["title"] if len(pages) > 1 else (data.get("title") or ""),
                "cover": data.get("pic") or "",
                "duration": p["duration"],
                "upper": owner.get("name") or "",
                "url": f"https://www.bilibili.com/video/{bvid}?p={p['page']}",
                "valid": True,
            })
        return {
            "kind": "video",
            "title": data.get("title") or bvid,
            "subtitle": owner.get("name") or "",
            "cover": data.get("pic") or "",
            "count": len(items),
            "items": items,
            "extra": {
                "bvid": bvid,
                "pages": len(pages),
                "season": ({
                    "season_id": season.get("id"),
                    "title": season.get("title") or "",
                    "mid": season.get("mid") or owner.get("mid"),
                    "ep_count": season.get("ep_count") or 0,
                } if season.get("id") else None),
                "series_id": data.get("series_id") or None,
                "season_id": season.get("id"),
                "season_title": season.get("title"),
                "season_mid": (season.get("mid") or owner.get("mid")),
            },
        }

    if kind == "favlist":
        mid = target.get("mid")
        media_id = target.get("media_id")
        if not mid:
            raise BiliError("收藏夹链接缺少 UP 主 mid，请粘贴完整链接")
        folders = client.fav_folders(mid)
        if not media_id:
            return {"kind": "favlist-list", "title": "收藏夹列表", "items": folders,
                    "count": len(folders), "extra": {"mid": mid}}
        meta, items = client.fav_items(media_id, progress)
        title = meta.get("title") or f"收藏夹 {media_id}"
        return {
            "kind": "favlist",
            "title": title,
            "subtitle": f"UP {mid} · {len(items)} 个视频",
            "cover": meta.get("cover") or "",
            "count": len(items),
            "items": items,
            "extra": {"mid": mid, "media_id": media_id},
        }

    if kind == "season":
        meta, items = client.season_items(target["mid"], target["season_id"], progress)
        return {
            "kind": "season",
            "title": meta.get("title") or f"合集 {target['season_id']}",
            "subtitle": f"UP {target['mid']} · {len(items)} 个视频",
            "cover": "", "count": len(items), "items": items,
            "extra": {"mid": target["mid"], "season_id": target["season_id"]},
        }

    if kind == "series":
        meta, items = client.series_items(target["mid"], target["series_id"], progress)
        return {
            "kind": "series",
            "title": meta.get("title") or f"系列 {target['series_id']}",
            "subtitle": f"UP {target['mid']} · {len(items)} 个视频",
            "cover": "", "count": len(items), "items": items,
            "extra": {"mid": target["mid"], "series_id": target["series_id"]},
        }

    if kind == "space":
        meta, items = client.space_videos(target["mid"], progress)
        return {
            "kind": "space",
            "title": meta.get("title") or f"UP {target['mid']}",
            "subtitle": f"投稿 · {len(items)} 个视频",
            "cover": "", "count": len(items), "items": items,
            "extra": {"mid": target["mid"]},
        }

    raise BiliError("暂不支持该类型")


def dedupe_items(items: list[dict]) -> tuple[list[dict], int]:
    """按 (bvid, page) 去重，保留第一次出现的条目。

    注意 page 要归一化：单视频条目是 page=1，而合集/收藏夹条目没有 page 字段
    （按 0 算）。如果直接比较，同一个视频从两条路径进来会被当成两个。
    """
    out: list[dict] = []
    seen: set[tuple[str, int]] = set()
    dropped = 0
    for it in items:
        bvid = (it.get("bvid") or "").strip()
        page = int(it.get("page") or 1)
        key = (bvid, page)
        if bvid and key in seen:
            dropped += 1
            continue
        if bvid:
            seen.add(key)
        out.append(it)
    return out, dropped


def resolve_many(raw: str, client: BiliClient, progress=None) -> dict:
    """解析一个或多个链接（多行粘贴），合并成同一个条目列表。"""
    links = split_links(raw)
    if not links:
        raise BiliError("请输入至少一个链接")

    if len(links) == 1:
        r = resolve(links[0], client, progress)
        # 单链接也做一次去重（多P 视频可能重复）
        items, dropped = dedupe_items(r.get("items") or [])
        r["items"] = items
        r["count"] = len(items)
        if dropped:
            r["dropped"] = dropped
        return r

    merged: list[dict] = []
    errors: list[str] = []
    titles: list[str] = []
    seasons: list[dict] = []

    for idx, link in enumerate(links, 1):
        if progress:
            progress(idx - 1, len(links))
        try:
            r = resolve(link, client)
        except BiliError as exc:
            errors.append(f"{link[:60]}：{exc}")
            continue
        if r.get("kind") == "favlist-list":
            errors.append(f"{link[:60]}：这是收藏夹列表，请带上 fid")
            continue
        titles.append(r.get("title") or link)
        extra = r.get("extra") or {}
        if extra.get("season_id"):
            seasons.append({"season_id": extra["season_id"],
                            "title": extra.get("season_title") or "",
                            "mid": extra.get("season_mid"),
                            "ep_count": (extra.get("season") or {}).get("ep_count") or 0})
        for it in r.get("items") or []:
            row = dict(it)
            # 用来源名做子目录，避免不同链接混在一起
            row["source"] = r.get("title") or ""
            row["source_kind"] = r.get("kind")
            merged.append(row)

    merged, dropped = dedupe_items(merged)
    if not merged:
        raise BiliError("全部链接都解析失败：" + "；".join(errors[:3]))

    # 收集这次解析涉及的合集，UI 可以据此提示"展开整个合集"
    uniq_seasons: dict[int, dict] = {}
    for s in seasons:
        sid = s.get("season_id")
        if sid and sid not in uniq_seasons:
            uniq_seasons[sid] = s
    season_list = list(uniq_seasons.values())

    title = f"批量解析 · {len(links)} 个链接 · {len(merged)} 个视频"
    if dropped:
        title += f"（已去重 {dropped} 个）"

    return {
        "kind": "multi",
        "title": title,
        "subtitle": "；".join(titles[:5]) + ("…" if len(titles) > 5 else ""),
        "cover": "",
        "count": len(merged),
        "items": merged,
        "errors": errors,
        "dropped": dropped,
        "extra": {
            "links": len(links),
            "sources": len(titles),
            "seasons": season_list,
            "season": season_list[0] if len(season_list) == 1 else None,
        },
    }
