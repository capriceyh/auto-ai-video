# -*- coding: utf-8 -*-
"""
视觉验收内核：判断"实际生成的画面是否对得起分镜描述"。

为什么是三选一而不是打分：
    3B 级模型做 0-100 绝对打分是橡皮图章——给它一段完全不相干的画面，
    它也会给 85 分并编一句"符合动作"。改成从同剧集的其他分镜里挑出正确
    项之后，"都不符合"这条退路被堵死，模型必须做区分，判别力才出来。

    同剧集的其他分镜天然是最好的干扰项：同角色、同服饰、同风格，
    只有动作和场景不同——这才是 hard negative。

这里只放纯函数，不碰 FastAPI / 任务表，CLI 和 web 共用同一份实现。
"""

import base64
import hashlib
import json
import os
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
VL_MODEL = os.environ.get("OLLAMA_VL", "qwen2.5vl:3b")
VL_CACHE = ROOT / "work" / "vl_cache.json"

# 改 prompt 就把版本号 +1，旧缓存自动失效
PROMPT_VERSION = "p1"

VL_PROMPT = """这是同一段竖屏短剧视频的两张截图。下面三段分镜描述里，只有一段说的就是这段画面。

A. {a}
B. {b}
C. {c}

先客观描述画面里实际出现的东西（人物、服饰、场景），再从 A/B/C 里挑出最符合的那一段。
注意：截图看不出运动速度，分镜写动作时只要人物姿态属于该动作的一个瞬间就算符合。

只输出 JSON，不要任何多余文字：
{{"see": "画面实际内容，30字以内", "pick": "A 或 B 或 C"}}"""


# ------------------------------------------------------------------ 缓存

def cache_load() -> dict:
    try:
        return json.loads(VL_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def cache_put(key: str, val: dict):
    c = cache_load()
    c[key] = val
    try:
        VL_CACHE.parent.mkdir(parents=True, exist_ok=True)
        VL_CACHE.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def cache_key(shot: dict, clip: Path) -> str:
    """名字 + mtime + 分镜 id 一起进 key，任一变化就重判。"""
    mtime = int(clip.stat().st_mtime) if clip.exists() else 0
    sid = hashlib.md5(str(shot.get("id", "")).encode()).hexdigest()[:6]
    return f"{PROMPT_VERSION}|{clip.name}|{mtime}|{sid}"


# ------------------------------------------------------------------ 抽帧

def frames_b64(path: Path, n: int = 2) -> list[str]:
    """
    按比例抽帧，缩到 448 长边。小图更快，3B 判定够用。
    2 帧取 30% 和 70%：避开片头片尾的转场淡入淡出。
    """
    from build import probe, run          # 延迟导入，避免循环依赖

    dur = probe(path).get("duration") or 1.0
    out: list[str] = []
    for i in range(n):
        pos = dur * (0.3 + 0.4 * i / max(1, n - 1))
        tmp = ROOT / "work" / f"vf_{uuid.uuid4().hex[:8]}.jpg"
        try:
            run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                 "-ss", f"{pos:.2f}", "-i", str(path), "-frames:v", "1",
                 "-vf", "scale=448:-2", "-q:v", "4", str(tmp)])
            if tmp.exists():
                out.append(base64.b64encode(tmp.read_bytes()).decode())
        finally:
            tmp.unlink(missing_ok=True)
    return out


# ------------------------------------------------------------------ 判别

def candidates(target: dict, pool: list[dict]) -> list[dict]:
    """
    正确答案 + 两个同剧集其他分镜当干扰项。
    位置按 hash 确定性地打乱——否则模型会学出"总选 A"。
    """
    others = [r for r in pool if r is not target and r.get("action")]
    if len(others) < 2:
        raise ValueError("分镜少于 3 段，凑不出干扰项")
    h = hashlib.md5(f"{target['id']}|{target['name']}".encode()).hexdigest()
    k1 = int(h[:4], 16) % len(others)
    k2 = int(h[4:8], 16) % len(others)
    while k2 == k1 and len(others) > 1:
        k2 = (k2 + 1) % len(others)
    picks = [target, others[k1], others[k2]]
    rot = int(h[8:10], 16) % 3
    picks = picks[rot:] + picks[:rot]
    return [{"letter": "ABC"[i], "action": p["action"], "correct": p is target}
            for i, p in enumerate(picks)]


def judge(imgs: list[str], cands: list[dict], model: str = "") -> dict:
    msg = {"role": "user", "images": imgs,
           "content": VL_PROMPT.format(**{c["letter"].lower(): c["action"] for c in cands})}
    req = {"model": model or VL_MODEL, "stream": False, "format": "json",
           "messages": [msg],
           "options": {"temperature": 0, "num_predict": 220}}
    with httpx.Client(timeout=180) as c:
        d = c.post(f"{OLLAMA}/api/chat", json=req).json()
    j = json.loads((d.get("message") or {}).get("content", "") or "{}")
    pick = str(j.get("pick", "")).strip().upper()[:1]
    answer = next(c["letter"] for c in cands if c["correct"])
    ok = pick == answer
    return {"score": 92 if ok else 25, "ok": ok, "pick": pick,
            "answer": answer, "see": str(j.get("see", ""))[:80]}


def verify_one(shot: dict, pool: list[dict], clip: Path,
               use_cache: bool = True, model: str = "") -> dict:
    """
    单段验收。shot 是 reconcile 的一行（含 id/name/action/line）。
    返回 {score, ok, pick, answer, see, cached}；抽帧失败时抛 RuntimeError。
    """
    key = cache_key(shot, clip)
    if use_cache:
        hit = cache_load().get(key)
        if hit:
            return {**hit, "cached": True}

    imgs = frames_b64(clip)
    if not imgs:
        raise RuntimeError(f"{clip.name} 抽帧失败")
    res = judge(imgs, candidates(shot, pool), model=model)
    cache_put(key, res)
    return {**res, "cached": False}
