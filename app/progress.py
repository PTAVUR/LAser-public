# -*- coding: utf-8 -*-
"""一次运行内的“进度护栏”。

## 为什么需要它

模型复读不只发生在推理文本里，也会发生在工具调用上：

- 同一个 `tool + args` 被换个步骤 id 反复提交；
- 失败后 planner 修计划，但修出来的还是同一条调用；
- 子智能体在一轮里反复读同一个文件，永远不产出新东西。

只靠提示词说“不要重复”不可靠；这里用**运行期的事实**判断：
同一签名出现次数、连续多少次没有新结果。触发后返回 `REPEATED_CALL`，
让执行器走已有的 replan / 询问 / 优雅停止分支，而不是继续烧 token。

## 边界

- 只拦“完全相同的 tool + 规范化 args”；参数有一处不同就放行（可能是合理重试）。
- 默认允许同一调用 3 次（首次 + 两次重试）；第 4 次才拦，避免误伤正常的幂等读。
- 结果 `ok` 且带来新产物/新摘要时重置“无进展”计数；失败或摘要不变才累计。
- “无进展”只拦原做法：重规划换了一个新签名必须放行，否则 stale 越线后连替代步骤也跑不了。
- 纯内存、无 IO；`ToolContext.progress` 为 None 时所有逻辑不生效，老调用方不受影响。
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field


def _fingerprint(tool: str, args: dict) -> str:
    try:
        raw = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001 —— 参数里有不可序列化对象也不能把调用带崩
        raw = repr(args)
    return f"{tool}\x1f{raw}"


@dataclass
class ProgressLedger:
    max_same: int = 3
    max_stale: int = 2
    _calls: dict[str, int] = field(default_factory=dict)
    _last_summary: dict[str, str] = field(default_factory=dict)
    _stale: int = 0
    _last_sig: str = ""
    _last_error: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def before(self, tool: str, args: dict) -> str:
        """返回空串=放行；非空=拦截原因。"""
        with self._lock:
            sig = _fingerprint(tool, args)
            # 无进展只拦“同一个做法接着试”。重规划换了一个新做法必须放行，
            # 否则 stale 一旦越线，连正确的替代步骤也会被永久挡在门外。
            if self._stale > self.max_stale and sig == self._last_sig:
                return (f"同一条做法已连续 {self._stale} 次没有产生新结果；"
                        "继续重试它只会重复失败，应换做法、重规划或询问用户。")
            n = self._calls.get(sig, 0) + 1
            self._calls[sig] = n
            if n > self.max_same:
                return (f"同一条工具调用已经重复 {n} 次（{tool} 参数相同）；"
                        "这不是新尝试，应换做法、重规划或停下来问用户。")
            return ""

    def after(self, tool: str, args: dict, result) -> None:
        """更新“有没有新结果”。result 是 ToolResult。"""
        with self._lock:
            sig = _fingerprint(tool, args)
            self._last_sig = sig
            ok = bool(getattr(result, "ok", False))
            summary = str(getattr(result, "summary", "") or "").strip()
            artifacts = [str(x) for x in (getattr(result, "artifacts", None) or [])]
            changed = bool(artifacts) or (
                summary and summary != self._last_summary.get(sig, ""))
            if ok and changed:
                self._stale = 0
                self._last_summary[sig] = summary
            else:
                self._stale += 1
            if not ok:
                self._last_error = str(getattr(result, "error", "") or "")[:200]

    def snapshot(self) -> dict:
        return {"calls": dict(self._calls), "stale": self._stale,
                "last_sig": self._last_sig, "last_error": self._last_error}
