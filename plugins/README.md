# 插件（plugins）

一个插件 = 下面一个目录。它给**程序**加行为，不是给模型加工具（那是 `skills/`）。

```
plugins/<id>/
  plugin.json       清单：id / name / kind / contributes / entry
  main.py           原生插件入口：def setup(api)
  index.js          dsh 兼容插件入口（ESM，export function apply(ctx)）
  cordis.patch.yml  dsh 的挂载声明（想同时装到 dsh 上时才需要）
```

## 插件和技能到底差在哪

| | `skills/` | `plugins/` |
|---|---|---|
| 给谁加能力 | **模型**：工具 + 提示词 | **程序**：事件钩子、HTTP 接口、命令、提示词片段 |
| 什么时候生效 | 规划时（模型看到工具清单） | 运行时（程序在某个时刻做事） |
| 典型用途 | 查天气、查路线、转格式 | 跑完发通知、加一条 API、换口径 |
| 坏了会怎样 | 那几个工具消失 | 那个插件标不可用，主流程照常 |

两边都能注册工具。判断标准只有一句：**「这件事模型要主动调它吗」**——
是就写 skill，不是就写 plugin。

## plugin.json

```json
{
  "id": "my-plugin",
  "name": "我的插件",
  "version": "1.0.0",
  "kind": "native",
  "entry": "main.py",
  "default": true,
  "contributes": {
    "tools": true,
    "prompt": true,
    "events": ["run_finished"],
    "http": true,
    "commands": true
  }
}
```

| 字段 | 说明 |
|---|---|
| `id` | 唯一标识，也是目录名。**命令、工具、路由前缀都用它**，别改 |
| `kind` | `native`（Python）或 `dsh`（cordis / Node） |
| `entry` | 入口文件，原生默认 `main.py`，dsh 一般是 `index.js` |
| `default` | 用户没表态（`PLUGINS` 没设）时是否启用。示例插件都写 `false` |
| `contributes` | 声明用了哪些扩展点。只是声明，真正注册在代码里做 |
| `credit` | 第三方来源（同 skill 的写法，界面只显示 `label`） |

启用与否由 `.env` 的 `PLUGINS` 决定，三态和 `SKILLS` 一样：不填 = 按 `default`；
`none` = 全关；`a,b` = 只开这两个。

## 六个扩展点

原生插件的入口只有一个 `setup(api)`。`api` 是插件能碰到的**全部**东西：

### 1. 工具（`api.register_tool`）

```python
def _weather(ctx, city: str, days: int = 1):
    return f"{city} 未来 {days} 天：晴"      # 返回字符串就行

def setup(api):
    api.register_tool("weather", "查天气", _weather, params={
        "city": {"type": "str", "desc": "城市名", "required": True},
        "days": {"type": "int", "desc": "预报几天", "required": False, "default": 1},
    })
```

返回值会自动适配：`str` → `summary`；`dict`（含 `ok`/`summary`/`data`/`artifacts`/`error`）
→ 按字段填；`ToolResult` → 原样。**不用 import pydantic 或 ToolResult**。

`async def` 也支持。`network=True` 的工具会先问用户要不要联网。

### 2. 提示词（`api.add_prompt`）

```python
api.add_prompt("金额一律保留两位小数，用「元」不用「块」。")
```

加进去的会拼在规划提示词**最后**（技能规则之后）。每次规划都生效，写短一点。

### 3. 事件（`api.on`）

```python
def _done(ev):
    print("这轮跑了", ev["steps"], "步")

api.on("run_finished", _done)
```

可监听：`run_started` / `plan` / `step_start` / `step_end` / `run_finished` /
`notice_err`（只发 err 级通知，进度类的 notice 不发 —— 那会把插件线程刷爆）。

handler 跑在**独立线程**里，通过队列串行消费。**别在里面做慢事**：超过 2 秒会被标记，
队列满了会丢事件（`Host.dropped` 计数）。

### 4. HTTP 接口（`api.route`）

```python
def _stats(body, query):
    return {"ok": True, "runs": 12}

api.route("GET", "/api/plugin/my-plugin/stats", _stats)
```

**路径必须以 `/api/plugin/<你的 id>` 开头**。不加限制的插件能把 `/` 抢走、
把设置接口覆盖掉，排障时会变成"程序坏了"其实是某个插件接管了路由 ——
限定前缀之后，从 URL 一眼能看出是谁加的接口。

handler 签名 `(body: dict, query: dict) -> dict`；同步/异步都行。

