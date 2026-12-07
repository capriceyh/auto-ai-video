#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 短剧流水线 · 本地 Web Agent

    浏览器 → 本服务(:8000) → Ollama(:11434)

业务逻辑和模型都跑在本机，公网服务器只做隧道入口，不装运行环境。
这样改代码不用重新部署，素材也不离开本机。

启动:
    python webapp/server.py                    # 仅本机访问
    python webapp/server.py --host 0.0.0.0     # 局域网可访问
    python webapp/server.py --port 8080 --model qwen3-8b:q4
"""

import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import build as P

WEB = Path(__file__).resolve().parent
CLIP_DIR = ROOT / "clips"
OUT_FILE = ROOT / "out" / "final.mp4"
SB_FILE = ROOT / "build" / "storyboard.json"
SB_BACKUP = ROOT / "build" / "storyboard_history"

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("OLLAMA_MODEL", "")
VL_MODEL = os.environ.get("OLLAMA_VL", "qwen2.5vl:3b")

app = FastAPI(title="AI 短剧流水线", docs_url=None, redoc_url=None)

TASKS: dict[str, dict] = {}
_LOCK = threading.Lock()
_RENDER_LOCK = threading.Lock()


# ------------------------------------------------------------------ Ollama

def ollama_models() -> list[str]:
    try:
        with httpx.Client(timeout=5) as c:
            d = c.get(f"{OLLAMA}/api/tags").json()
        return [m["name"] for m in d.get("models", [])]
    except Exception:
        return []


def current_model() -> str:
    global MODEL
    if MODEL:
        return MODEL
    # 视觉模型只用来验收，别让它顶掉做意图路由的文本模型
    ms = [m for m in ollama_models() if m != VL_MODEL]
    MODEL = ms[0] if ms else ""
    return MODEL


# ------------------------------------------------------------------ 片段

def safe_clip(name: str) -> Path:
    """防路径穿越：只允许 clips/ 下的直接文件。"""
    f = (CLIP_DIR / name).resolve()
    if f.parent != CLIP_DIR.resolve():
        raise HTTPException(400, "非法路径")
    if not f.exists():
        raise HTTPException(404, "片段不存在")
    return f


@app.get("/api/state")
def state():
    clips = []
    for f in P.list_clips(CLIP_DIR):
        try:
            info = P.probe(f)
        except Exception:
            info = {}
        clips.append({
            "name": f.name,
            "size": round(f.stat().st_size / 1024 / 1024, 2),
            "duration": info.get("duration"),
            "width": info.get("width"),
            "height": info.get("height"),
            "fps": info.get("fps"),
            "has_audio": info.get("has_audio"),
            "transition": P.parse_inline_transition(f.stem),
        })
    out_info = P.probe(OUT_FILE) if OUT_FILE.exists() else {}
    return {
        "clips": clips,
        "models": [m for m in ollama_models() if m != VL_MODEL],
        "model": current_model(),
        "order_custom": bool(P.read_order(CLIP_DIR)),
        "output_exists": OUT_FILE.exists(),
        "output_mtime": OUT_FILE.stat().st_mtime if OUT_FILE.exists() else None,
        "output_size": round(OUT_FILE.stat().st_size / 1024 / 1024, 1) if OUT_FILE.exists() else None,
        "output_duration": out_info.get("duration"),
        "output_width": out_info.get("width"),
        "output_height": out_info.get("height"),
    }


@app.get("/api/thumb/{name}")
def thumb(name: str):
    f = safe_clip(name)
    out = ROOT / "work" / f"th_{abs(hash(f.name)) % 10**8}.jpg"
    if not out.exists() or out.stat().st_mtime < f.stat().st_mtime:
        dur = P.probe(f).get("duration") or 1.0
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-ss", f"{min(1.0, dur / 3):.2f}", "-i", str(f), "-frames:v", "1",
             "-vf", "scale=300:-1", "-q:v", "5", str(out)],
            capture_output=True,
        )
    if not out.exists():
        raise HTTPException(500, "缩略图生成失败")
    return FileResponse(out, media_type="image/jpeg")


# ------------------------------------------------------------------ 成片

POSTER = ROOT / "work" / "out_poster.jpg"


def _iter_range(path: Path, start: int, length: int, chunk: int = 1 << 16):
    with open(path, "rb") as fh:
        fh.seek(start)
        left = length
        while left > 0:
            buf = fh.read(min(chunk, left))
            if not buf:
                break
            left -= len(buf)
            yield buf


@app.get("/api/output")
def output(request: Request, dl: int = 0, v: str = ""):
    """成片本体。支持 Range，否则 <video> 拖不动进度条。"""
    if not OUT_FILE.exists():
        raise HTTPException(404, "还没有成片")

    if dl:
        return FileResponse(OUT_FILE, media_type="video/mp4", filename=OUT_FILE.name)

    size = OUT_FILE.stat().st_size
    base = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Type": "video/mp4",
    }

    rng = request.headers.get("range")
    if not rng:
        return StreamingResponse(_iter_range(OUT_FILE, 0, size), media_type="video/mp4",
                                 headers={**base, "Content-Length": str(size)})

    m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
    if not m:
        raise HTTPException(416, "Range 格式不支持")
    s, e = m.group(1), m.group(2)
    if s == "":                                  # bytes=-N 取末尾
        length = int(e or 0)
        start = max(0, size - length)
        end = size - 1
    else:
        start = int(s)
        end = int(e) if e else size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return JSONResponse({"detail": "范围越界"}, status_code=416,
                            headers={"Content-Range": f"bytes */{size}"})

    return StreamingResponse(
        _iter_range(OUT_FILE, start, end - start + 1),
        status_code=206,
        media_type="video/mp4",
        headers={**base,
                 "Content-Range": f"bytes {start}-{end}/{size}",
                 "Content-Length": str(end - start + 1)},
    )


@app.get("/api/outposter")
def outposter():
    """成片首帧，给 <video poster> 用。"""
    if not OUT_FILE.exists():
        raise HTTPException(404, "还没有成片")
    if not POSTER.exists() or POSTER.stat().st_mtime < OUT_FILE.stat().st_mtime:
        dur = P.probe(OUT_FILE).get("duration") or 1.0
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-ss", f"{min(0.8, dur / 3):.2f}", "-i", str(OUT_FILE), "-frames:v", "1",
             "-vf", "scale=480:-1", "-q:v", "4", str(POSTER)],
            capture_output=True,
        )
    if not POSTER.exists():
        raise HTTPException(500, "首帧生成失败")
    return FileResponse(POSTER, media_type="image/jpeg",
                        headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------------ 上传 / 排序

def _unique(dest: Path) -> Path:
    """重名不覆盖，追加 -1 -2。"""
    if not dest.exists():
        return dest
    stem, ext = dest.stem, dest.suffix
    i = 1
    while True:
        cand = dest.with_name(f"{stem}-{i}{ext}")
        if not cand.exists():
            return cand
        i += 1


@app.post("/api/upload")
async def upload(request: Request, name: str = ""):
    """
    裸 body 上传：文件字节直接是请求体，文件名走 query。
    不用 multipart 是为了不引入 python-multipart，且天然流式，大文件不进内存。
    """
    raw = Path(name or "").name.strip()
    if not raw:
        raise HTTPException(400, "缺少文件名")
    ext = Path(raw).suffix.lower()
    if ext not in P.VIDEO_EXT:
        raise HTTPException(400, f"不支持的格式 {ext or '(无扩展名)'}")

    safe = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", raw).strip() or f"clip{ext}"
    if safe.startswith((".", "_")):        # 隐藏/草稿前缀会被 list_clips 跳过
        safe = "u" + safe
    dest = _unique(CLIP_DIR / safe)

    tmp = CLIP_DIR / f".uploading-{uuid.uuid4().hex[:8]}{ext}"
    total = 0
    try:
        with open(tmp, "wb") as fh:
            async for chunk in request.stream():
                if chunk:
                    fh.write(chunk)
                    total += len(chunk)
        if total == 0:
            raise HTTPException(400, "空文件")

        try:                                # 准入闸门：解析不了就不是视频
            info = P.probe(tmp)
            if not info.get("duration"):
                raise ValueError("时长为 0")
        except Exception as e:
            raise HTTPException(400, f"不是有效视频：{e}")

        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)

    order = P.read_order(CLIP_DIR)
    if order:                               # 已有人工顺序 → 新片段排到末尾
        P.write_order(CLIP_DIR, order + [dest.name])

    return {
        "name": dest.name,
        "size": round(dest.stat().st_size / 1024 / 1024, 2),
        "duration": info.get("duration"),
        "width": info.get("width"),
        "height": info.get("height"),
    }


@app.delete("/api/clip/{name}")
def delete_clip(name: str):
    f = safe_clip(name)
    f.unlink()
    order = P.read_order(CLIP_DIR)
    if order:
        P.write_order(CLIP_DIR, [n for n in order if n != f.name])
    return {"deleted": f.name}


@app.post("/api/order")
def set_order(payload: dict):
    """保存人工顺序。只接受真实存在的片段名，漏掉的由 apply_order 补到末尾。"""
    names = payload.get("order") or []
    if not isinstance(names, list):
        raise HTTPException(400, "order 必须是数组")
    alive = {p.name for p in P.list_clips(CLIP_DIR)}
    keep, seen = [], set()
    for n in names:
        if isinstance(n, str) and n in alive and n not in seen:
            keep.append(n)
            seen.add(n)
    P.write_order(CLIP_DIR, keep)
    return {"order": [p.name for p in P.list_clips(CLIP_DIR)]}


@app.delete("/api/order")
def reset_order():
    """清掉覆盖层，回到按文件名自然排序。"""
    P.write_order(CLIP_DIR, [])
    return {"order": [p.name for p in P.list_clips(CLIP_DIR)]}


# ------------------------------------------------------------------ 分镜脚本

SB_TEMPLATE = {
    "episode": "示例 · 第01集",
    "style": "电影感镜头，1920年代民国北京，35毫米胶片质感，浅景深，暖色调，竖屏9:16构图",
    "ref_crop": 0.0,
    "shots": [
        {"id": "s01", "sec": 5, "line": "第一句字幕",
         "action": "画面动作描述，越具体越好：谁、在哪、做什么、什么光线",
         "handoff": "结尾定格状态，下一段会接着这里"},
        {"id": "s02", "sec": 4, "line": "第二句字幕",
         "action": "承接上一段结尾定格继续描述",
         "handoff": "结尾定格状态"},
    ],
}


def _validate_storyboard(data) -> list:
    """宽松校验：只卡真正会让流水线跑不动的字段，附带位置信息方便改。"""
    if not isinstance(data, dict):
        raise ValueError("顶层必须是一个 JSON 对象")
    shots = data.get("shots")
    if not isinstance(shots, list) or not shots:
        raise ValueError("缺少 shots 数组，或者它是空的")

    seen = set()
    for i, s in enumerate(shots, 1):
        if not isinstance(s, dict):
            raise ValueError(f"第 {i} 段不是对象")
        sid = s.get("id")
        if not sid or not isinstance(sid, str):
            raise ValueError(f"第 {i} 段缺少 id")
        if sid in seen:
            raise ValueError(f"id 重复：{sid}")
        seen.add(sid)
        if not s.get("action"):
            raise ValueError(f"{sid} 缺少 action（这一项不给，模型没法验收画面）")
        sec = s.get("sec")
        if sec is not None and not isinstance(sec, (int, float)):
            raise ValueError(f"{sid} 的 sec 必须是数字")
        clip = s.get("clip")
        if clip is not None and not isinstance(clip, str):
            raise ValueError(f"{sid} 的 clip 必须是字符串，如 clips/s01.mp4")
    return shots


@app.get("/api/storyboard")
def storyboard_info():
    if not SB_FILE.exists():
        return {"exists": False}
    try:
        d = json.loads(SB_FILE.read_text(encoding="utf-8-sig"))
    except Exception as e:
        return {"exists": True, "error": f"当前文件读不出来：{e}"}
    shots = d.get("shots") or []
    return {
        "exists": True,
        "episode": d.get("episode", ""),
        "shots": len(shots),
        "mtime": SB_FILE.stat().st_mtime,
        "backups": len(list(SB_BACKUP.glob("*.json"))) if SB_BACKUP.exists() else 0,
    }


@app.get("/api/storyboard/template")
def storyboard_template():
    return Response(
        content=json.dumps(SB_TEMPLATE, ensure_ascii=False, indent=1),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="storyboard_template.json"'},
    )


@app.post("/api/storyboard")
async def upload_storyboard(request: Request, name: str = ""):
    """上传分镜：校验 → 备份旧的 → 覆盖当前生效文件。格式不对一律不进。"""
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > 8 << 20:               # 分镜是文本，8MB 已经离谱了
            raise HTTPException(413, "分镜文件太大（超过 8MB），是不是传错了")
    if not buf:
        raise HTTPException(400, "空文件")

    try:
        text = bytes(buf).decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(400, "文件不是 UTF-8 编码，请另存为 UTF-8 再传")
    try:
        data = json.loads(text)
    except Exception as e:
        raise HTTPException(400, f"不是合法 JSON：{e}")
    try:
        shots = _validate_storyboard(data)
    except ValueError as e:
        raise HTTPException(400, f"分镜格式不对——{e}")

    SB_FILE.parent.mkdir(parents=True, exist_ok=True)
    if SB_FILE.exists():
        SB_BACKUP.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(SB_FILE, SB_BACKUP / f"{stamp}.json")
    SB_FILE.write_text(text.lstrip("\ufeff"), encoding="utf-8")

    return {"ok": True, "episode": data.get("episode", ""), "shots": len(shots),
            "name": Path(name or "").name}


# ------------------------------------------------------------------ 质检

@app.get("/api/gaps")
def gaps():
    """对账：分镜脚本 vs clips/，列出还差哪几段。纯读，不碰模型。"""
    try:
        return P.reconcile()
    except SystemExit as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, f"对账失败：{e}")


@app.post("/api/qc")
def qc():
    buf = io.StringIO()
    try:
        with _LOCK, contextlib.redirect_stdout(buf):
            rows = P.qc_scan(CLIP_DIR, SimpleNamespace())
    except SystemExit as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {
        "rows": [{
            "name": r["name"], "score": r["score"], "level": r["level"],
            "duration": r["dur"], "freeze": round(r["freeze"], 2),
            "black": round(r["black"], 2),
            "issues": [{"name": n, "detail": v, "level": lv} for n, v, lv in r["issues"]],
        } for r in rows],
        "log": buf.getvalue(),
    }


# ------------------------------------------------------------------ 视觉验收

VL_CACHE = ROOT / "work" / "vl_cache.json"

VL_PROMPT = """这是同一段竖屏短剧视频的两张截图。下面三段分镜描述里，只有一段说的就是这段画面。

