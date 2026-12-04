# 第三方来源、许可与联系

LAser 的**代码**采用 MIT License，见根目录 [`LICENSE`](LICENSE)。这个文件说明代码之外的内容，尤其是随仓库分发的启动动画音频。Python / Web / Android 依赖的完整许可证清单见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

## 启动动画

| 内容 | 来源 | 许可 |
|---|---|---|
| `web/splash/splash.css`、`web/splash/splash.js` | [dsh-startup-screen](https://github.com/6shenhonghong9/dsh-startup-screen)，作者 6shenhonghong9 | MIT |
| `web/splash/audio/en/line-1.mp3` ~ `line-6.mp3` | 前五句为上游插件使用的真声素材，来自第三方视频；第六句为基于同一音色的合成落幕词 | **不属于 MIT，未获得再分发授权** |

### 启动音频的权利说明

这 6 段 MP3 仅用于 LAser 启动动画的演示。上游 `dsh-startup-screen` 的免责声明明确写明：

- 音频素材（人声与音效）取自第三方视频；
- 相关权利归原权利人所有；
- 上游未获得任何形式的授权或背书；
- MIT 只覆盖上游作者原创的代码与文案，**不覆盖**这些音频；
- 二次创作、再分发的风险由使用者自行承担。

因此，本仓库**不对这 6 段音频授予任何许可**，也不保证可以用于再分发、商业使用或其他用途。需要使用这些音频的人应自行向权利人取得授权。

如果任何权利人认为这些内容侵犯了其权益，请联系 **alan_olav@qq.com**，说明具体文件与权利依据；核实后会尽快删除相关内容。

## Android 内置前端库

| 文件 | 项目 | 许可 |
|---|---|---|
| `mobile/android/app/src/main/assets/marked.umd.js` | [marked](https://github.com/markedjs/marked) v16.4.2 | MIT |
| `mobile/android/app/src/main/assets/purify.min.js` | [DOMPurify](https://github.com/cure53/DOMPurify) 3.4.17 | Apache-2.0 / MPL-2.0 |

## 外部程序

LAser 会调用一些**用户自行安装**的外部程序，但不在本仓库分发它们的二进制：

- mpv：GPL-2.0-or-later，见 [`skills/media/NOTICE.md`](skills/media/NOTICE.md)；
- foobar2000：闭源免费软件，见同一份 NOTICE；
- FlyingMouse Format：非商用许可，见 [`skills/convert/NOTICE.md`](skills/convert/NOTICE.md)。

## 本地小模型

LAser 的本地小模型适配器（LoRA）和 Gemma 底模**不随本仓库分发**。它们的发布状态与许可见 [`docs/LOCAL_MODEL.md`](docs/LOCAL_MODEL.md)。适配器是 Gemma 4 的衍生作品，受 Gemma Terms of Use 约束，不是 MIT。

## 联系

- 一般问题、侵权删除：**alan_olav@qq.com**
- 代码许可：MIT，见 [`LICENSE`](LICENSE)
