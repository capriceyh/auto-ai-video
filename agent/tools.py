# -*- coding: utf-8 -*-
"""
工具注册表。

权限模型（当前阶段）：只读 + 合成。
    能看：片段、分镜、对账、质检、验收、成片信息
    能做：渲染合成
    不能做：删片段、改名、覆盖分镜、改顺序 —— 这些是破坏性操作，
            误判一次就可能丢掉素材，所以不交给概率性组件决定。

每个工具返回 dict，既喂给模型（JSON），也能被界面直接渲染。
"""

import json
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
CLIP_DIR = ROOT / "clips"
OUT_FILE = ROOT / "out" / "final.mp4"
SB_FILE = ROOT / "build" / "storyboard.json"

# 渲染和 web 的 /api/render 共用同一把锁：两路同时跑 ffmpeg 会抢同一个输出文件
RENDER_LOCK = threading.Lock()


def _P():
    """延迟导入 build.py：它导入时会做路径处理，放在模块顶层容易形成环。"""
    import build
    return build


@dataclass
class Tool:
    name: str
    desc: str
    params: dict                     # JSON Schema 的 properties
    fn: Callable[..., dict]
    kind: str = "read"               # read | write
    spec_extra: dict = field(default_factory=dict)

    def spec(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.desc,
                "parameters": {
                    "type": "object",
                    "properties": self.params,
                    "required": [k for k, v in self.params.items() if v.get("required")],
                },
            },
        }


# ------------------------------------------------------------------ 只读

def t_list_clips() -> dict:
    """按合成顺序列出片段。"""
    P = _P()
    files = P.list_clips(CLIP_DIR)
    rows = []
    for i, f in enumerate(files, 1):
        try:
            info = P.probe(f)
        except Exception:
            info = {}
        rows.append({
            "idx": i,
            "name": f.name,
            "sec": round(info.get("duration") or 0, 2),
            "size_mb": round(f.stat().st_size / 1048576, 1),
            "audio": bool(info.get("has_audio")),
            "transition": (P.parse_inline_transition(f.stem) or {}).get("type"),
        })
    return {"count": len(rows), "clips": rows,
            "total_sec": round(sum(r["sec"] for r in rows), 1),
            "order_custom": bool(P.read_order(CLIP_DIR))}


def t_storyboard() -> dict:
    """读当前生效的分镜脚本。"""
    if not SB_FILE.exists():
        return {"exists": False,
                "hint": "还没有分镜。可以先让用户在页面上传一份，或从模板开始"}
    try:
        d = json.loads(SB_FILE.read_text(encoding="utf-8-sig"))
    except Exception as e:
        return {"exists": True, "error": f"分镜文件读不出来：{e}"}
    shots = d.get("shots") or []
    return {
        "exists": True,
        "episode": d.get("episode", ""),
        "style": (d.get("style") or "")[:120],
        "shot_count": len(shots),
        "shots": [{
            "id": s.get("id"),
            "sec": s.get("sec"),
            "clip": s.get("clip"),
            "line": s.get("line", ""),
            "action": (s.get("action") or "")[:100],
        } for s in shots],
    }


def t_reconcile() -> dict:
    """分镜 vs 素材对账。"""
    P = _P()
    try:
        g = P.reconcile()
    except SystemExit as e:
        return {"error": str(e)}
    return {
        "episode": g["episode"],
        "total": g["total"], "done": g["done"], "missing": g["missing"],
        "plan_sec": g["plan_sec"], "done_sec": g["done_sec"],
        "first_gap": g["first_gap"],
        "extra_clips": g["extra"],
        "rows": [{
            "id": r["id"], "name": r["name"], "status": r["status"],
            "sec": r["sec"], "line": r["line"],
            "issues": r["issues"],
        } for r in g["rows"]],
    }


def t_qc() -> dict:
    """确定性质检：黑屏、静止、时长、音轨。"""
    import contextlib
    import io

    P = _P()
    from types import SimpleNamespace
    try:
        # qc_scan 会往 stdout 打表格，这里吃掉——否则会串到终端/SSE 输出里
        with contextlib.redirect_stdout(io.StringIO()):
            rows = P.qc_scan(CLIP_DIR, SimpleNamespace())
    except SystemExit as e:
        return {"error": str(e)}
    bad = [r for r in rows if r["level"] == "bad"]
    warn = [r for r in rows if r["level"] == "warn"]
    return {
        "count": len(rows),
        "ok": len(rows) - len(bad) - len(warn),
        "warn": len(warn), "bad": len(bad),
        "rows": [{
            "name": r["name"], "score": r["score"], "level": r["level"],
            "sec": round(r["dur"], 2),
            "issues": [f"{n}: {v}" for n, v, lv in r["issues"]],
        } for r in rows],
    }


def t_verify(only: list | None = None) -> dict:
    """视觉验收：三选一判别，画面是否对得起分镜。慢，按需调用。"""
    from agent import vision as V

    P = _P()
    try:
        g = P.reconcile()
    except SystemExit as e:
        return {"error": str(e)}

    pool = [r for r in g["rows"] if r.get("action")]
    targets = [r for r in pool if r["status"] == "done"]
    if only:
        keep = {str(x) for x in only}
        targets = [r for r in targets if r["name"] in keep]
    if not targets:
        return {"error": "没有可验收的片段——对账里没有已完成且分镜给了 action 的段"}
    if len(pool) < 3:
        return {"error": f"分镜只有 {len(pool)} 段，凑不出三选一的干扰项"}

    rows = []
    for r in targets:
        try:
            res = V.verify_one(r, pool, CLIP_DIR / r["name"])
        except Exception as e:
            rows.append({"id": r["id"], "name": r["name"], "error": str(e)})
            continue
        rows.append({
            "id": r["id"], "name": r["name"],
            "match": res["score"], "ok": res["ok"],
            "saw": res["see"], "picked": res.get("pick"),
            "should_be": res.get("answer"), "cached": res.get("cached", False),
        })
    ok = sum(1 for r in rows if r.get("ok"))
    return {"count": len(rows), "ok": ok, "rows": rows, "model": V.VL_MODEL}