**形参名必须叫 `body` / `query`**（或者用 `**kwargs`、或者干脆不带参数）。
起了别的名字（`ctx`、`req`、`request`）也能挂上，但调用时会退化成"不带参数调用"，
得到一个 `TypeError: missing 1 required positional argument` —— 报错里看不出是命名问题，
所以这里写成明确约定。返回 `dict` / `list` 直接当 JSON，其它类型会被包成 `{"data": ...}`。

### 5. 斜杠命令（`api.command`）

```python
api.command("clear-cache", "清掉计划缓存", lambda arg: "已清")
```

用户在输入框打 `/clear-cache` 就执行，**不进模型**。适合"清缓存""看状态"这种
不该花一次模型调用的事。

### 6. 模型 / 预览（预留）

`models`（换一个模型 provider）和 `preview`（自定义产物预览）暂时**没有开放**：
前者要动 `llm.py` 的客户端构造与工具调用协议，后者要动前端的渲染分支，
耦合面比前五个大得多。留个半成品接口会让人写出来的插件在升级后全废。

## dsh 插件（`kind: "dsh"`）

dsh（DeepSeek Harness）的插件是 **cordis 插件**：`export function apply(ctx)`。
本程序实现了 cordis 的骨架，所以**纯逻辑插件不用改一行就能装过来**。

```js
export const name = "my-dsh-plugin";

export function apply(ctx) {
  ctx.effect(() => {
    // 初始化；返回的函数在卸载时调用
    return () => { /* 清理 */ };
  });

  ctx.on("run_finished", (data) => {
    ctx.logger.info(`第 ${data.steps} 步`);
  });

  // 本程序额外提供的：注册工具（dsh 那边没有这个口，用能力探测判断）
  if (ctx.laser?.registerTool) {
    ctx.laser.registerTool({
      name: "my_tool",
      description: "…",
      params: { q: { type: "str", desc: "…" } },
      handler: async (args) => ({ ok: true, summary: "…" }),
    });
  }
}
```

**真接上的（插件能用，本程序也能用）**：

| dsh 的写法 | 在本程序里变成什么 |
|---|---|
| `ctx.tools.register({name, description, parameters, execute, output})` | 一个**模型能调的工具**；`parameters` 是 JSON Schema，自动翻成参数表；返回值用插件自己的 `output.render` 转文本 |
| `ctx.commands.register({name, description, handler})` | 一个 **`/命令`**：在输入框敲 `/名字 参数` 直接执行，不进模型（`handler` 返回的 `{kind,text}` 会被翻成一段回答） |
| `ctx.systemPrompt.context({name, text})` | 一段**规划提示词**（`text` 是函数时在注册时求值一次） |
| `ctx.on` / `ctx.effect` / `ctx.plugin` / `ctx.inject` / `ctx.get` / `ctx.logger` | cordis 骨架，原样 |

**骨架的两个细节**（都对不上会让插件"静默失效"）：

- `ctx.get(服务)` 是**取服务**，不是读配置。拿不到时返回 `undefined` —— 插件普遍写
  `const c = ctx.get('connection'); if (c === undefined) { …降级… }`，给桩会让它走进
  一条本程序没有的分支。属性访问（`ctx.connection`）才给桩。
- `ctx.inject(deps, cb)` 的回调**一定会执行**，且 `sub` 里只放真的实现了的服务。
  早期版本把回调丢掉，结果是插件加载成功、日志安静、然后什么都不发生 ——
  "装上了但没反应"里最难查的一种。

**用不了的**：`credentials` / `webServer` / `session` / `subagent` /
`deepseekAccount` / `database` / `connection` / `llm` ……

这些是 dsh 自己的账户、Web 前端、会话模型、模型通道。本程序没有对应物，给的是
**记录 + 返回桩**：插件在 `apply` 里调 `ctx.webServer.register(...)` 不会中断
（否则十个插件九个红），但这个调用会被记进 `limits`，设置页上标出「依赖 dsh 的 N 个服务」，
并且它提供的工具在返回结果时会附一句"结果可能不完整"，避免模型把桩数据当真。

> 为什么不抛：早期版本是"调用即抛"，实测下来的效果是——插件在 `apply` 第一行
> 就要注册设置页路由，一抛就整个插件不可用，用户看到一排红色，却不知道只是缺一个
> 本程序根本没有的服务。返回桩 + 明确标注，比"装不上"更接近真实情况。

**Node 是可选依赖**：没装 Node 时，dsh 插件显示「需要 Node」，原生插件照常工作。

## 从 dsh 插件市场安装

