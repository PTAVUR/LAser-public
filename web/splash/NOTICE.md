# 启动动画的来源与许可

本目录下的 `splash.css`、`splash.js` 来自开源插件 **dsh-startup-screen**：

| | |
|---|---|
| 作者 | 6shenhonghong9 |
| 仓库 | https://github.com/6shenhonghong9/dsh-startup-screen |
| 许可 | MIT（见仓库内 LICENSE） |
| 取用版本 | 2026-10-31 的仓库快照 |
| 改动 | 运行时整段内联进启动页（`app/splash.py`）；品牌标识与文案换成本程序的 |

MIT 允许修改与再分发，前提是保留版权与许可声明 —— 这份文件就是那条声明。

## 换掉的部分

原片的品牌是三处 DeepSeek 资产，这里逐处替换成同风格的自有版本：

| 位置 | 原 | 现 |
|---|---|---|
| 第一幕中景标识 | DeepSeek 鲸鱼（`WHALE_PATH`） | LAser「开口 A + 橘点」（`MARK_A` / `MARK_DOT`） |
| 中央标识下方小字 | `D E E P S E E K` | `L A S E R`（`logoLabel`） |
| 终幕标识下方小字 | `D E E P S E E K  ·  H A R N E S S` | `L A S E R  ·  A G E N T`（`welcomeLabel`） |

## 公开仓库保留的音频

公开仓库只保留启动页实际播放的 6 段 MP3：

```text
web/splash/audio/en/line-1.mp3
web/splash/audio/en/line-2.mp3
web/splash/audio/en/line-3.mp3
web/splash/audio/en/line-4.mp3
web/splash/audio/en/line-5.mp3
web/splash/audio/en/line-6.mp3
```

`data/splash/` 下的源 WAV、参考音频和试听 take **不随公开仓库分发**。

### 权利边界

- `line-1` ~ `line-5` 是上游插件使用的真声素材，来自第三方视频；
- `line-6` 是基于同一音色合成的落幕词；
- 上游 README 明确写明：音频素材（人声与音效）取自第三方视频，相关权利归原权利人；
  上游**未获得任何形式的授权或背书**；
- 上游的 MIT 许可只覆盖作者原创的代码与文案，**不覆盖**这些音频；
- 二次创作与再分发风险由使用者自行承担。

因此，本仓库**不对这 6 段音频授予任何许可**，也不保证可以再分发、商业使用或用于其他用途。
需要使用的人应自行向权利人取得授权。

如果任何权利人认为这些内容侵犯了其权益，请联系 **alan_olav@qq.com**，说明具体文件与
权利依据；核实后会尽快删除相关内容。完整第三方说明见仓库根目录
[`NOTICE.md`](../../NOTICE.md)。
