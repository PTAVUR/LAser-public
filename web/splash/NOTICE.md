# 启动动画的来源与许可

本目录下的 `splash.css`、`splash.js` 来自开源插件 **dsh-startup-screen**：

| | |
|---|---|
| 作者 | 6shenhonghong9 |
| 仓库 | https://github.com/6shenhonghong9/dsh-startup-screen |
| 许可 | MIT（见仓库内 LICENSE） |
| 取用版本 | 2026-10-31 的仓库快照 |
| 改动 | 运行时整段内联进启动页（`app/splash.py`）；品牌标识与文案换成本程序的（见下） |

## 为什么原样用

它是一段自带时间轴的独立运行时：给一个 `<div id="dsh-startup-root">` 和一份配置，
就从"黑幕标识"演到"色散揭幕"。自己重画一遍只会得到"像，但不是"的东西。
所以**版式、时间轴、动效一行没动**，只换了"里面装的是谁"。

## 换掉的部分（2026-11-01）

原片的品牌是三处 DeepSeek 资产，这里逐处替换成同风格的自有版本：

| 位置 | 原 | 现 |
|---|---|---|
| 第一幕中景标识 | DeepSeek 鲸鱼（`WHALE_PATH`） | LAser「开口 A + 橘点」（`MARK_A` / `MARK_DOT`） |
| 中央标识下方小字 | `D E E P S E E K` | `L A S E R`（`logoLabel`） |
| 终幕标识下方小字 | `D E E P S E E K  ·  H A R N E S S` | `L A S E R  ·  A G E N T`（`welcomeLabel`） |

几处连带改动：

- `brand1/2/3`、`orgZh/orgEn/orgSub`、`welcomeBox`、`footer` 的**默认值**也换成 LAser
  （Host 侧 `app/splash.py` 本来就会显式传一遍，改默认值只是让这份文件自己自洽）。
- `REV 0.1.0 · WEB PROFILE` → `REV 0.1.0 · LOCAL RUNTIME`（"WEB PROFILE" 是 dsh 的概念）。
- 标识路径不是描的矢量图：顶点是从 `assets/icon_source.png`（1024 母版）逐行量出来、
  等比缩到 50×50 的，和 exe 图标同一个形。橘点的颜色取 `accent`（品牌主色）。

MIT 允许修改与再分发，前提是保留版权与许可声明 —— 这份文件就是那条声明。

## 授权不了的部分

### 旁白（2026-11-01 起：前五句改用原声）

| | |
|---|---|
| 产物 | `web/splash/audio/en/line-1..6.mp3`（48 kbps 单声道，六段共 9.06 秒 / 56.5 KB）<br>**只带英文一套** |
| `line-1`~`line-5` | **原插件的真声素材**（仓库 `lib/assets/line-1..5.mp3` 原样取用）。只做了两件事：响度统一到 −16 LUFS、转成 24 kHz / 48 kbps 以便内联；**语速一点没动** |
| `line-6` | 本程序自己合成的落幕词：`Welcome to laser.`（1.79 秒）—— 念的是本程序自己的名字 |
| 台词 | 见 `scripts/make_splash_audio.py` 的 `LINES`。注意 `STEPS[].say` 只是 TTS 回落文案，**与素材念的并不逐字一致**（上游自己在 `AUDIO-FIELDS.md` 里写明：素材是从第三方视频剪的真人声） |
| 操作 | `python scripts/make_splash_audio.py --takes data/splash/takes --lang en --only line-1,line-2,line-3,line-4,line-5,line-6 --native` |

**权利边界**：这五段人声取自**第三方视频**，上游 README 明说"相关权利归原权利人所有，
本项目不对上述风格与素材主张任何权利"，MIT 也不覆盖它们。这里照抄一句上游的立场：
**本程序不主张任何权利，也不对再分发做任何保证**；音色与素材属于原权利人。

### 为什么终幕不是原声

上游 `AUDIO-FIELDS.md` 写明：原片那句欢迎语只有 **0.34–0.63 秒**（就是一声 `Welcome.`），
短到会让终幕"话没说完画面就跳"。上游后来换过两版自制落幕词，现在那版 3.73 秒念的是
`Welcome to use DeepSeek Harness` —— **品牌名与本程序对不上**。

所以终幕是自己用同一把嗓子克隆的，内容是 `Welcome to laser.`（1.79 秒）：既补上了
"欢迎谁"，又念的是本程序的名字。合成时有个坑 —— **`laser` 必须全小写**：写成 `LAser`
会被逐字母念成 "L-A-S-E-R"，写成 `laser agent` 会被念成 "Lay's Aragent"（试了 6 个
种子全糊）。全小写它才当成一个词读成 /ˈleɪzə/。

### 2026-11-01 之前的做法（留档）

早先判断"那批素材是上游作者用 TTS 生成的"，因此**一份都没有分发**，旁白全部用
GPT-SoVITS 克隆合成（参考音频是从原片截的 3.45 秒，即 `data/splash/ref-original.wav`）。
上游文档后来澄清那五段是真人声，加上用户明确要求"优先用原版音频"，才改成现在的方案。
克隆那套的办法仍在（`--ref` + `--tries`），日后要加别的语言还能用。

技术上还有一条要记住：浏览器与 WebView 默认不给"没有用户手势"的页面放声音。
桌面端启动时通过 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS`
加了 `--autoplay-policy=no-user-gesture-required`（见 `app/desktop.py`），
否则第一句会被静默吞掉，直到用户点一下 SKIP 才出声 —— 那时动画已经演完了。

