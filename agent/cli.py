# -*- coding: utf-8 -*-
"""
终端入口：

    python -m agent.cli                  # 用第一个可用的文本模型
    python -m agent.cli --model qwen3-8b:q4
    python -m agent.cli -q "还差哪几段"   # 一次性问答，不进交互

为什么先做 CLI 再做界面：
    循环本身对不对，只在终端里看得清楚——每一步调了什么、耗时多少、模型
    说了什么。界面要先把这些信息压成卡片，调试阶段反而挡眼睛。
"""

import argparse
import os
import sys
import time

from agent import loop as L
from agent import tools as T

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
VL_MODEL = os.environ.get("OLLAMA_VL", "qwen2.5vl:3b")

# Windows 控制台默认不是 UTF-8，中文和符号会花
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DIM, BOLD, CYAN, GREEN, RED, YELLOW, RESET = (
    "\033[2m", "\033[1m", "\033[36m", "\033[32m", "\033[31m", "\033[33m", "\033[0m")
if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
    DIM = BOLD = CYAN = GREEN = RED = YELLOW = RESET = ""


def models() -> list[str]:
    import httpx
    try:
        with httpx.Client(timeout=5) as c:
            d = c.get(f"{OLLAMA}/api/tags").json()
        return [m["name"] for m in d.get("models", []) if m["name"] != VL_MODEL]
    except Exception:
        return []


def show(ev: dict):
    t = ev.get("type")
    if t == "tool_call":
        args = ev.get("args") or {}
        tail = ""
        if args:
            shown = {k: v for k, v in args.items() if v not in (None, "", False, 0)}
            if shown:
                s = ", ".join(f"{k}={v}" for k, v in shown.items())
                tail = f"  {DIM}{s[:70]}{RESET}"
        print(f"  {CYAN}⚙ {ev['name']}{RESET}{tail}")
    elif t == "tool_result":
        mark = f"{GREEN}✓{RESET}" if ev.get("ok") else f"{RED}✗{RESET}"
        print(f"    {mark} {ev.get('summary')}  {DIM}{ev.get('ms')}ms{RESET}")
    elif t == "say":
        print(f"  {DIM}… {ev.get('text', '')[:100]}{RESET}")
    elif t == "error":
        print(f"  {RED}{ev.get('text')}{RESET}")


def once(text: str, model: str, history: list[dict] | None = None) -> str:
    print()
    r = L.ask(text, model, history=history, on_event=show)
    if r.get("ok"):
        print(f"\n{BOLD}助手 ›{RESET} {r.get('text')}")
    print(f"{DIM}  {r.get('steps', '?')} 步 · {r.get('seconds', '?')}s{RESET}")
    return r.get("text", "") if r.get("ok") else ""


def main():
    ap = argparse.ArgumentParser(description="短剧流水线 · 终端 agent")
    ap.add_argument("-m", "--model", default="", help="Ollama 模型，默认取第一个非视觉模型")
    ap.add_argument("-q", "--query", default="", help="一次性问答，不进交互")
    ap.add_argument("--steps", type=int, default=8, help="工具调用循环的最大步数")
    args = ap.parse_args()

    avail = models()
    if not avail:
        print(f"{RED}连不上 Ollama（{OLLAMA}），或者一个模型都没有。{RESET}")
        return 1
    model = args.model or avail[0]
    if model not in avail:
        print(f"{YELLOW}警告：{model} 不在本地模型列表里，可能要先 ollama pull{RESET}")

    if args.query:
        once(args.query, model)
        return 0

    tools_list = "、".join(t.name for t in T.TOOLS)
    print(f"\n{BOLD}短剧流水线 · 终端 agent{RESET}")
    print(f"{DIM}模型 {model} · 工作目录 {T.CLIP_DIR}{RESET}")
    print(f"{DIM}工具 {tools_list}{RESET}")
    print(f"{DIM}输入问题回车；/help 看示例，/exit 退出{RESET}\n")

    history: list[dict] = []          # 只留对话文本，工具消息不进历史
    while True:
        try:
            text = input(f"{BOLD}你 ›{RESET} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not text:
            continue
        if text in ("/exit", "/quit", "exit", "quit"):
            break
        if text == "/help":
            print(f"""{DIM}可以这样问：
  还差哪几段没生成               → 对账
  看看现有的片段有没有问题         → 质检
  现在有几段，顺序是什么           → 列表
  把已经有的合成一版看看           → 合成
  帮我把第二段和第三段合起来        → 多步：先列表确认名字，再带 only 合成
  画面对得上分镜吗                 → 视觉验收（慢）{RESET}""")
            continue

        r = L.ask(text, model, history=history[-6:],
                  max_steps=args.steps, on_event=show)
        if r.get("ok"):
            print(f"\n{BOLD}助手 ›{RESET} {r.get('text')}")
            history += [{"role": "user", "content": text},
                        {"role": "assistant", "content": r.get("text", "")}]
        print(f"{DIM}  {r.get('steps', '?')} 步 · {r.get('seconds', '?')}s{RESET}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
