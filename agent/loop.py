# -*- coding: utf-8 -*-
"""
工具调用循环（agent loop）。

和之前那版的区别：
    旧：一次模型调用 → 吐一个 {"action": "qc"} → 代码走 if 分支。步数恒为 1，
        模型没有选择权，"agent" 只是个分类器。
    新：模型自己决定调哪个工具、传什么参数，看结果再决定下一步，直到它认
        为可以回答了。步数不确定，这才是 agent。

三条护栏，缺一条循环就会变成"跑到天荒地老"或"悄悄骗你"：
    1. 步数上限        —— 防止无限自我对话
    2. 总耗时上限      —— 防止某个慢工具把会话拖死
    3. 重复调用检测    —— 同名同参数连续三次说明它卡住了，直接中止并报错
"""

import json
import os
import time
from typing import Callable, Iterable

import httpx

from agent import tools as T

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")

SYSTEM = """你是「AI 短剧流水线」的操作员。用户用中文说需求，你负责查清事实并执行。

## 工作方式
- 需要任何事实（有几段、还差哪段、画面对不对、成片多大）都必须调用工具查，
  不许凭印象回答，也不许编造片段名。
- 一个需求往往要连续调多个工具才能回答。例如"还差哪几段，把已有的合起来"：
  先 reconcile 看缺什么，再 list_clips 确认实际文件名，最后 render_film 带 only 参数。
- 每一步只做一件事，拿到结果再决定下一步。不要在没看结果前就规划完全部步骤。
- 拿到足够信息后停止调用工具，用中文简明汇报：做了什么、结果如何、下一步建议。

## 该动手就动手
- 工具参数有默认值就用默认值。用户说"合成 / 出片 / 拼一下"就直接调 render_film，
  不要反问"要不要裁剪画面""要不要字幕"——这些只在用户主动提到时才管。
- 只有缺了信息会做错事时才问，一次只问一个最关键的问题。
- 汇报时结论先行，别把工具返回的字段念一遍。
- 绝对不要出现"接下来我将…"然后停下等用户点头。要么现在就调工具做完，
  要么明确说明卡在哪。停止调工具的唯一条件是：任务已经做完，或者确实缺关键信息。

## 示例：照着这个节奏
用户：把现有的片段合成一版
你 → 调 list_clips          （先确认实际有哪些文件）
   → 调 render_film         （不带 only，直接全量合成）
   → 回答："已合成，10.4 秒 / 10.5MB，输出在 out/final.mp4。"

用户：还差哪几段
你 → 调 reconcile
   → 回答："这集共 20 段，完成 2 段，还差 18 段，接力链断在 s03。"

## 权限边界（重要）
你能做：查片段、读分镜、对账、质检、视觉验收、合成出片。
你不能做：删除片段、改名、覆盖分镜、调整顺序。用户要这些时，告诉他在页面上操作，
或者给出应该怎么做，不要假装已经做了。

## 参数要求
- 工具参数里的文件名必须来自 list_clips 或 reconcile 的返回，一字不差。
- render_film 的 only 是数组，顺序不代表合成顺序（顺序由卡片决定）。
- 用户说"填满/裁掉黑边"用 fit=crop；说"别裁掉画面/留黑边"用 fit=pad。
- verify_clips 慢（视觉模型逐段跑），只在用户问画面对不对、或质检后需要确认时调。

## 语气
像一个熟悉这套流程的同事：结论先行，细节按需，不堆术语。不要输出 JSON。"""


def _summarize(name: str, r: dict) -> str:
    """给界面和终端用的一行摘要。工具返回结构各不相同，这里统一成人话。"""
    if not isinstance(r, dict):
        return str(r)[:80]
    if r.get("error"):
        return f"出错：{r['error']}"[:120]

    if name == "list_clips":
        return f"{r.get('count')} 段 · 合计 {r.get('total_sec')}s" \
               + ("（人工排过序）" if r.get("order_custom") else "")
    if name == "read_storyboard":
        if not r.get("exists"):
            return "没有分镜文件"
        return f"{r.get('episode') or '未命名'} · {r.get('shot_count')} 段"
    if name == "reconcile":
        s = f"{r.get('total')} 段 / 完成 {r.get('done')} / 缺 {r.get('missing')}"
        if r.get("first_gap"):
            s += f" · 断在 {r['first_gap']}"
        if r.get("extra_clips"):
            s += f" · {len(r['extra_clips'])} 个孤儿片段"
        return s
    if name == "qc_clips":
        return f"{r.get('count')} 段：正常 {r.get('ok')} · 警告 {r.get('warn')} · 需重做 {r.get('bad')}"
    if name == "verify_clips":
        return f"验收 {r.get('count')} 段 · 通过 {r.get('ok')}"
    if name == "output_info":
        if not r.get("exists"):
            return "还没有成片"
        return f"{r.get('size_mb')}MB · {r.get('sec')}s · {r.get('w')}×{r.get('h')}"
    if name == "render_film":
        if not r.get("ok"):
            return f"合成失败（{r.get('seconds')}s）"
        o = r.get("output") or {}
        return f"合成完成 · {o.get('sec')}s · {o.get('size_mb')}MB · 用时 {r.get('seconds')}s"
    return "完成"


