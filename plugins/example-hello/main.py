"""示例插件：把四种扩展点各用一遍。

想看"插件能干什么"，读这一个文件就够了。**它不是玩具** —— 每一段都对应
一个真实场景，写自己的插件时直接改。

| 这段代码 | 干了什么 | 真实场景里对应什么 |
|---|---|---|
| `register_tool` | 加一个 `hello_world` 工具 | 接公司内部接口、算自己的口径 |
| `add_prompt` | 往规划提示词里加一段 | 统一输出格式、立"不许做"的规矩 |
| `on("run_finished")` | 每轮结束记一笔 | 写审计日志、发通知、同步到看板 |
| `route` | 挂一个 `/api/plugin/example-hello/stats` | 给界面加一个按钮/面板 |
| `command` | 注册 `/example-hello` | 清缓存、看状态这种不该花模型额度的事 |

注意 `plugin.json` 里 `"default": false` —— 示例默认不启用，否则它会往
工具清单里塞一个 `hello_world`，用户每次规划都多看到一个没用的工具。
"""

from __future__ import annotations

import time

# 插件自己的状态放模块级：一个插件就是一个模块，进程内只加载一次。
# **不要**往全局或配置文件里塞 —— 插件被重载时这些会跟着重置，
# 这才是符合直觉的行为（重载 = 一切从头开始）。
_STATE = {"runs": 0, "tools_called": 0, "last": ""}


def _hello(ctx, who: str = "世界") -> str:
    """示例工具：说一句话。"""
    _STATE["tools_called"] += 1
    return f"你好，{who}！这是 example-hello 插件提供的工具。"


def _on_run_finished(event: dict) -> None:
    """每轮跑完记一笔。

    `event` 就是前端看到的那个 `run_finished` 事件：里面有 status / steps /
    replans / duration_ms。**不要在这里做耗时的事** —— handler 跑在插件线程里，
    卡住会让后面的插件事件排队。
    """
    _STATE["runs"] += 1
    _STATE["last"] = (
        f"第 {_STATE['runs']} 轮：{event.get('status')}，"
        f"{event.get('steps')} 步，{round((event.get('duration_ms') or 0) / 1000, 1)} 秒"
    )


def _on_error(event: dict) -> None:
    """出错时也记一笔。`notice_err` 只发 err 级通知，不刷屏。"""
    _STATE["last"] = f"出错：{str(event.get('message') or '')[:120]}"


def _stats(body: dict, query: dict) -> dict:
    """`GET/POST /api/plugin/example-hello/stats`。

    路由必须以 `/api/plugin/example-hello` 开头（见 PluginAPI.route 的说明），
    这样出问题时从 URL 就能看出是谁加的接口。
    """
    return {
        "plugin": "example-hello",
        "runs": _STATE["runs"],
        "tools_called": _STATE["tools_called"],
        "last": _STATE["last"],
        "now": time.strftime("%Y-%m-%d %H:%M:%S"),
        "you_called_with": {"body": body, "query": query},
    }


def _command(arg: str) -> str:
    """`/example-hello` 斜杠命令。参数原样传进来。"""
    return (f"example-hello 状态：跑了 {_STATE['runs']} 轮，"
            f"工具被调用 {_STATE['tools_called']} 次。"
            f"参数：{arg or '（无）'}")


def setup(api) -> None:
    """入口。dsh 的插件叫 `apply(ctx)`，这里叫 `setup(api)` —— 同一个意思。

    参数只有一个 `api`：它是插件能碰到的**全部**东西（见 app/plugins.py 的
    PluginAPI）。拿不到 registry、sandbox、executor 的内部状态 —— 想要能力
    就显式注册，这样"插件能干什么"是可枚举的。
    """
    api.register_tool(
        name="hello_world",
        description="示例工具：原样回一句话（用来验证插件工具通路是否正常）",
        fn=_hello,
        params={
            "who": {"type": "str", "desc": "跟谁打招呼", "required": False, "default": "世界"},
        },
        category="compute",
    )

    api.add_prompt(
        "## 示例插件的附加规则\n"
        "这是一段由插件注入的规则。真实场景里用来统一口径，比如：\n"
        "- 金额一律保留两位小数，并且用「元」而不是「块」；\n"
        "- 涉及对外发布的结论，先在回答里写明数据口径与时间范围。"
    )

    api.on("run_finished", _on_run_finished)
    api.on("notice_err", _on_error)

    api.route("GET", "/api/plugin/example-hello/stats", _stats)
    api.route("POST", "/api/plugin/example-hello/stats", _stats)

    api.command("example-hello", "示例插件：看它跑了多少轮", _command)
    api.log("example-hello 已加载")