A. {a}
B. {b}
C. {c}

先客观描述画面里实际出现的东西（人物、服饰、场景），再从 A/B/C 里挑出最符合的那一段。
注意：截图看不出运动速度，分镜写动作时只要人物姿态属于该动作的一个瞬间就算符合。

只输出 JSON，不要任何多余文字：
{{"see": "画面实际内容，30字以内", "pick": "A 或 B 或 C"}}"""


def _vl_cache() -> dict:
    try:
        return json.loads(VL_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _vl_cache_set(key: str, val: dict):
    c = _vl_cache()
    c[key] = val
    try:
        VL_CACHE.parent.mkdir(parents=True, exist_ok=True)
        VL_CACHE.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _frames_b64(path: Path, n: int = 2) -> list[str]:
    """按比例抽帧，缩到 448 长边。小图更快，3B 判定够用。"""
    dur = P.probe(path).get("duration") or 1.0
    out: list[str] = []
    for i in range(n):
        pos = dur * (0.3 + 0.4 * i / max(1, n - 1))
        tmp = ROOT / "work" / f"vf_{uuid.uuid4().hex[:8]}.jpg"
        try:
            P.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                   "-ss", f"{pos:.2f}", "-i", str(path), "-frames:v", "1",
                   "-vf", "scale=448:-2", "-q:v", "4", str(tmp)])
            if tmp.exists():
                out.append(base64.b64encode(tmp.read_bytes()).decode())
        finally:
            tmp.unlink(missing_ok=True)
    return out


def _vl_candidates(target: dict, pool: list[dict]) -> list[dict]:
    """
    三选一：正确答案 + 两个同剧集的其他分镜当干扰项。
    位置按 hash 确定性地打乱——否则模型会学出"总选 A"。
    """
    others = [r for r in pool if r is not target and r.get("action")]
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


def _vl_judge(imgs: list[str], cands: list[dict]) -> dict:
    msg = {"role": "user", "images": imgs,
           "content": VL_PROMPT.format(**{c["letter"].lower(): c["action"] for c in cands})}
    req = {"model": VL_MODEL, "stream": False, "format": "json",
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


def _verify_worker(tid: str, targets: list[dict], pool: list[dict]):
    t = TASKS[tid]
    try:
        for i, r in enumerate(targets, 1):
            f = CLIP_DIR / r["name"]
            key = (f"p1|{r['name']}|{int(f.stat().st_mtime)}|"
                   f"{hashlib.md5(r['id'].encode()).hexdigest()[:6]}")
            res = _vl_cache().get(key)
            if res:
                t["log"].append(f"[{i}/{len(targets)}] {r['name']}  缓存 {res['score']}")
            else:
                t["log"].append(f"[{i}/{len(targets)}] {r['name']}  判定中 …")
                imgs = _frames_b64(f)
                if not imgs:
                    t["log"].append("    抽帧失败，跳过")
                    continue
                res = _vl_judge(imgs, _vl_candidates(r, pool))
                _vl_cache_set(key, res)
                mark = "✓" if res["ok"] else f"✗ 选了 {res['pick']}，应为 {res['answer']}"
                t["log"].append(f"    {mark}  {res['see']}")

            t["result"].append({
                "id": r["id"], "name": r["name"], "line": r["line"],
                "match": res["score"], "see": res["see"],
                "pick": res.get("pick", ""), "answer": res.get("answer", ""),
                "level": "ok" if res["ok"] else "bad",
            })
        t["status"] = "done"
    except Exception as e:
        t["status"] = "error"
        t["error"] = f"{type(e).__name__}: {e}"


@app.post("/api/verify")
def verify(payload: dict | None = None):
    """视觉验收：拿分镜描述做三选一，看模型能不能从同剧集的其他分镜里认出这一段。"""
    payload = payload or {}
    try:
        g = P.reconcile()
    except SystemExit as e:
        raise HTTPException(404, str(e))

    pool = [r for r in g["rows"] if r.get("action")]
    targets = [r for r in pool if r["status"] == "done"]
    if payload.get("only"):
        keep = set(payload["only"])
        targets = [r for r in targets if r["name"] in keep]
    if len(targets) < 1:
        raise HTTPException(400, "没有可验收的片段（先对账看看有没有素材）")
    if len(pool) < 3:
        raise HTTPException(400, "分镜少于 3 段，凑不出干扰项")

    models = ollama_models()
    if not models:
        raise HTTPException(503, "Ollama 没在跑")
    if VL_MODEL not in models:
        raise HTTPException(503, f"缺少视觉模型，先执行：ollama pull {VL_MODEL}")

    tid = uuid.uuid4().hex[:8]
    TASKS[tid] = {"status": "running", "log": [], "error": None,
                  "result": [], "kind": "verify"}
    threading.Thread(target=_verify_worker, args=(tid, targets, pool), daemon=True).start()
    return {"task": tid, "total": len(targets), "model": VL_MODEL}


# ------------------------------------------------------------------ 渲染

def _worker(tid: str, argv: list[str]):
    with _RENDER_LOCK:
        t = TASKS[tid]
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(ROOT / "build.py")] + argv,
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            for line in proc.stdout:
                t["log"].append(line.rstrip())
            proc.wait()
            t["status"] = "done" if proc.returncode == 0 else "error"
            if proc.returncode != 0:
                t["error"] = "渲染失败，请查看日志"
        except Exception as e:
            t["status"] = "error"
            t["error"] = str(e)


@app.post("/api/render")
def render(payload: dict | None = None):
    payload = payload or {}
    argv = ["--auto", str(CLIP_DIR), "--out", str(OUT_FILE)]
    if payload.get("only"):
        alive = {p.name for p in P.list_clips(CLIP_DIR)}
        only = [n for n in payload["only"] if isinstance(n, str) and n in alive]
        if not only:
            raise HTTPException(400, "选中的片段都不存在了，刷新后再试")
        argv += ["--only", ",".join(only)]
    if payload.get("fit") in ("crop", "pad"):
        argv += ["--fit", payload["fit"]]
    if payload.get("fps"):
        argv += ["--fps", str(payload["fps"])]
    if payload.get("no_sub"):
        argv.append("--no-sub")
    if payload.get("no_bgm"):
        argv.append("--no-bgm")

    tid = uuid.uuid4().hex[:8]
    TASKS[tid] = {"status": "running", "log": [], "error": None,
                  "result": None, "kind": "render"}
    threading.Thread(target=_worker, args=(tid, argv), daemon=True).start()
    return {"task": tid}


@app.get("/api/task/{tid}")
def task(tid: str):
    t = TASKS.get(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    return {"status": t["status"], "log": t["log"], "error": t["error"],
            "kind": t.get("kind", "render"), "result": t.get("result")}


# ------------------------------------------------------------------ Agent

SYSTEM_PROMPT = """你是视频剪辑流水线的操作助手。根据用户的中文需求，输出一个 JSON 动作，不要输出任何多余文字。

