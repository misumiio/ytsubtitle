"""YouTube Live Chat 实时抓取（匿名 get_live_chat 轮询 + id 去重 + 按节目时间排序释放）。

不翻译弹幕内容。每条消息保留 YouTube 原生 timestampUsec（Unix 微秒），由上层按视频当前
播放位置对应的真实节目时刻释放，从而实现与延迟画面严格同步。
"""

import heapq
import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import httpx

from core import config

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class ChatMessage:
    id: str
    ts: float
    kind: str = "text"  # text / superchat / member
    author: str = ""
    author_photo: str = ""
    badges: list = field(default_factory=list)  # list of (img_url, tooltip)
    is_mod: bool = False
    is_member: bool = False
    runs: list = field(default_factory=list)  # list of (text, img_url_or_None)
    header_text: str = ""
    amount: str = ""
    header_bg: str = ""
    body_bg: str = ""
    header_fg: str = ""
    body_fg: str = ""


def _argb_hex(v, default=None):
    if isinstance(v, int):
        return f"#{v & 0xFFFFFF:06x}"
    return default


def _contrast_fg(bg_hex, default="#ffffff"):
    try:
        r, g, b = int(bg_hex[1:3], 16), int(bg_hex[3:5], 16), int(bg_hex[5:7], 16)
        return "#111111" if (0.299 * r + 0.587 * g + 0.114 * b) > 150 else default
    except Exception:
        return default


def _runs_list(runs):
    out = []
    for r in runs or []:
        if "text" in r:
            t = r["text"]
            if t:
                out.append((t, None))
        elif "emoji" in r:
            em = r["emoji"]
            em_id = em.get("emojiId") or ""
            thumbs = (em.get("image") or {}).get("thumbnails") or []
            img_url = thumbs[-1]["url"] if thumbs else None
            # 标准 Unicode emoji 的 emojiId 就是字符本身，直接用彩色 emoji 字体渲染
            if em_id and len(em_id) <= 8 and any(ord(c) > 0x2500 for c in em_id):
                out.append((em_id, None))
            else:
                shortcut = (em.get("shortcuts") or [em_id or "emoji"])[0]
                out.append((shortcut, img_url))
    return out


def _extract_item(item):
    if not isinstance(item, dict):
        return None
    r = None
    rkind = None
    for k in ("liveChatPaidMessageRenderer", "liveChatMembershipItemRenderer", "liveChatTextMessageRenderer"):
        if isinstance(item.get(k), dict):
            r = item[k]
            rkind = k
            break
    if r is None or not r.get("id"):
        return None

    ts_us = r.get("timestampUsec")
    try:
        ts = int(ts_us) / 1e6 if ts_us else time.time()
    except (ValueError, TypeError):
        ts = time.time()
    msg = ChatMessage(id=str(r["id"]), ts=ts)
    author_name = (r.get("authorName") or {}).get("simpleText") or ""
    msg.author = author_name
    photos = (r.get("authorPhoto") or {}).get("thumbnails") or []
    msg.author_photo = photos[0]["url"] if photos else ""

    for b in r.get("authorBadges") or []:
        br = b.get("liveChatAuthorBadgeRenderer") or {}
        tip = br.get("tooltip") or ""
        icon_type = (br.get("icon") or {}).get("iconType") or ""
        thumbs = (br.get("customThumbnail") or {}).get("thumbnails") or []
        b_url = thumbs[0]["url"] if thumbs else None
        if icon_type == "MODERATOR" or "moderator" in tip.lower() or "モデレーター" in tip:
            msg.is_mod = True
            if not b_url:
                continue
        elif b_url:
            msg.is_member = True
        if b_url:
            msg.badges.append((b_url, tip))

    if rkind == "liveChatPaidMessageRenderer":
        msg.kind = "superchat"
        msg.amount = (r.get("purchaseAmountText") or {}).get("simpleText") or ""
        msg.header_bg = _argb_hex(r.get("headerBackgroundColor"), "#1e6ff5")
        msg.body_bg = _argb_hex(r.get("bodyBackgroundColor"), "#e5efff")
        msg.header_fg = _argb_hex(r.get("authorNameTextColor"), _contrast_fg(msg.header_bg))
        msg.body_fg = _argb_hex(r.get("bodyTextColor"), _contrast_fg(msg.body_bg, "#111111"))
        msg.runs = _runs_list((r.get("message") or {}).get("runs"))
        return msg

    if rkind == "liveChatMembershipItemRenderer":
        msg.kind = "member"
        msg.is_member = True
        h = r.get("headerPrimaryText") or {}
        hr = h.get("runs") or []
        msg.header_text = "".join(x.get("text", "") for x in hr) or h.get("simpleText") or ""
        msg.runs = _runs_list((r.get("message") or {}).get("runs"))
        return msg

    msg.kind = "text"
    msg.runs = _runs_list((r.get("message") or {}).get("runs"))
    if not msg.runs:
        return None
    return msg