def t_output() -> dict:
    """当前成片信息。"""
    P = _P()
    if not OUT_FILE.exists():
        return {"exists": False}
    info = P.probe(OUT_FILE)
    return {
        "exists": True,
        "size_mb": round(OUT_FILE.stat().st_size / 1048576, 1),
        "sec": round(info.get("duration") or 0, 1),
        "w": info.get("width"), "h": info.get("height"),
        "mtime": time.strftime("%m-%d %H:%M", time.localtime(OUT_FILE.stat().st_mtime)),
    }


# ------------------------------------------------------------------ 写：仅合成

def t_render(only: list | None = None, fit: str = "", fps: int = 0,
             no_sub: bool = False, no_bgm: bool = False,
             dry_run: bool = False) -> dict:
    """
    调 build.py 出片。阻塞到渲染结束——agent 循环里可以看到"正在渲染"。
    这是唯一允许 agent 主动触发的写操作，产物是 out/final.mp4。
    """
    P = _P()
    argv = ["--auto", str(CLIP_DIR), "--out", str(OUT_FILE)]
    if only:
        alive = {p.name for p in P.list_clips(CLIP_DIR)}
        keep = [n for n in (str(x) for x in only) if n in alive]
        if not keep:
            return {"ok": False, "error": "指定的片段都不存在",
                    "alive": sorted(alive)}
        argv += ["--only", ",".join(keep)]
    if fit in ("crop", "pad"):
        argv += ["--fit", fit]
    if fps:
        argv += ["--fps", str(int(fps))]
    if no_sub:
        argv.append("--no-sub")
    if no_bgm:
        argv.append("--no-bgm")
    if dry_run:
        argv.append("--dry-run")

    t0 = time.time()
    with RENDER_LOCK:
        try:
            p = subprocess.run(
                [sys.executable, "-u", str(ROOT / "build.py")] + argv,
                cwd=str(ROOT), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=900,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "渲染超过 15 分钟，已中断"}

    log = (p.stdout or "") + (p.stderr or "")
    tail = [ln for ln in log.splitlines() if ln.strip()][-12:]
    return {
        "ok": p.returncode == 0,
        "seconds": round(time.time() - t0, 1),
        "argv": argv,
        "log_tail": tail,
        "output": t_output() if p.returncode == 0 else None,
        "error": None if p.returncode == 0 else "build.py 返回非零",
    }


# ------------------------------------------------------------------ 注册

TOOLS: list[Tool] = [
    Tool("list_clips", "按合成顺序列出 clips 里的片段：名字、时长、音量轨、转场。",
         {}, t_list_clips),
    Tool("read_storyboard", "读当前生效的分镜脚本：集数、风格、每段的 id/秒数/对应文件名/台词/动作描述。",
         {}, t_storyboard),
    Tool("reconcile", "分镜与实际素材对账：这一集还差哪几段、接力链断在哪、有哪些片段没被引用。",
         {}, t_reconcile),
    Tool("qc_clips", "确定性质检：黑屏、静止、时长、音轨缺失。不需要模型，秒级返回。",
         {}, t_qc),
    Tool("verify_clips",
         "视觉验收：用视觉模型判断已生成片段的画面是否符合分镜描述（三选一判别）。慢，每段 0.4~1 秒。",
         {"only": {"type": "array", "items": {"type": "string"},
                   "description": "只验收这些文件名；不传则验收全部已完成的段"}},
         t_verify),
    Tool("output_info", "当前成片的信息：是否存在、大小、时长、分辨率、生成时间。",
         {}, t_output),
    Tool("render_film",
         "按当前顺序合成整片，或只合成指定片段。这是唯一会真正写文件的操作，耗时几十秒。",
         {"only": {"type": "array", "items": {"type": "string"},
                   "description": "只合成这些文件名，顺序仍按卡片顺序；不传则全部"},
          "fit": {"type": "string", "enum": ["crop", "pad"],
                  "description": "crop=裁掉多余画面填满，pad=保留完整画面留黑边"},
          "fps": {"type": "integer", "description": "输出帧率，不传用默认"},
          "no_sub": {"type": "boolean", "description": "不烧字幕"},
          "no_bgm": {"type": "boolean", "description": "不加背景音乐"},
          "dry_run": {"type": "boolean", "description": "只演算不落盘，用于确认参数"}},
         t_render, kind="write"),
]

BY_NAME = {t.name: t for t in TOOLS}


def specs() -> list[dict]:
    return [t.spec() for t in TOOLS]


def call(name: str, args: dict) -> dict:
    """执行工具。未知工具、参数错都在这里收口，不把异常抛给循环。"""
    t = BY_NAME.get(name)
    if not t:
        return {"error": f"没有这个工具：{name}", "available": list(BY_NAME)}
    try:
        return t.fn(**(args or {}))
    except TypeError as e:
        return {"error": f"参数不对：{e}"}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