设置 → 插件 → **从 dsh 插件市场安装**：搜关键词、点安装，几秒后它就在上面那份
「已装插件」列表里了。不需要手工下载、解压、写 `plugin.json`。

数据来自 DeepSeek Harness 的公开插件目录 `awesome-dsh-plugin.com/plugins.json`
（八千多条，每天更新）。三种来源都能装：

| 目录里的写法 | 实际做的事 |
|---|---|
| `add @scope/pkg` / `add pkg@1.2.3` | 从 npm 拉 tarball |
| `add github:owner/repo`（可带 `#子目录`） | 从 codeload 拉仓库快照 |
| `add "https://…/x.tgz"` | 直接下这个包 |

剩下那些"克隆仓库跑 install.sh"的条目**不是一键装的**，会标成「需手工装」——
硬猜会装出个半成品，不如当场说清楚。

装进来之后，`plugins/<id>/` 里是这样：

```
plugins/dsh-cot-anchor/
  package.json      作者原来的（不动它）
  lib/index.js      作者原来的入口
  plugin.json       ← 本程序生成的清单（kind: "dsh"，entry 指向 lib/index.js）
  node_modules/@deepseek-ai/*    ← 本程序生成的桩（见下）
  .laser-install.json           来源记录：从哪装的、什么版本
```

**为什么要生成桩**：dsh 插件的 `peerDependencies` 普遍写着 `@deepseek-ai/dsh`
（整个 dsh 本体）。照 npm 的规矩装依赖会顺手拉下几百兆，而且没有 dsh 运行时也跑不起来。
所以这里只解插件自己的文件，再按它**实际 import 的名字**生成 `@deepseek-ai/*` 的桩：
常量、函数、类都能取到，调用/构造返回的还是桩，只有真拿它当服务用时才记一笔 `limits`。
桩放在插件的 `node_modules` 里而不是改宿主的模块解析 —— 那是实验性 API，
版本一变就失效，而且排障时"为什么 import 到了奇怪的东西"更难查。

**卸载**：已装插件那一行 hover 会出现「卸载」。目录挪到 `plugins/.trash/`，
不是真删 —— 和技能卸载同一个理由，点错一次的成本不能是"那个插件没了"。
`plugin.json` 是判断"这确实是个插件"的依据，没有它的目录不会被当成插件，也不会被卸。

**装完到底能不能用，看它贡献了什么**：装好之后设置页会写两句话 ——
「已接管 工具 / 命令 / 提示词」和「依赖 dsh 的 N 个服务」。前者是它真能干活的部分，
后者是它想干但这儿没有的部分。举例：

- `billion-context` 装完显示「命令：/acp /acp-cache」，敲 `/acp` 会真的问它的本机代理，
  5 毫秒拿到实时状态；但它注册的设置页路由（`webServer`）没有对应物，那部分标缺。
- 纯逻辑插件（读文件、算东西、记日志、监听事件）能完整工作。
- 只做预设/提示词注入、完全依赖会话内核的插件，装完会是一排「依赖 dsh 的 N 个服务」——
  这不是坏了，是它本来就这么设计。


## 写一个插件的完整流程

1. 在 `plugins/` 下建目录，写 `plugin.json`（`default: false` 先关着）；
2. 写 `main.py` 的 `setup(api)`，用上面六个扩展点；
3. `.env` 里加 `PLUGINS=my-plugin`（或在设置 → 插件里看它出现）；
4. 设置 → 插件 → **重新加载插件**（改完不用重启程序）；
5. 看 `laser.log` 和设置页的状态：`不可用` 会带原因。

两个现成的参照：

| 目录 | 演示什么 |
|---|---|
| `plugins/example-hello/` | 原生插件，六个扩展点里用了五个，注释写清了每段对应什么真实场景 |
| `plugins/dsh-example/` | cordis 插件，同一个文件既能装本程序也能装 dsh |

## 三条必须知道的

**1. 装插件 = 信任它。** 插件跑在主进程里，拿得到本机权限（`api` 只限制"怎么注册"，
不限制插件自己的代码）。沙箱挡的是模型，不是插件 —— 别指望它当安全边界。

**2. 一个插件坏了不影响别的。** 清单写错、`import` 抛异常、`setup` 崩了 ——
都只让**这一个**标成不可用，其余照常加载，程序照常跑。

**3. 工具重名会被拒。** 两个插件抢同一个工具名、插件抢技能已有的工具名，
都会在加载时报错（而不是"看加载顺序谁赢"）。路由抢路径同理（前缀限制）。