可用动作:
{"action":"list"}                              列出当前片段
{"action":"qc"}                                检查片段质量（黑屏/静止/时长/音轨）
{"action":"gaps"}                              对账：分镜脚本里还差哪几段没生成
{"action":"render"}                            直接合成整片
{"action":"render","fit":"crop"}               合成，画面满屏裁剪
{"action":"render","fit":"pad"}                合成，保留完整画面留黑边
{"action":"render","fps":30}                   合成，指定帧率
{"action":"help"}                              用户意图不明确时，返回说明

规则:
- 用户说要"合成/拼接/导出/出片/剪辑" → render
- 用户说要"检查/质检/看看有没有问题/哪段坏了" → qc
- 用户问"还差哪几段/缺什么/还有多少没生成/对账" → gaps
- 用户问"有哪些片段/顺序是什么" → list
- 用户说裁剪填满 → render 带 fit=crop；说别裁掉画面/留黑边 → fit=pad
- 拿不准 → help"""


@app.post("/api/agent")
async def agent(payload: dict):
    text = (payload.get("text") or "").strip()
    if not text:
        return {"reply": "说点什么吧，比如「检查一下片段」或「合成整片」。", "action": None}

    model = payload.get("model") or current_model()
    if not model:
        return {"reply": "没有找到可用的 Ollama 模型，请先 ollama pull 一个。", "action": None}

    try:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(f"{OLLAMA}/api/chat", json={
                "model": model, "think": False, "stream": False, "format": "json",
                "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": text}],
                "options": {"temperature": 0.1, "num_predict": 200},
            })
            data = r.json()
    except Exception as e:
        return {"reply": f"调用本地模型失败：{e}", "action": None}

    raw = (data.get("message") or {}).get("content", "")
    try:
        act = json.loads(raw)
    except Exception:
        act = {"action": "help"}
    name = act.get("action")

    # ---- 执行
    if name == "list":
        clips = P.list_clips(CLIP_DIR)
        if not clips:
            return {"reply": "clips/ 里还没有片段。", "action": act}
        lines = [f"{i}. {c.name}" for i, c in enumerate(clips, 1)]
        return {"reply": f"当前 {len(clips)} 段，顺序如下：\n" + "\n".join(lines), "action": act}

    if name == "qc":
        res = qc()
        rows = res["rows"] if isinstance(res, dict) else []
        if not rows:
            return {"reply": "没有可检查的片段。", "action": act}
        bad = [r for r in rows if r["level"] == "bad"]
        warn = [r for r in rows if r["level"] == "warn"]
        head = f"检查了 {len(rows)} 段：正常 {len(rows)-len(bad)-len(warn)}，警告 {len(warn)}，需重做 {len(bad)}。"
        if bad:
            head += "\n建议重做：" + "、".join(r["name"] for r in bad)
        return {"reply": head, "action": act, "qc": rows}

    if name == "gaps":
        try:
            g = gaps()
        except HTTPException as e:
            return {"reply": str(e.detail), "action": act}
        head = (f"{g['episode']}：共 {g['total']} 段，已完成 {g['done']}，"
                f"还差 {g['missing']} 段。\n"
                f"实际 {g['done_sec']}s / 计划 {g['plan_sec']}s。")
        if g["first_gap"]:
            head += f"接力链断在 {g['first_gap']}，后面的要按顺序补。"
        if g["extra"]:
            head += f"\n另有 {len(g['extra'])} 个片段没被分镜引用：{g['extra'][0]} 等。"
        return {"reply": head, "action": act, "gaps": g}

    if name == "render":
        argv = ["--auto", str(CLIP_DIR), "--out", str(OUT_FILE)]
        for k, flag in (("fit", "--fit"), ("fps", "--fps")):
            if act.get(k):
                argv += [flag, str(act[k])]
        tid = uuid.uuid4().hex[:8]
        TASKS[tid] = {"status": "running", "log": [], "error": None,
                  "result": None, "kind": "render"}
        threading.Thread(target=_worker, args=(tid, argv), daemon=True).start()
        opts = []
        if act.get("fit"):
            opts.append(f"画面 {act['fit']}")
        if act.get("fps"):
            opts.append(f"{act['fps']}fps")
        tail = ("（" + "，".join(opts) + "）") if opts else ""
        return {"reply": f"开始合成{tail}，日志在下方实时滚动。", "action": act, "task": tid}

    return {
        "reply": "我可以帮你：列出片段、质检、合成整片。\n"
                 "例如「检查一下有没有坏的」「合成，别裁掉画面」。",
        "action": act,
    }


# ------------------------------------------------------------------ 测试与服务

@app.get("/api/ping")
def ping():
    return {"ok": True, "model": current_model(), "clips": len(P.list_clips(CLIP_DIR))}


app.mount("/", StaticFiles(directory=str(WEB), html=True), name="web")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--model", default="")
    args = ap.parse_args()

    global MODEL
    MODEL = args.model or MODEL
    os.chdir(ROOT)
    CLIP_DIR.mkdir(exist_ok=True)
    (ROOT / "work").mkdir(exist_ok=True)
    (ROOT / "out").mkdir(exist_ok=True)

    import uvicorn
    print(f"\n  本地地址  http://127.0.0.1:{args.port}")
    print(f"  模型      {current_model() or '（未发现，请先 ollama pull）'}")
    print(f"  素材目录  {CLIP_DIR}\n")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