def run(messages: list[dict], model: str, max_steps: int = 8,
        deadline: float = 900.0,
        on_event: Callable[[dict], None] | None = None) -> dict:
    """
    跑一轮完整的工具调用循环。

    on_event 收到的事件流（顺序即发生顺序）：
        {"type":"step",    "n":1}
        {"type":"say",     "text":"我先看看有哪些片段"}       模型说话但还要继续调工具
        {"type":"tool_call","name":"list_clips","args":{},"step":1}
        {"type":"tool_result","name":"list_clips","ok":true,"summary":"12 段 · 合计 38.4s","ms":42}
        {"type":"final",   "text":"...","steps":2,"seconds":5.1}
        {"type":"error",   "text":"..."}
    """
    emit = on_event or (lambda e: None)
    msgs = list(messages)
    t0 = time.time()
    seen: dict[str, int] = {}          # 同名同参数计数，用来发现打转
    calls_since_reply = 0

    for step in range(1, max_steps + 1):
        if time.time() - t0 > deadline:
            ev = {"type": "error", "text": f"超过总耗时上限（{int(deadline)}s），已停止"}
            emit(ev)
            return {"ok": False, **ev}

        emit({"type": "step", "n": step})
        try:
            body = {
                "model": model, "stream": False, "think": False,
                "messages": msgs, "tools": T.specs(),
                "options": {"temperature": 0.2, "num_predict": 700},
            }
            with httpx.Client(timeout=300) as c:
                resp = c.post(f"{OLLAMA}/api/chat", json=body)
                resp.raise_for_status()
                msg = (resp.json().get("message") or {})
        except Exception as e:
            ev = {"type": "error", "text": f"调用模型失败：{type(e).__name__}: {e}"}
            emit(ev)
            return {"ok": False, **ev}

        content = (msg.get("content") or "").strip()
        calls = msg.get("tool_calls") or []

        # 不调工具了 —— 这就是最终回答
        if not calls:
            if not content:
                content = "（模型没有返回内容）"
            ev = {"type": "final", "text": content, "steps": step,
                  "seconds": round(time.time() - t0, 1)}
            emit(ev)
            return {"ok": True, **ev}

        # 有话要说就让人看见（很多模型会在调工具前先自言自语一句）
        if content:
            emit({"type": "say", "text": content, "step": step})

        # 把 assistant 这条（含 tool_calls）原样回灌，否则下一轮模型不知道
        # 自己刚才发起过调用
        msgs.append({"role": "assistant", "content": content, "tool_calls": calls})

        for call in calls:
            fn = (call.get("function") or {})
            name = fn.get("name") or ""
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args or "{}")
                except Exception:
                    args = {}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}

            emit({"type": "tool_call", "name": name, "args": args, "step": step})

            # 打转检测：同一工具同一参数连续三次，说明它在原地踏步
            sig = f"{name}|{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
            seen[sig] = seen.get(sig, 0) + 1
            if seen[sig] >= 3:
                ev = {"type": "error",
                      "text": f"连续三次用相同参数调用 {name}，判定在原地打转，已中止"}
                emit(ev)
                return {"ok": False, **ev}

            t1 = time.time()
            result = T.call(name, args)
            ms = int((time.time() - t1) * 1000)
            calls_since_reply += 1

            emit({"type": "tool_result", "name": name,
                  "ok": not (isinstance(result, dict) and result.get("error")),
                  "summary": _summarize(name, result), "ms": ms,
                  "result": result, "step": step})

            # 工具结果回灌。截断是为了别把 8k 上下文一次撑爆：
            # 模型看摘要就能决策，真要细节它会再调一次。
            payload = json.dumps(result, ensure_ascii=False)
            if len(payload) > 6000:
                payload = payload[:6000] + '…(已截断)'
            msgs.append({"role": "tool", "content": payload, "tool_name": name})

    ev = {"type": "error",
          "text": f"用了 {max_steps} 步还没收敛，已中止。可以把它拆成更小的请求。"}
    emit(ev)
    return {"ok": False, "steps": max_steps, **ev}


def ask(text: str, model: str, history: Iterable[dict] | None = None,
        **kw) -> dict:
    """单轮问答的便捷包装。history 里的消息会插在 system 之后。"""
    msgs = [{"role": "system", "content": SYSTEM}]
    msgs += list(history or [])
    msgs.append({"role": "user", "content": text})
    return run(msgs, model, **kw)
