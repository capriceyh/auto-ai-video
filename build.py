#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto-ai-video —— AI 短剧自动装配流水线

把逐段生成的 AI 片段，按 episode.json 的声明装配成成片：

    归一化(normalize) -> 分组拼接(group) -> 转场(xfade) -> 字幕/配乐/响度(finalize)

设计要点（对应四个经典问题）：
  1. EDL 套片        —— 清单即剪辑决策，不碰时间线
  2. 格式归一化      —— 拼接前强制统一 分辨率/帧率/像素格式/采样率，无音轨自动补静音
  3. 声明式装配      —— 描述结果，不描述操作
  4. 增量构建        —— 按 (文件指纹 + 目标规格) 缓存中间件，只重算变了的段

用法：
    python build.py                     # 用 build/episode.json 渲染
    python build.py -p other.json       # 指定清单
    python build.py --dry-run           # 只打印计划，不动手
    python build.py --auto clips/       # 按文件名顺序自动收集片段（无需写 clips 数组）
    python build.py --clean-cache       # 清空 work/ 缓存
"""

import argparse
import base64
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"

VALID_TRANSITIONS = {
    "fade", "fadeblack", "fadewhite", "dissolve", "pixelize", "distance", "hblur",
    "wipeleft", "wiperight", "wipeup", "wipedown",
    "slideleft", "slideright", "slideup", "slidedown",
    "circleopen", "circleclose", "radial",
    "smoothleft", "smoothright", "smoothup", "smoothdown",
}

DEFAULT_SPEC = {
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "sample_rate": 48000,
    "crf": 20,
    "preset": "medium",
    "fit": "crop",   # crop=满屏居中裁剪 | pad=保画留黑边
}


# ---------------------------------------------------------------- 基础设施

def run(cmd, quiet=True):
    """执行命令，失败时抛出可读错误。"""
    p = subprocess.run(
        [str(c) for c in cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if p.returncode != 0:
        tail = (p.stderr or "").strip().splitlines()[-25:]
        raise RuntimeError(
            "ffmpeg 执行失败:\n  " + " ".join(str(c) for c in cmd)
            + "\n--- stderr ---\n" + "\n".join(tail)
        )
    if not quiet and p.stdout:
        print(p.stdout)
    return p


def probe(path):
    """探测媒体信息。"""
    p = run(["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path])
    d = json.loads(p.stdout)
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), None)
    if v is None:
        raise ValueError(f"没有视频流: {path}")

    num, _, den = (v.get("r_frame_rate") or "30/1").partition("/")
    try:
        fps = round(float(num) / float(den or 1), 3)
    except ZeroDivisionError:
        fps = 30.0

    dur = d.get("format", {}).get("duration") or v.get("duration") or 0
    return {
        "path": str(path),
        "duration": round(float(dur), 3),
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "fps": fps,
        "has_audio": a is not None,
        "sample_rate": int(a["sample_rate"]) if a and a.get("sample_rate") else None,
        "channels": int(a["channels"]) if a and a.get("channels") else None,
    }


def rel(path):
    """转成 ffmpeg filter 里安全的相对路径（正斜杠、无盘符冒号）。"""
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        raise ValueError(f"文件必须位于项目目录 {ROOT} 内，filter 才能安全引用: {path}")


# ---------------------------------------------------------------- 字幕

def srt_to_ass(srt_path, ass_path, spec, style=None):
    """SRT -> ASS，按目标分辨率自动算字号，避免手写 force_style 的转义地狱。"""
    style = style or {}
    h = spec["height"]
    font_size = int(style.get("font_size") or max(28, round(h * 0.036)))
    margin_v = int(style.get("margin_v") or round(h * 0.075))
    font = style.get("font") or "Source Han Sans SC"
    outline = style.get("outline", 3)
    alignment = style.get("alignment", 2)  # 2=底部居中

    text = Path(srt_path).read_text(encoding="utf-8-sig", errors="replace")

    blocks = []
    for raw in text.replace("\r\n", "\n").split("\n\n"):
        lines = [l for l in raw.split("\n") if l.strip()]
        if not lines:
            continue
        if lines[0].strip().isdigit():
            lines = lines[1:]
        if not lines or "-->" not in lines[0]:
            continue
        tline = lines[0]
        start, _, end = tline.partition("-->")
        content = r"\N".join(lines[1:]).replace("{", "(").replace("}", ")")

        def conv(t):
            t = t.strip().replace(",", ".")
            h_, m_, s_ = t.split(":")
            return f"{int(h_)}:{int(m_):02d}:{float(s_):05.2f}"

        blocks.append(f"Dialogue: 0,{conv(start)},{conv(end)},Default,,0,0,0,,{content}")

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {spec['width']}
PlayResY: {spec['height']}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,1,0,1,{outline},1,{alignment},60,60,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    Path(ass_path).write_text(header + "\n".join(blocks) + "\n", encoding="utf-8")
    return Path(ass_path)


# ---------------------------------------------------------------- 阶段 1：归一化

def normalize(info, spec, trim, out_dir, force=False):
    """
    把任意规格的片段统一成 target spec。
    缓存键 = 文件(size+mtime) + 目标规格 + trim，实现增量构建。
    """
    st = os.stat(info["path"])
    key = hashlib.sha1()
    key.update(f"{info['path']}|{st.st_size}|{int(st.st_mtime)}".encode())
    key.update(json.dumps({"spec": spec, "trim": trim}, sort_keys=True).encode())
    out = out_dir / f"n_{key.hexdigest()[:12]}.mp4"
    if out.exists() and not force:
        return out, True

    w, h, fps, sr = spec["width"], spec["height"], spec["fps"], spec["sample_rate"]
    start = float(trim[0]) if trim and len(trim) > 0 and trim[0] is not None else 0.0
    end = trim[1] if trim and len(trim) > 1 else None
    dur = (float(end) - start) if end is not None else max(0.1, info["duration"] - start)

    if spec.get("fit", "crop") == "crop":
        # 满屏：等比放大到覆盖画布，再居中裁掉溢出部分（短剧标准做法）
        geo = (f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,"
               f"crop={w}:{h}")
    else:
        # 保画：等比缩到画布内，两侧补黑边（不丢任何画面）
        geo = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,"
               f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black")
    vf = f"{geo},setsar=1,fps={fps},format=yuv420p"

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", info["path"]]
    if not info["has_audio"]:
        # 关键一步：无音轨的 AI 片段补静音，否则 concat/xfade 整条链会失败
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r={sr}:cl=stereo"]

    cmd += ["-t", f"{dur:.3f}", "-vf", vf]
    cmd += ["-map", "0:v:0"]
    cmd += ["-map", "0:a:0" if info["has_audio"] else "1:a:0"]
    cmd += [
        "-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", str(sr), "-ac", "2", "-b:a", "192k",
        "-video_track_timescale", "90000",
        str(out),
    ]
    run(cmd)
    return out, False


# ---------------------------------------------------------------- 阶段 2：拼接与转场

def concat_group(paths, out):
    """组内硬切：concat filter（保证音画同步，比 demuxer copy 稳）。"""
    if len(paths) == 1:
        return Path(paths[0])
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for p in paths:
        cmd += ["-i", str(p)]
    pads = "".join(f"[{i}:v][{i}:a]" for i in range(len(paths)))
    fc = f"{pads}concat=n={len(paths)}:v=1:a=1[vout][aout]"
    cmd += ["-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            "-video_track_timescale", "90000",
            str(out)]
    run(cmd)
    return Path(out)


def xfade_chain(segs, links, out):
    """组间转场：链式 xfade / acrossfade，offset 按累计时长精确计算。"""
    if len(segs) == 1:
        return Path(segs[0])

    durs = [probe(s)["duration"] for s in segs]
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for s in segs:
        cmd += ["-i", str(s)]

    fc, vprev, aprev = [], "[vp0]", "[ap0]"
    # 关键：xfade 要求所有输入 timebase 一致，先统一到 1/90000 并把 PTS 归零，
    # 否则 concat 产物(1/15360) 与归一化产物(1/90000) 混用会直接报错。
    for i in range(len(segs)):
        fc.append(f"[{i}:v]settb=expr=1/90000,setpts=PTS-STARTPTS[vp{i}]")
        fc.append(f"[{i}:a]asetpts=PTS-STARTPTS[ap{i}]")

    acc = durs[0]
    for i, link in enumerate(links, start=1):
        t = float(link["duration"])
        trans = link["type"]
        if acc - t <= 0.1:
            raise ValueError(f"第 {i} 段太短，无法容纳 {t}s 转场（累计时长 {acc:.2f}s）")
        offset = acc - t
        fc.append(
            f"{vprev}[vp{i}]xfade=transition={trans}:duration={t:.3f}:offset={offset:.3f}[vx{i}]"
        )
        fc.append(f"{aprev}[ap{i}]acrossfade=d={t:.3f}:c1=tri:c2=tri[ax{i}]")
        vprev, aprev = f"[vx{i}]", f"[ax{i}]"
        acc = acc + durs[i] - t

    cmd += ["-filter_complex", ";".join(fc), "-map", vprev, "-map", aprev,
            "-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            str(out)]
    run(cmd)
    return Path(out)


# ---------------------------------------------------------------- 阶段 3：字幕 / 配乐 / 响度

def finalize(video, out, spec):
    """烧字幕 + 混 BGM + 响度标准化，一次编码完成。"""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(video)]

    fc, vmap, amap = [], "0:v", "0:a"
    need_encode = False

    sub = spec.get("subtitle")
    if sub:
        if sub["path"].suffix.lower() == ".srt":
            ass = WORK / "subs.ass"
            srt_to_ass(sub["path"], ass, spec, sub.get("style"))
            sub_path = rel(ass)
        else:
            sub_path = rel(sub["path"])
        fc.append(f"[0:v]ass={sub_path}[vsub]")
        vmap = "[vsub]"
        need_encode = True

    bgm = spec.get("bgm")
    loud = spec.get("loudnorm")
    if bgm:
        cmd += ["-stream_loop", "-1", "-i", rel(bgm["path"])]
        vol = float(bgm.get("volume", 0.12))
        fade_out = float(bgm.get("fade_out", 1.5))
        dur = probe(video)["duration"]
        fc.append(f"[1:a]volume={vol},afade=t=out:st={max(0, dur - fade_out):.2f}:d={fade_out}[abgm]")
        fc.append("[0:a][abgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[amix]")
        amap = "[amix]"
        need_encode = True

    if loud:
        target_i = loud if isinstance(loud, (int, float)) else -14.0
        src = amap if amap.startswith("[") else "[0:a]"
        if src == "[0:a]" and amap == "0:a":
            fc.append(f"[0:a]loudnorm=I={target_i}:TP=-1.5:LRA=11[aloud]")
        else:
            fc.append(f"{src}loudnorm=I={target_i}:TP=-1.5:LRA=11[aloud]")
        amap = "[aloud]"
        need_encode = True

    if not need_encode:
        shutil.copy2(video, out)
        return Path(out)

    cmd += ["-filter_complex", ";".join(fc), "-map", vmap, "-map", amap]
    cmd += ["-c:v", "libx264", "-crf", str(spec["crf"]), "-preset", spec["preset"],
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
            str(out)]
    run(cmd)
    return Path(out)


# ---------------------------------------------------------------- 主流程

def load_manifest(path, auto_dir=None):
    if path and Path(path).exists():
        m = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    else:
        m = {}
    m.setdefault("video", {})
    m.setdefault("audio", {})
    m.setdefault("clips", [])

    if auto_dir:
        base = Path(auto_dir).resolve()
        files = sorted(
            [p for p in base.iterdir()
             if p.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}],
            key=lambda p: p.name,
        )
        if not files:
            raise SystemExit(f"{auto_dir} 里没有视频文件")
        m["clips"] = [{"file": str(p.relative_to(ROOT).as_posix())} for p in files]
    return m


def build(manifest, dry_run=False, force=False, keep_intermediate=False):
    spec = dict(DEFAULT_SPEC)
    spec.update(manifest.get("video", {}))
    audio_cfg = manifest.get("audio", {})
    for k in ("sample_rate",):
        if k in audio_cfg:
            spec[k] = audio_cfg[k]

    clips_in = manifest.get("clips") or []
    if not clips_in:
        raise SystemExit("清单里没有 clips。用 --auto clips/ 或手写 clips 数组。")

    out_path = ROOT / manifest.get("output", "out/final.mp4")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(exist_ok=True)

    # ---- 探测 + 体检
    print(f"\n{'='*66}\n  {manifest.get('title', '未命名')}  ·  {spec['width']}x{spec['height']} @{spec['fps']}fps\n{'='*66}")
    infos, warnings = [], []
    for i, c in enumerate(clips_in, 1):
        p = ROOT / c["file"]
        if not p.exists():
            raise SystemExit(f"片段缺失: {p}")
        info = probe(p)
        info["trim"] = c.get("trim")
        infos.append(info)

        flags = []
        if (info["width"], info["height"]) != (spec["width"], spec["height"]):
            flags.append(f"{info['width']}x{info['height']}")
        if abs(info["fps"] - spec["fps"]) > 0.01:
            flags.append(f"{info['fps']}fps")
        if not info["has_audio"]:
            flags.append("无音轨→补静音")
        if info["sample_rate"] and info["sample_rate"] != spec["sample_rate"]:
            flags.append(f"{info['sample_rate']}Hz")
        mark = ("  [" + ", ".join(flags) + "]") if flags else ""
        if flags:
            warnings.append(f"#{i:02d} {p.name}: {', '.join(flags)}")
        print(f"  #{i:02d} {p.name:<26} {info['duration']:>6.2f}s{mark}")

    # ---- 归一化
    print(f"\n[1/3] 归一化 ({len(infos)} 段)")
    normed, hits = [], 0
    for i, info in enumerate(infos, 1):
        p, cached = normalize(info, spec, info["trim"], WORK, force=force)
        hits += 1 if cached else 0
        normed.append(p)
        print(f"  {'缓存' if cached else '渲染'}  #{i:02d} -> {p.name}")
    print(f"  缓存命中 {hits}/{len(infos)}")

    # ---- 分组：连续硬切的段合成一组，组之间才走转场
    groups, links = [[normed[0]]], []
    for i in range(1, len(normed)):
        tr = clips_in[i].get("transition") or {}
        if tr.get("type") in VALID_TRANSITIONS and float(tr.get("duration", 0)) > 0:
            links.append({"type": tr["type"], "duration": float(tr["duration"])})
            groups.append([normed[i]])
        else:
            groups[-1].append(normed[i])

    print(f"\n[2/3] 拼接：{len(groups)} 组 / {len(links)} 个转场")
    for i, g in enumerate(groups, 1):
        label = f"{links[i - 2]['type']} {links[i - 2]['duration']}s" if i > 1 else "—"
        print(f"  组{i}: {len(g)} 段   ←转场 {label}")

    if dry_run:
        print(f"\n[dry-run] 将输出到 {out_path}")
        return

    seg_paths = []
    for i, g in enumerate(groups, 1):
        seg_paths.append(concat_group(g, WORK / f"g{i}.mp4"))
    staged = xfade_chain(seg_paths, links, WORK / "staged.mp4")
    print(f"  合并后时长 {probe(staged)['duration']:.2f}s")

    # ---- 收尾
    print("\n[3/3] 字幕 / 配乐 / 响度")
    sub_cfg = manifest.get("subtitle")
    if sub_cfg:
        sp = ROOT / sub_cfg["file"]
        if not sp.exists():
            raise SystemExit(f"字幕文件缺失: {sp}")
        spec["subtitle"] = {"path": sp, "style": sub_cfg.get("style")}
        print(f"  字幕: {sp.name}")
    bgm_cfg = manifest.get("bgm")
    if bgm_cfg:
        bp = ROOT / bgm_cfg["file"]
        if not bp.exists():
            raise SystemExit(f"BGM 缺失: {bp}")
        spec["bgm"] = {"path": bp, "volume": bgm_cfg.get("volume", 0.12),
                       "fade_out": bgm_cfg.get("fade_out", 1.5)}
        print(f"  BGM: {bp.name} @ {spec['bgm']['volume']}")
    if audio_cfg.get("loudnorm") is not None:
        spec["loudnorm"] = audio_cfg["loudnorm"]
        print(f"  响度标准化: {spec['loudnorm']} LUFS")

    finalize(staged, out_path, spec)
    if not keep_intermediate:
        for f in WORK.glob("g*.mp4"):
            f.unlink(missing_ok=True)
        (WORK / "staged.mp4").unlink(missing_ok=True)

    result = probe(out_path)
    print(f"\n{'='*66}")
    print(f"  完成: {out_path}")
    print(f"  时长 {result['duration']:.2f}s  ·  {result['width']}x{result['height']} @{result['fps']}fps")
    print(f"  体积 {out_path.stat().st_size / 1024 / 1024:.1f} MB")
    if warnings:
        print(f"\n  归一化处理了 {len(warnings)} 段异构素材:")
        for w in warnings:
            print(f"    - {w}")
    print(f"{'='*66}\n")


def extract_refs(clip_dir, ref_dir):
    """
    为每一段提取末帧，作为"下一段"图生视频的首帧参考。

    这是拿掉接缝跳变的唯一有效手段：让下一段的第 1 帧在物理上就等于
    上一段的最后 1 帧，接缝处的 SSIM 会高于段内正常运动的帧差，
    硬切也看不出断点。剪辑端的转场只能掩盖，不能修复。
    """
    files = sorted(
        [p for p in Path(clip_dir).resolve().iterdir()
         if p.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".m4v"}],
        key=lambda p: p.name,
    )
    if len(files) < 2:
        print(f"{clip_dir} 里不足 2 段，无需接力")
        return

    ref_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n为 {len(files) - 1} 处接缝生成首帧参考")
    for i in range(len(files) - 1):
        src, nxt = files[i], files[i + 1]
        out = ref_dir / f"{nxt.stem}__首帧取自_{src.stem}.jpg"
        # -sseof 取末段 0.1s 内的第一帧，比按帧号计算更耐 VFR
        run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-sseof", "-0.1", "-i", src, "-frames:v", "1", "-q:v", "1", out])
        print(f"  {src.name} 末帧 -> {out.relative_to(ROOT)}")

    print("\n下一步：把上面每张图作为对应片段的 image 输入重新生成，prompt 只描述【动作如何继续】，")
    print("        不要重复描述人物长相和场景——那些已经由首帧固定了。\n")


CLEAN_CSS = """
* { box-sizing: border-box; }
body {
  margin: 0; padding: 40px 32px 72px; background: #fff; color: #292D35;
  font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
  font-size: 13px; line-height: 1.6;
}
.wrap { max-width: 1440px; margin: 0 auto; }
h1 { font-size: 20px; font-weight: 500; margin: 0 0 6px; letter-spacing: -0.01em; }
.sub { color: #6B7280; font-size: 13px; margin-bottom: 20px; }
.stats { display: flex; gap: 28px; padding: 16px 20px; background: #F7F8FA;
  border: 1px solid #C8CBD1; border-radius: 4px; margin-bottom: 16px; }
.stat b { display: block; font-size: 20px; font-weight: 500; line-height: 1.2; }
.stat span { font-size: 12px; color: #6B7280; }
.howto { padding: 16px 20px; border: 1px solid #C8CBD1; border-left: 3px solid #105CF4;
  border-radius: 4px; margin-bottom: 28px; background: #FCFCFD; }
.howto ol { margin: 8px 0 0; padding-left: 20px; color: #292D35; }
.howto li { margin-bottom: 4px; }
.howto code { background: #EFF1F4; padding: 1px 5px; border-radius: 3px;
  font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
table { width: 100%; border-collapse: collapse; }
thead th { text-align: left; font-size: 12px; font-weight: 500; color: #6B7280;
  padding: 8px 10px; border-bottom: 1px solid #C8CBD1; white-space: nowrap; }
td { padding: 14px 10px; border-bottom: 1px solid #EAECEF; vertical-align: top; }
tr:hover td { background: #FAFBFC; }
.id { font-family: ui-monospace, Consolas, monospace; font-size: 12px;
  color: #6B7280; white-space: nowrap; }
.thumb { width: 112px; }
.thumb img, .thumb .none { width: 100px; height: 175px; border-radius: 4px; display: block; }
.thumb img { border: 1px solid #E4E6EA; object-fit: cover; }
.thumb .none { border: 1px dashed #D5D8DD; display: flex; flex-direction: column;
  align-items: center; justify-content: center; text-align: center;
  font-size: 11px; line-height: 1.5; color: #9CA3AF; }
.thumb .none span { font-size: 10px; color: #B4B2A9; }
.line { font-weight: 500; margin-bottom: 4px; }
.act { color: #4B5059; }
.hand { color: #9CA3AF; font-size: 12px; margin-top: 3px; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 4px;
  font-size: 11px; font-weight: 500; white-space: nowrap; }
.done { color: #0B7A56; background: #E6F5EF; }
.ready { color: #105CF4; background: #EBF2FE; }
.blocked { color: #9A5B02; background: #FCF4E4; }
.todo { color: #6B7280; background: #F3F4F6; }
.mm { font-size: 11px; color: #9CA3AF; margin-top: 5px; }
.prompt { width: 40%; font-family: ui-monospace, Consolas, monospace; font-size: 11px;
  line-height: 1.65; color: #374151; cursor: text; }
.prompt:hover { color: #105CF4; }
footer { margin-top: 32px; padding-top: 16px; border-top: 1px solid #EAECEF;
  font-size: 12px; color: #9CA3AF; }
"""

CLEAN_JS = """
function selectText(el) {
  var r = document.createRange(), s = window.getSelection();
  r.selectNodeContents(el); s.removeAllRanges(); s.addRange(r);
}
"""


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _thumb_b64(path, width=200, quality=6):
    """压成缩略图再内联 base64，保证 HTML 是单文件、可直接分享。"""
    tmp = WORK / "_thumb.jpg"
    WORK.mkdir(exist_ok=True)
    run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-i", path, "-vf", f"scale={width}:-1", "-q:v", str(quality), tmp])
    data = base64.b64encode(tmp.read_bytes()).decode()
    tmp.unlink(missing_ok=True)
    return f"data:image/jpeg;base64,{data}"


def build_relay_plan(sb_path):
    """
    把分镜脚本变成"批量接力清单"：每段一行，标明生成模式、参考图、prompt、状态。

    状态机是批量接力最容易做错的地方（接力的本质是一条依赖链，不能跳段）：
      s01        -> 纯文生，无参考图
      s02..sN    -> 图生视频，参考图 = 上一段末帧
          上一段已完成 -> 可生成（参考图自动从末帧提取）
          上一段未完成 -> 阻塞（必须先完成上一段）
    """
    sb = json.loads(Path(sb_path).read_text(encoding="utf-8-sig"))
    shots = sb.get("shots", [])
    if not shots:
        raise SystemExit("分镜脚本里没有 shots")
    style = sb.get("style", "")
    ref_crop = float(sb.get("ref_crop") or 0)
    ref_dir = ROOT / "refs"
    ref_dir.mkdir(exist_ok=True)

    rows = []
    for i, s in enumerate(shots):
        sid = s["id"]
        clip_rel = s.get("clip") or f"clips/{sid}.mp4"
        clip = ROOT / clip_rel
        exists = clip.exists()

        if i == 0:
            mode = "纯文生"
            ref_rel, ref_img = "", None
            prompt = f"{style}。{s['action']}。结尾定格：{s['handoff']}"
            status, cls = ("已完成", "done") if exists else ("待生成", "todo")
        else:
            prev = shots[i - 1]
            prev_clip = ROOT / (prev.get("clip") or f"clips/{prev['id']}.mp4")
            ref_path = ref_dir / f"{sid}__首帧取自_{prev['id']}.jpg"
            ref_rel = ref_path.relative_to(ROOT).as_posix()
            mode = "图生视频"
            prompt = (f"承接首帧，保持人物、服装、光线与场景不变。"
                      f"{s['action']}。结尾定格：{s['handoff']}")

            if prev_clip.exists():
                # 上一段若被重新生成（mtime 更新），旧参考图必须失效重提
                stale = (not ref_path.exists()
                         or ref_path.stat().st_mtime < prev_clip.stat().st_mtime)
                if stale:
                    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                           "-sseof", "-0.1", "-i", prev_clip]
                    # 生成端的水印会顺着首帧传染给后续每一段，必要时四边各裁一点
                    if ref_crop > 0:
                        cmd += ["-vf",
                                f"crop=iw*{1 - 2 * ref_crop:.4f}:ih*{1 - 2 * ref_crop:.4f}"
                                f":iw*{ref_crop:.4f}:ih*{ref_crop:.4f}"]
                    cmd += ["-frames:v", "1", "-q:v", "1", ref_path]
                    run(cmd)
                ref_img = ref_path
                status, cls = ("已完成", "done") if exists else ("可生成", "ready")
            else:
                ref_img = None
                status, cls = ("阻塞", "blocked")

        rows.append({
            "id": sid, "sec": s.get("sec", 5), "line": s.get("line", ""),
            "action": s["action"], "handoff": s["handoff"], "mode": mode,
            "ref_rel": ref_rel, "ref_img": ref_img, "prompt": prompt,
            "status": status, "cls": cls, "is_first": i == 0,
        })

    # ---- CSV
    csv_path = ROOT / "build" / "relay_plan.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["镜号", "时长s", "字幕", "动作", "结尾定格", "生成模式", "参考图", "状态", "Prompt"])
        for r in rows:
            w.writerow([r["id"], r["sec"], r["line"], r["action"], r["handoff"],
                        r["mode"], r["ref_rel"], r["status"], r["prompt"]])

    # ---- HTML
    done = sum(1 for r in rows if r["status"] == "已完成")
    ready = sum(1 for r in rows if r["status"] == "可生成")
    blocked = sum(1 for r in rows if r["status"] == "阻塞")
    todo = sum(1 for r in rows if r["status"] == "待生成")
    total_sec = sum(r["sec"] for r in rows)

    body = []
    for r in rows:
        if r["ref_img"]:
            thumb = f'<img src="{_thumb_b64(r["ref_img"])}" alt="首帧参考">'
        elif r["is_first"]:
            thumb = '<div class="none">纯文生<span>无需参考图</span></div>'
        else:
            thumb = '<div class="none">等待<span>上一段未生成</span></div>'
        body.append(f"""<tr>
<td class="id">{_esc(r['id'])}<br><span style="color:#B4B2A9">{r['sec']}s</span></td>
<td class="thumb">{thumb}</td>
<td><div class="line">{_esc(r['line'])}</div><div class="act">{_esc(r['action'])}</div>
<div class="hand">定格：{_esc(r['handoff'])}</div></td>
<td><span class="badge {r['cls']}">{r['status']}</span><div class="mm">{r['mode']}</div></td>
<td class="prompt" onclick="selectText(this)">{_esc(r['prompt'])}</td>
</tr>""")

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(sb.get('episode', '接力清单'))} · 接力清单</title>
<style>{CLEAN_CSS}</style></head>
<body><div class="wrap">
<h1>{_esc(sb.get('episode', '接力清单'))}</h1>
<div class="sub">统一风格锚点：{_esc(style)}</div>

<div class="stats">
  <div class="stat"><b>{len(rows)}</b><span>总段数</span></div>
  <div class="stat"><b>{total_sec}s</b><span>成片时长</span></div>
  <div class="stat"><b>{done}</b><span>已完成</span></div>
  <div class="stat"><b>{ready}</b><span>可生成</span></div>
  <div class="stat"><b>{blocked}</b><span>阻塞</span></div>
  <div class="stat"><b>{todo}</b><span>待生成</span></div>
</div>

<div class="howto">
<b>怎么用</b>
<ol>
<li>按顺序从 s01 开始生成。<code>纯文生</code> 的段直接用 prompt 出片。</li>
<li>每完成一段，重跑一次 <code>python build.py --plan build/storyboard.json</code>，
  下一段的参考图会自动从上一段末帧提取出来。</li>
<li><code>图生视频</code> 的段把参考图作为首帧输入，prompt 只描述动作，不重复描述长相和场景。</li>
<li>全部生成后 <code>python build.py --auto clips</code> 一条命令合成整集。</li>
</ol>
<p style="margin:10px 0 0;color:#6B7280">
判据：接缝处 SSIM 要达到或超过"段内相邻帧基线"，才算真丝滑；低于基线 0.2 以上肉眼一定看得出跳。</p>
</div>

<table>
<thead><tr><th>镜号</th><th>首帧参考</th><th>画面与动作</th><th>状态</th><th>Prompt（点击全选）</th></tr></thead>
<tbody>
{chr(10).join(body)}
</tbody></table>

<footer>共 {len(rows)} 段 · 预计 {total_sec} 秒 · 由 build.py --plan 生成<br>
阻塞的段说明上一段还没生成——接力是依赖链，不能跳段。</footer>
</div>
<script>{CLEAN_JS}</script>
</body></html>"""

    html_path = ROOT / "build" / "relay_plan.html"
    html_path.write_text(html, encoding="utf-8")

    print(f"\n{'='*66}\n  {sb.get('episode', '接力清单')}  ·  {len(rows)} 段 / 预计 {total_sec}s\n{'='*66}")
    for r in rows:
        mark = {"done": "✓", "ready": "→", "blocked": "×", "todo": "·"}[r["cls"]]
        print(f"  {mark} {r['id']:<4} {r['status']:<4} {r['mode']:<5} {r['line']}")
    print(f"\n  已完成 {done} / 可生成 {ready} / 阻塞 {blocked} / 待生成 {todo}")
    print(f"  清单: {html_path.relative_to(ROOT)}")
    print(f"  表格: {csv_path.relative_to(ROOT)}\n")
    return html_path


# ---------------------------------------------------------------- 约定模式

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg"}

def reconcile(sb_path=None):
    """
    分镜 vs 实际素材的对账：这一集还差哪几段。

    只读——不抽参考图、不写任何文件，可以随便调。
    状态沿用接力语义：前一段没生成，后一段就是"阻塞"（图生视频依赖上一段末帧）。
    """
    sb_path = Path(sb_path) if sb_path else ROOT / "build" / "storyboard.json"
    if not sb_path.exists():
        raise SystemExit(f"找不到分镜脚本: {sb_path}")
    sb = json.loads(sb_path.read_text(encoding="utf-8-sig"))
    shots = sb.get("shots", [])
    if not shots:
        raise SystemExit("分镜脚本里没有 shots")

    rows = []
    for i, s in enumerate(shots):
        sid = s["id"]
        relp = Path(s.get("clip") or f"clips/{sid}.mp4")
        p = ROOT / relp
        exists = p.exists()

        dur = None
        if exists:
            try:
                dur = round(float(probe(p).get("duration") or 0), 2) or None
            except Exception:
                dur = None

        plan = float(s.get("sec") or 0)
        issues = []
        if not exists:
            issues.append("文件缺失")
        elif dur is None:
            issues.append("无法解析")
        elif plan and abs(dur - plan) / plan > 0.2:
            issues.append(f"时长 {dur:g}s ≠ 计划 {plan:g}s")

        if exists:
            status = "done"
        elif i == 0:
            status = "todo"
        elif rows[i - 1]["status"] == "done":
            status = "ready"
        else:
            status = "blocked"

        rows.append({
            "id": sid, "clip": relp.as_posix(), "name": relp.name,
            "sec": plan, "dur": dur, "line": s.get("line", ""),
            "action": s.get("action", ""), "handoff": s.get("handoff", ""),
            "status": status, "issues": issues,
        })

    done = [r for r in rows if r["status"] == "done"]
    referenced = {r["name"] for r in rows}
    clips_dir = ROOT / "clips"
    extra = []
    if clips_dir.exists():
        extra = sorted(p.name for p in clips_dir.iterdir()
                       if p.is_file() and p.suffix.lower() in VIDEO_EXT
                       and not p.name.startswith(("_", "."))
                       and p.name not in referenced)

    return {
        "episode": sb.get("episode", ""),
        "total": len(rows),
        "done": len(done),
        "missing": len(rows) - len(done),
        "plan_sec": round(sum(r["sec"] for r in rows), 1),
        "done_sec": round(sum(r["dur"] or 0 for r in done), 1),
        "first_gap": next((r["id"] for r in rows if r["status"] != "done"), None),
        "rows": rows,
        "extra": extra,
    }


LABEL = {"done": "已完成", "ready": "可生成", "blocked": "阻塞", "todo": "待生成"}


def print_reconcile(res):
    print(f"\n  {res['episode']}  ·  共 {res['total']} 段")
    print(f"  已完成 {res['done']} 段 · 缺失 {res['missing']} 段 · "
          f"实际时长 {res['done_sec']:g}s / 计划 {res['plan_sec']:g}s")
    if res["first_gap"]:
        print(f"  接力链断在 {res['first_gap']}，之后的段落需要依次补")
    print()
    for r in res["rows"]:
        tail = ("   ← " + "；".join(r["issues"])) if r["issues"] else ""
        print(f"    {r['id']}  {r['name']:<26} {r['sec']:>3g}s  "
              f"{LABEL[r['status']]}{tail}")
    if res["extra"]:
        print(f"\n  未被分镜引用: {', '.join(res['extra'])}")
    print()


# 人工排序的覆盖层。不存在就退回自然排序——保住"零配置"这条退路。
ORDER_FILE = ".clip_order.json"


def read_order(d):
    """读人工顺序。返回文件名列表；没有/坏掉都当空，不影响出片。"""
    f = Path(d) / ORDER_FILE
    if not f.exists():
        return []
    try:
        data = json.loads(f.read_text("utf-8"))
    except Exception:
        return []
    if isinstance(data, dict):
        data = data.get("order", [])
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, str) and x]


def write_order(d, names):
    """写人工顺序。传空列表等价于清空覆盖层。"""
    f = Path(d) / ORDER_FILE
    names = [n for n in names if isinstance(n, str) and n]
    if not names:
        f.unlink(missing_ok=True)
        return
    f.write_text(json.dumps({"order": names}, ensure_ascii=False, indent=1),
                 encoding="utf-8")


def apply_order(paths, d):
    """
    覆盖链：人工顺序优先，名单里没提到的（新上传的）按自然序补在末尾，
    名单里有但文件已删的直接忽略。这样增删片段都不需要用户手动维护顺序。
    """
    order = read_order(d)
    if not order:
        return paths
    rank = {n: i for i, n in enumerate(order)}
    pinned = sorted([p for p in paths if p.name in rank], key=lambda p: rank[p.name])
    rest = [p for p in paths if p.name not in rank]
    return pinned + rest


def natural_key(p):
    """
    自然排序：数字段按数值比较，10 排在 9 之后而不是之前。
    标准字典序会把 10.mp4 排到 2.mp4 前面，这是排序即剪辑最容易翻车的地方。
    """
    return [int(t) if t.isdigit() else t.lower()
            for t in re.split(r"(\d+)", Path(p).name)]


def list_clips(d):
    """目录里参与合成的视频。以 _ 或 . 开头的视为草稿/隐藏，自动跳过。"""
    d = Path(d).resolve()
    if not d.exists():
        raise SystemExit(f"目录不存在: {d}")
    files = sorted(
        [p for p in d.iterdir()
         if p.is_file() and p.suffix.lower() in VIDEO_EXT
         and not p.name.startswith(("_", "."))],
        key=natural_key,
    )
    return apply_order(files, d)


def parse_inline_transition(stem):
    """
    文件名尾部 @fade0.4 表示"与上一段之间"用 fade 转场 0.4 秒。
    不写就是硬切——接力生成之后，硬切本来就是最丝滑的选择。
    """
    m = re.search(r"@([a-zA-Z]+)([\d.]*)$", stem)
    if not m:
        return None
    typ = m.group(1).lower()
    if typ not in VALID_TRANSITIONS:
        return None
    dur = float(m.group(2)) if m.group(2) else 0.4
    return {"type": typ, "duration": dur}


def find_subtitle(clip_path):
    """
    字幕查找顺序：同名 srt/ass → subs/timeline.srt → subs/ 里唯一那一个。
    第三档只在目录里确实只有一份字幕时生效，多份时必须靠命名或 --sub 指定。
    """
    stem = re.sub(r"@[a-zA-Z]+[\d.]*$", "", clip_path.stem)
    for ext in (".srt", ".ass"):
        for c in (clip_path.with_suffix(ext), ROOT / "subs" / f"{stem}{ext}"):
            if c.exists():
                return c
    for ext in (".srt", ".ass"):
        pinned = ROOT / "subs" / f"timeline{ext}"
        if pinned.exists():
            return pinned
    if (ROOT / "subs").exists():
        all_subs = sorted([p for p in (ROOT / "subs").iterdir()
                           if p.suffix.lower() in {".srt", ".ass"}])
        if len(all_subs) == 1:
            return all_subs[0]
    return None


def find_bgm():
    """只认 bgm/ 目录，免得把 assets/ 里的素材误当配乐。"""
    d = ROOT / "bgm"
    if not d.exists():
        return None
    hits = sorted([p for p in d.iterdir() if p.suffix.lower() in AUDIO_EXT])
    return hits[0] if hits else None


def convention_manifest(clip_dir, args):
    """零配置：扫描目录 → 自然排序 → 自动找字幕和配乐 → 直接出片。"""
    clip_dir = Path(clip_dir).resolve()
    files = list_clips(clip_dir)
    if not files:
        raise SystemExit(f"{clip_dir} 里没有可合成的视频（以 _ 开头的会被跳过）")

    only = (getattr(args, "only", None) or "").strip()
    if only:
        want = [s.strip() for s in only.split(",") if s.strip()]
        chosen = set(want)
        known = {p.name for p in files}
        missing = [w for w in want if w not in known]
        kept = [p for p in files if p.name in chosen]
        if not kept:
            raise SystemExit(f"--only 里没有一个片段在 {clip_dir} 里")
        print(f"  只合成  {len(kept)}/{len(files)} 段"
              + (f"（跳过不存在的: {', '.join(missing[:3])}）" if missing else ""))
        # 保持 files 的既有顺序，而不是用户勾选的先后——勾选不改变次序语义
        files = kept

    clips, unnamed = [], []
    for i, f in enumerate(files):
        item = {"file": rel(f)}
        tr = parse_inline_transition(f.stem)
        if tr and i > 0:
            item["transition"] = tr
        clips.append(item)
        if not re.match(r"^\d", f.name):
            unnamed.append(f.name)

    manifest = {
        "title": clip_dir.name,
        "output": args.out or "out/final.mp4",
        "video": {
            "width": 1080, "height": 1920, "fps": 24,
            "crf": 20, "preset": "medium", "fit": args.fit or "crop",
        },
        "audio": {"sample_rate": 48000, "loudnorm": -14},
        "clips": clips,
    }
    if args.size:
        try:
            w, h = args.size.lower().replace("×", "x").split("x")
            manifest["video"]["width"], manifest["video"]["height"] = int(w), int(h)
        except ValueError:
            raise SystemExit(f"--size 格式应为 1080x1920，收到 {args.size}")
    if args.fps:
        manifest["video"]["fps"] = args.fps

    print(f"\n约定模式 · {clip_dir.name}/  ·  {len(files)} 段")
    print(f"  顺序  {' → '.join(f.stem[:14] for f in files[:6])}"
          + (" → …" if len(files) > 6 else ""))

    if not args.no_sub:
        sub = (Path(args.sub).resolve() if args.sub else find_subtitle(files[0]))
        if sub and sub.exists():
            manifest["subtitle"] = {"file": rel(sub),
                                    "style": {"font_size": 56, "margin_v": 165}}
            print(f"  字幕  {sub.relative_to(ROOT).as_posix()}")
        elif args.sub:
            raise SystemExit(f"字幕文件不存在: {sub}")
        else:
            print("  字幕  未找到（放 subs/timeline.srt，或同名 srt 即可自动烧录）")

    if not args.no_bgm:
        bgm = find_bgm()
        if bgm:
            manifest["bgm"] = {"file": rel(bgm), "volume": 0.1, "fade_out": 1.5}
            print(f"  配乐  {bgm.relative_to(ROOT).as_posix()}")

    if unnamed and not read_order(clip_dir):
        # 只有退回"文件名即顺序"的约定模式时，这个提醒才有意义。
        print(f"  提示  {len(unnamed)} 个文件没有数字前缀，顺序可能不符合预期：")
        for n in unnamed[:3]:
            print(f"        {n}")

    return manifest


def watch(args, interval=2.0):
    """盯住素材目录，增删改名就自动重渲。"""
    clip_dir = Path(args.auto or ROOT / "clips").resolve()
    print(f"\n监听 {clip_dir}")
    print("  增删 / 改名 / 替换片段后自动重渲，Ctrl+C 退出\n")
    last = None
    try:
        while True:
            try:
                sig = tuple((p.name, p.stat().st_mtime, p.stat().st_size)
                            for p in list_clips(clip_dir))
            except SystemExit:
                sig = None
            if sig != last:
                first, last = (last is None), sig
                if not first:
                    print("\n" + "-" * 66 + "\n  检测到变化，重新渲染\n" + "-" * 66)
                try:
                    build(convention_manifest(clip_dir, args),
                          dry_run=args.dry_run, force=args.force)
                except (Exception, SystemExit) as e:
                    print(f"  渲染失败：{e}")
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已退出监听")


# ---------------------------------------------------------------- 质检（第一级：确定性）

def _probe_filters(path, vf):
    """跑一遍滤镜链，把 ffmpeg 的 stderr 捞回来解析。"""
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-vf", vf, "-an", "-f", "null", "-"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return p.stderr or ""


def detect_freeze(path, duration, noise=0.003, min_dur=1.0):
    """
    最长静止时长。freeze_start 若没有配对的 freeze_end（冻到结尾），
    用视频总时长补上——这是解析 freezedetect 最容易漏的一种情况。
    """
    txt = _probe_filters(path, f"freezedetect=n={noise}:d={min_dur}")
    # ffmpeg 两个滤镜的日志格式不一致：freezedetect 冒号后有空格，blackdetect 没有
    starts = [float(x) for x in re.findall(r"freeze_start:\s*([\d.]+)", txt)]
    ends = [float(x) for x in re.findall(r"freeze_end:\s*([\d.]+)", txt)]
    if len(starts) > len(ends):
        ends += [duration] * (len(starts) - len(ends))
    return max((e - s for s, e in zip(starts, ends)), default=0.0)


def detect_black(path, min_dur=0.4):
    """最长黑屏时长。"""
    txt = _probe_filters(path, f"blackdetect=d={min_dur}:pix_th=0.10")
    return max((float(x) for x in re.findall(r"black_duration:\s*([\d.]+)", txt)),
               default=0.0)


def qc_scan(clip_dir, args):
    """
    第一级质检：全部用 ffmpeg 内置滤镜，零模型、零成本、毫秒级。

    能抓的故障：黑屏 / 画面静止 / 时长过短 / 无音轨 / 分辨率异常。
    抓不到的：人物崩脸、多手指、构图怪异 —— 这些要视觉模型，属于第二级。
    """
    files = list_clips(clip_dir)
    if not files:
        raise SystemExit(f"{clip_dir} 里没有可检查的视频")

    print(f"\n{'='*70}\n  质检 · {Path(clip_dir).name}/  ·  {len(files)} 段"
          f"（确定性检测，不消耗模型）\n{'='*70}")

    rows = []
    for f in files:
        info = probe(f)
        dur = max(info["duration"], 0.01)
        freeze = detect_freeze(f, dur)
        black = detect_black(f)

        score, issues = 100, []
        if black >= 0.4:
            score -= 100
            issues.append(("黑屏", f"{black:.1f}s", "bad"))
        ratio = freeze / dur
        if ratio >= 0.5:
            score -= 70
            issues.append(("画面静止", f"{freeze:.1f}s 占 {ratio:.0%}", "bad"))
        elif freeze >= 1.2:
            score -= 25
            issues.append(("局部静止", f"{freeze:.1f}s", "warn"))
        if dur < 2.0:
            score -= 30
            issues.append(("时长过短", f"{dur:.1f}s", "warn"))
        if not info["has_audio"]:
            score -= 8
            issues.append(("无音轨", "", "warn"))
        score = max(0, score)
        level = "ok" if score >= 85 else ("warn" if score >= 55 else "bad")

        rows.append({"file": f, "name": f.name, "info": info, "dur": dur,
                     "freeze": freeze, "black": black, "score": score,
                     "issues": issues, "level": level})

        mark = {"ok": "✓", "warn": "⚠", "bad": "✗"}[level]
        detail = "  ".join(f"[{n}{(' ' + v) if v else ''}]" for n, v, _ in issues) or "正常"
        print(f"  {mark} {f.name:<24} {dur:>5.2f}s  {score:>3}分  {detail}")

    bad = [r for r in rows if r["level"] == "bad"]
    warn = [r for r in rows if r["level"] == "warn"]
    ok = [r for r in rows if r["level"] == "ok"]
    print(f"\n  正常 {len(ok)} / 警告 {len(warn)} / 需重做 {len(bad)}")
    if bad:
        print(f"  建议重做：{', '.join(r['name'] for r in bad)}")

    qc_write_html(rows, Path(clip_dir).name)
    return rows


QC_EXTRA_CSS = """
.qc-bad { background: #FDF0F0; }
.qc-warn { background: #FEFAF0; }
.score { font-family: ui-monospace, Consolas, monospace; font-weight: 500; }
.badge.qlv-ok { color: #0B7A56; background: #E6F5EF; }
.badge.qlv-warn { color: #9A5B02; background: #FCF4E4; }
.badge.qlv-bad { color: #A32D2D; background: #FBEAEA; }
.iss { display: inline-block; margin: 2px 6px 2px 0; padding: 1px 7px; border-radius: 3px;
  font-size: 11px; }
.iss.bad { color: #A32D2D; background: #FBEAEA; }
.iss.warn { color: #9A5B02; background: #FCF4E4; }
"""


def qc_write_html(rows, dir_name):
    body = []
    for r in rows:
        thumb = ""
        tmp = WORK / "_qc.jpg"
        try:
            run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss",
                 f"{min(1.0, r['dur'] / 3):.2f}", "-i", r["file"], "-frames:v", "1",
                 "-vf", "scale=200:-1", "-q:v", "6", tmp])
            b64 = base64.b64encode(tmp.read_bytes()).decode()
            thumb = f'<img src="data:image/jpeg;base64,{b64}" alt="">'
        except Exception:
            thumb = ""
        iss = "".join(f'<span class="iss {lv}">{_esc(n)} {_esc(v)}</span>'
                      for n, v, lv in r["issues"]) or '<span style="color:#9CA3AF">无异常</span>'
        i = r["info"]
        body.append(f"""<tr class="qc-{r['level']}">
<td class="thumb">{thumb}</td>
<td><div class="line">{_esc(r['name'])}</div>
<div class="hand">{i['width']}×{i['height']} @{i['fps']:g}fps · {r['dur']:.2f}s · {'有声' if i['has_audio'] else '无音轨'}</div></td>
<td>{iss}</td>
<td class="score">{r['score']}</td>
<td><span class="badge qlv-{r['level']}">{ {'ok': '正常', 'warn': '警告', 'bad': '需重做'}[r['level']] }</span></td>
</tr>""")

    bad = [r for r in rows if r["level"] == "bad"]
    warn = [r for r in rows if r["level"] == "warn"]
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>质检报告 · {_esc(dir_name)}</title>
<style>{CLEAN_CSS}{QC_EXTRA_CSS}</style></head>
<body><div class="wrap">
<h1>质检报告 · {_esc(dir_name)}</h1>
<div class="sub">第一级确定性检测（ffmpeg 内置滤镜，未调用任何模型）</div>

<div class="stats">
  <div class="stat"><b>{len(rows)}</b><span>总段数</span></div>
  <div class="stat"><b>{len(rows) - len(bad) - len(warn)}</b><span>正常</span></div>
  <div class="stat"><b>{len(warn)}</b><span>警告</span></div>
  <div class="stat"><b>{len(bad)}</b><span>需重做</span></div>
</div>

<div class="howto">
<b>这一级查什么</b>
<ol>
<li><b>黑屏</b>：连续 0.4 秒以上纯黑，生成失败的典型信号。</li>
<li><b>画面静止</b>：冻结超过时长的一半，说明模型没产生运动。</li>
<li><b>时长过短</b>：不足 2 秒，通常是生成被截断。</li>
<li><b>无音轨</b>：不致命（该镜头可能本就无声），但拼接时会补静音。</li>
</ol>
<p style="margin:10px 0 0;color:#6B7280">
查不出的：人物崩脸、多手指、构图怪异。这些需要视觉模型，属于第二级。</p>
</div>

<table>
<thead><tr><th>画面</th><th>文件与规格</th><th>异常项</th><th>得分</th><th>结论</th></tr></thead>
<tbody>
{chr(10).join(body)}
</tbody></table>

<footer>共 {len(rows)} 段 · 由 build.py --qc 生成 · 全程未调用模型</footer>
</div></body></html>"""

    path = ROOT / "build" / "qc_report.html"
    path.write_text(html, encoding="utf-8")
    print(f"  报告: {path.relative_to(ROOT)}\n")
    return path


def main():
    ap = argparse.ArgumentParser(
        description="AI 短剧自动装配流水线",
        epilog="默认走约定模式：clips/ 里按文件名数字排序，一条命令出片。"
               "需要精细控制时再用 -p 指定清单。",
    )
    ap.add_argument("-p", "--manifest", default=None,
                    help="剪辑清单 JSON；给了就走清单模式，不给走约定模式")
    ap.add_argument("--auto", metavar="DIR", help="素材目录（默认 clips/）")
    ap.add_argument("--out", help="输出路径（默认 out/final.mp4）")
    ap.add_argument("--size", help="输出尺寸，如 1080x1920")
    ap.add_argument("--fps", type=float, help="输出帧率")
    ap.add_argument("--fit", choices=["crop", "pad"],
                    help="crop 满屏裁剪（默认）/ pad 保留完整画面留黑边")
    ap.add_argument("--only", metavar="LIST",
                    help="只合成指定片段，逗号分隔文件名；顺序仍按目录/人工顺序")
    ap.add_argument("--no-sub", action="store_true", help="不烧字幕")
    ap.add_argument("--sub", metavar="FILE", help="显式指定字幕文件")
    ap.add_argument("--no-bgm", action="store_true", help="不加配乐")
    ap.add_argument("--watch", action="store_true", help="监听素材目录，变化后自动重渲")
    ap.add_argument("--qc", action="store_true",
                    help="质检：用 ffmpeg 内置滤镜查黑屏/静止/时长/音轨（不耗模型）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="忽略缓存，强制重算")
    ap.add_argument("--keep-intermediate", action="store_true")
    ap.add_argument("--clean-cache", action="store_true")
    ap.add_argument("--extract-ref", action="store_true",
                    help="为每段提取末帧到 refs/，作为下一段图生视频的首帧")
    ap.add_argument("--plan", metavar="JSON",
                    help="从分镜脚本生成批量接力清单（HTML + CSV）")
    ap.add_argument("--gaps", nargs="?", const="", metavar="JSON",
                    help="对账：分镜 vs clips/，列出还差哪几段（默认 build/storyboard.json）")
    args = ap.parse_args()

    os.chdir(ROOT)  # 让 filter 里的相对路径稳定
    if args.clean_cache:
        shutil.rmtree(WORK, ignore_errors=True)
        WORK.mkdir(exist_ok=True)
        print("缓存已清空")
        return 0

    if not shutil.which("ffmpeg"):
        raise SystemExit("找不到 ffmpeg，请先安装并加入 PATH")

    if args.plan:
        build_relay_plan(args.plan)
        return 0

    if args.gaps is not None:
        print_reconcile(reconcile(args.gaps or None))
        return 0

    if args.extract_ref:
        extract_refs(ROOT / "clips", ROOT / "refs")
        return 0

    if args.watch:
        watch(args)
        return 0

    if args.qc:
        qc_scan(args.auto or ROOT / "clips", args)
        return 0

    if args.manifest:
        manifest = load_manifest(args.manifest)
    else:
        manifest = convention_manifest(args.auto or ROOT / "clips", args)

    build(manifest, dry_run=args.dry_run, force=args.force,
          keep_intermediate=args.keep_intermediate)
    return 0


if __name__ == "__main__":
    sys.exit(main())