def _find_first_key(obj, key):
    if isinstance(obj, dict):
        if key in obj and isinstance(obj[key], (dict, list)):
            return obj[key]
        for v in obj.values():
            found = _find_first_key(v, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_first_key(v, key)
            if found is not None:
                return found
    return None


class YouTubeChat:
    def __init__(self, video_id, log=None):
        self.video_id = video_id
        self.log = log or (lambda _m: None)
        self.error = None
        self.ready = False
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._heap = []
        self._counter = 0
        self._seen = set()
        self._seen_q = deque()
        self._thread = None
        self._client = None

    def start(self):
        self._client = httpx.Client(
            headers={"User-Agent": UA, "Accept-Language": "ja,en;q=0.9"},
            timeout=15.0,
            follow_redirects=True,
            proxy=config.get_proxy(),
            trust_env=False,
        )
        self._thread = threading.Thread(target=self._run, name="YouTubeChat", daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_event.set()
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass

    def _remember(self, mid):
        if mid in self._seen:
            return False
        self._seen.add(mid)
        self._seen_q.append(mid)
        if len(self._seen_q) > 6000:
            old = self._seen_q.popleft()
            self._seen.discard(old)
        return True

    def _run(self):
        client = self._client
        api_key = cver = visitor = None
        cont = None
        for attempt in range(4):
            if self.stop_event.is_set():
                return
            try:
                r = client.get(f"https://www.youtube.com/watch?v={self.video_id}")
                html = r.text
                m1 = re.search(r'"INNERTUBE_API_KEY"\s*:\s*"([^"]+)"', html)
                m2 = re.search(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([^"]+)"', html)
                m3 = re.search(r'"VISITOR_DATA"\s*:\s*"([^"]+)"', html)
                api_key = m1.group(1) if m1 else None
                cver = m2.group(1) if m2 else "2.20250101.00.00"
                visitor = m3.group(1) if m3 else None
                idx = html.find("var ytInitialData = ")
                if idx >= 0 and api_key:
                    init_data, _ = json.JSONDecoder().raw_decode(html[html.find("{", idx):])
                    lc = _find_first_key(init_data, "liveChatRenderer")
                    if lc:
                        for c0 in lc.get("continuations") or []:
                            for v in c0.values():
                                if isinstance(v, dict) and v.get("continuation"):
                                    cont = v["continuation"]
                                    break
                            if cont:
                                break
                break
            except Exception as e:
                if attempt == 3:
                    self.error = f"直播聊天初始化失败: {e}"
                    self.log(f"!! {self.error}（不影响视频播放）")
                    return
                self.stop_event.wait(2.0)

        if not cont:
            self.error = "该直播间未开放实时聊天或未开启聊天室"
            self.log(f"提示: {self.error}")
            return

        api_url = f"https://www.youtube.com/youtubei/v1/live_chat/get_live_chat?key={api_key}&prettyPrint=false"
        ctx = {"clientName": "WEB", "clientVersion": cver, "hl": "ja", "gl": "JP"}
        headers = {"Content-Type": "application/json"}

        backoff = 1.5
        self.ready = True
        while not self.stop_event.is_set():
            n_new = 0
            try:
                body = {"context": {"client": ctx}, "continuation": cont}
                resp = client.post(api_url, json=body, headers=headers, timeout=12.0)
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                j = resp.json()
                lcc = (j.get("continuationContents") or {}).get("liveChatContinuation")
                if lcc:
                    conts = lcc.get("continuations") or []
                    next_cont = None
                    for pref in ("timedContinuationData", "invalidationContinuationData", None):
                        for c0 in conts:
                            for k, v in c0.items():
                                if isinstance(v, dict) and v.get("continuation") and (pref is None or k == pref):
                                    next_cont = v["continuation"]
                                    break
                            if next_cont:
                                break
                        if next_cont:
                            break
                    if next_cont:
                        cont = next_cont

                    with self._lock:
                        for act in lcc.get("actions") or []:
                            item = (act.get("addChatItemAction") or {}).get("item")
                            if not item:
                                continue
                            m = _extract_item(item)
                            if m is not None and self._remember(m.id):
                                self._counter += 1
                                heapq.heappush(self._heap, (m.ts, self._counter, m))
                                n_new += 1
                        # 队列安全上限，防止异常极端堆积
                        while len(self._heap) > 3000:
                            heapq.heappop(self._heap)
                backoff = 1.5
            except Exception as e:
                if self.stop_event.is_set():
                    break
                self.log(f"直播聊天拉取异常（稍后重试）: {e}")
                self.stop_event.wait(backoff)
                backoff = min(10.0, backoff * 1.6)
                continue

            self.stop_event.wait(0.5 if n_new >= 25 else 1.0)

    def pop_due(self, program_time, max_items=60):
        """释放所有 timestamp <= program_time 的消息（按时间升序）。跳过比播放进度早 12s 以上的陈旧积压。"""
        out = []
        cutoff_old = program_time - 12.0
        with self._lock:
            while self._heap and len(out) < max_items:
                ts, _, m = self._heap[0]
                if ts > program_time:
                    break
                heapq.heappop(self._heap)
                if ts < cutoff_old:
                    continue
                out.append(m)
        out.sort(key=lambda x: x.ts)
        return out
