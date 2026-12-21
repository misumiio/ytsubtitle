import json
import os
import time
from pathlib import Path

import httpx

cfg = json.load(open(Path.home() / ".pi/agent/models.json"))
prov = cfg["providers"]["ustc"]
BASE = prov["baseUrl"].rstrip("/")
KEY = prov["apiKey"]
if KEY.startswith("$"):
    KEY = os.environ[KEY[1:]]

SYSTEM = "你是直播字幕翻译。把用户给的日语字幕翻译成简体中文，口语化、简洁，只输出译文，不要任何解释。"

SAMPLES = [
    "見子さんがロボコさん家に行ったなんかご飯の会があったじゃないですか。それの切り抜きが流れてきた。",
    "今日ご飯に誘った。今日刺身をスーパーで買ってきたからその刺身持っていってもいいって言われて、いいよって。",
]


def bench(model, extra):
    times = []
    for text in SAMPLES:
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": text},
            ],
            "max_tokens": 512,
            "stream": False,
        }
        body.update(extra)
        t0 = time.perf_counter()
        try:
            r = httpx.post(
                BASE + "/chat/completions",
                json=body,
                headers={"Authorization": "Bearer " + KEY},
                timeout=60,
            )
            elapsed = time.perf_counter() - t0
            if r.status_code != 200:
                print(f"  {model}: HTTP {r.status_code} {r.text[:200]}")
                return
            d = r.json()
            msg = d["choices"][0]["message"]
            content = (msg.get("content") or "").strip()
            reasoning = msg.get("reasoning_content") or ""
            usage = d.get("usage", {})
            times.append(elapsed)
            print(f"  {model} [{elapsed:.2f}s, out_tokens={usage.get('completion_tokens')}, reasoning_len={len(reasoning)}]")
            print(f"    -> {content[:120]}")
        except Exception as e:
            print(f"  {model}: ERROR {e}")
            return
    if times:
        print(f"  == {model} avg {sum(times)/len(times):.2f}s")


for model, extra in [
    ("qwen3.8-flash-next", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("qwen-flash", {"chat_template_kwargs": {"enable_thinking": False}}),
    ("deepseek-flash", {"thinking": {"type": "disabled"}}),
]:
    bench(model, extra)