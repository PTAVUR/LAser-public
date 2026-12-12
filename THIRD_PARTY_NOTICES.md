# 第三方组件与许可证说明

LAser 自身代码见 `LICENSE`。下面列出随程序分发的第三方组件，以及运行时可选用到的外部程序；
完整许可证文本以各项目仓库/发布页为准，若你重新分发本程序，请保留本文件并遵守对应许可证。

| 组件 | 用途 | 许可证 | 来源 |
|---|---|---|---|
| FastAPI / Starlette | HTTP API | MIT / BSD-3-Clause | https://github.com/fastapi/fastapi |
| uvicorn | ASGI 服务器 | BSD-3-Clause | https://github.com/encode/uvicorn |
| pydantic | 数据结构校验 | MIT | https://github.com/pydantic/pydantic |
| pandas / numpy | 表格与数值计算 | BSD-3-Clause | https://pandas.pydata.org / https://numpy.org |
| python-dotenv | 读取 .env | BSD-3-Clause | https://github.com/theskumar/python-dotenv |
| pythonnet / clr-loader | pywebview 的 .NET 桥 | MIT | https://github.com/pythonnet/pythonnet |
| aiohttp | edge-tts 的 HTTP 客户端 | Apache-2.0 | https://github.com/aio-libs/aiohttp |
| pefile | PE/EXE 格式识别（可选） | MIT | https://github.com/erocarrera/pefile |
| pywebview | 桌面窗口 | BSD-3-Clause | https://github.com/r0x0r/pywebview |
| openai-python | 模型客户端 | Apache-2.0 | https://github.com/openai/openai-python |
| cryptography | TLS 证书生成 | Apache-2.0 OR BSD-3-Clause | https://github.com/pyca/cryptography |
| **fpdf2** | PDF 导出 | **LGPL-3.0** | https://github.com/py-pdf/fpdf2 |
| **edge-tts** | 语音合成 | **LGPL-3.0** | https://github.com/rany2/edge-tts |
| python-docx | Word 导出 | MIT | https://github.com/python-openxml/python-docx |
| python-pptx | PPTX 导出 | MIT | https://github.com/scanny/python-pptx |
| lxml | python-docx/python-pptx 的 XML 后端 | BSD-3-Clause | https://github.com/lxml/lxml |
| XlsxWriter | python-pptx 的图表/表格后端 | BSD-2-Clause | https://github.com/jmcnamara/XlsxWriter |
| openpyxl | Excel 导出 | MIT | https://foss.heptapod.net/openpyxl/openpyxl |
| xlrd | 旧版 Excel 读取 | BSD-3-Clause | https://github.com/python-excel/xlrd |
| Pillow | 图片处理 | HPND | https://github.com/python-pillow/Pillow |
| pycryptodome | AES 解密（NCM 等） | BSD-2-Clause AND Unlicense AND MIT | https://github.com/Legrandin/pycryptodome |
| qrcode | 配对二维码 | BSD-3-Clause | https://github.com/lincolnloop/python-qrcode |
| zxing-android-embedded | Android 扫码 | Apache-2.0 | https://github.com/journeyapps/zxing-android-embedded |
| AndroidX Core | Android 兼容层 | Apache-2.0 | https://developer.android.com/jetpack/androidx |
| marked | 手机端 Markdown 渲染 | MIT | https://github.com/markedjs/marked |
| DOMPurify | 手机端 HTML 清洗 | Apache-2.0 OR MPL-2.0 | https://github.com/cure53/DOMPurify |
| mpv | 音视频播放（外部程序） | GPL-2.0+ / LGPL-2.1+ | https://mpv.io |
| foobar2000 | 音频试听（外部程序） | 专有免费软件 | https://www.foobar2000.org |
| FlyingMouse Format | 格式转换（外部程序） | 见其自带许可 | 随 `skills/convert` 说明 |
| **libreoffice-kit** | Word/Excel/PPT/PDF 预览与格式转换（DeepSeek 预编译 LibreOfficeKit 内核；不随发布包分发，用户按 `docs/LOCAL_OFFICE_KIT.md` 下载到 `ext/libreoffice-kit/`） | **MPL-2.0** | https://github.com/deepseek-ai/dsh-libreoffice-kit |
| **LibreOffice / LibreOfficeKit** | libreoffice-kit 内含的文档内核（静态链接，不依赖系统安装） | **MPL-2.0** | https://www.libreoffice.org |
| pypdfium2 | 把内核导出的 PDF 逐页渲染成图片 | Apache-2.0 / BSD-3-Clause | https://github.com/pypdfium2-team/pypdfium2 |
| PDFium | pypdfium2 的 PDF 渲染引擎 | BSD-3-Clause | https://pdfium.googlesource.com/pdfium |

## Python 间接依赖（随 exe / venv 分发）

直接依赖见 `requirements.txt`；下面是这些包实际带入的传递依赖。许可证以各项目仓库为准。

| 组件 | 用途 | 许可证 | 来源 |
|---|---|---|---|
| httpx2 / httpcore2 | openai 的 HTTP 客户端 | BSD-3-Clause | https://github.com/encode/httpx |
| certifi | CA 根证书 | MPL-2.0 | https://github.com/certifi/python-certifi |
| anyio / sniffio | 异步 I/O 与后端探测 | MIT / MIT OR Apache-2.0 | https://github.com/agronholm/anyio |
| h11 / click | uvicorn 的 HTTP 与 CLI | MIT / BSD-3-Clause | https://github.com/python-hyper/h11 |
| jiter | openai 的流式 JSON 解析 | MIT | https://github.com/pydantic/jiter |
| typing_extensions / annotated-types | 类型兼容与注解 | PSF-2.0 / MIT | https://github.com/python/typing_extensions |
| pydantic_core | pydantic 的运行时核心 | MIT | https://github.com/pydantic/pydantic |
| python-dateutil / six | pandas 的日期解析 | Apache-2.0 OR BSD-3-Clause / MIT | https://github.com/dateutil/dateutil |
| tzdata | 时区数据库 | Apache-2.0 | https://github.com/python/tzdata |
| et_xmlfile | openpyxl 的 XML 写入 | MIT | https://foss.heptapod.net/openpyxl/et_xmlfile |
| cffi / pycparser | cryptography 的 C 绑定 | MIT-0 / BSD-3-Clause | https://github.com/python-cffi/cffi |
| aiohappyeyeballs / aiosignal / frozenlist / multidict / propcache / yarl | aiohttp / edge-tts 的异步网络栈 | PSF-2.0 / Apache-2.0 / Apache-2.0 / Apache-2.0 / Apache-2.0 / Apache-2.0 | https://github.com/aio-libs |
| idna | 国际化域名 | BSD-3-Clause | https://github.com/kjd/idna |
| attrs | 属性类工具 | MIT | https://github.com/python-attrs/attrs |
| bottle / proxy_tools / websocket-client | pywebview 的本地服务与桥接 | MIT / MIT / Apache-2.0 | https://github.com/r0x0r/pywebview |
| pywin32 / pywin32-ctypes | Windows 原生调用 | PSF / BSD-3-Clause | https://github.com/mhammond/pywin32 |
| defusedxml | 安全 XML 解析 | PSF-2.0 | https://github.com/tiran/defusedxml |
| fonttools | 字体处理 | MIT | https://github.com/fonttools/fonttools |
| tabulate | 纯文本表格 | MIT | https://github.com/astanin/python-tabulate |
| packaging | 版本与依赖解析 | Apache-2.0 OR BSD-2-Clause | https://github.com/pypa/packaging |
| opentelemetry-api | 可选遥测接口 | Apache-2.0 | https://github.com/open-telemetry/opentelemetry-python |
| annotated-doc / typing-inspection | FastAPI/pydantic 的注解辅助 | MIT / MIT | https://github.com/fastapi/annotated-doc |
| colorama | Windows 终端颜色 | BSD-3-Clause | https://github.com/tartley/colorama |
| truststore | 系统证书库接入（工具链） | MIT | https://github.com/sethmlarson/truststore |

## 构建工具与运行时

| 组件 | 用途 | 许可证 | 说明 |
|---|---|---|---|
| Python 3.14 | 运行时 | PSF-2.0 | PyInstaller 打包时会带入 exe |
| PyInstaller | 生成单文件 exe | GPL-2.0-or-later，带 bootloader 例外 | bootloader 会嵌入 exe；允许分发由它打包的程序 |
| altgraph | PyInstaller 的依赖 | MIT | 构建期使用 |
| pyinstaller-hooks-contrib | PyInstaller 的第三方 hooks | Apache-2.0 | 构建期使用 |
| ruff / vulture / pip / setuptools | 静态检查、死代码检查、安装 | MIT | 开发/构建期使用，不进入运行逻辑 |

## 系统与可选外部组件

| 组件 | 用途 | 许可 / 分发方式 |
|---|---|---|
| Microsoft Edge WebView2 Runtime | 桌面窗口渲染 | 微软专有运行时；系统已安装时由 pywebview 调用，**不随发布包分发**—— https://developer.microsoft.com/microsoft-edge/webview2/ |
| Microsoft Edge / Google Chrome | 高保真图片版 PPT 截图、`fetch_url(browser=true)` 浏览器兜底 | 微软/Google 专有浏览器；系统已装时调用，**不随发布包分发** |
| ffmpeg / ffprobe | MKV/AVI/WMV 等媒体转码 | 可选，由用户另行安装；许可证取决于所装构建（LGPL/GPL）—— https://ffmpeg.org |
| Tailscale | 远程访问（可选） | BSD-3-Clause；由用户安装，不随包分发—— https://tailscale.com |
| Node.js / npm | dsh 插件的可选运行时与插件安装 | MIT；由用户安装，不随包分发—— https://nodejs.org |
| DeepSeek Harness / dsh | 可选外部智能体运行时 | 由用户自行安装；许可随其发布 |
| 系统 LibreOffice | 嵌入内核缺失时的文档回退 | MPL-2.0；由用户安装，不随包分发—— https://www.libreoffice.org |

## LGPL 组件（fpdf2 / edge-tts）说明

这两个组件以 **LGPL-3.0** 分发。LAser 以独立 Python 包方式调用它们，没有修改其源码。
按 LGPL 要求，接收者可以替换为修改后的版本；本程序分发时保留组件名称与来源链接，
源码可从上面的仓库获取。若你对外分发修改后的 LAser，请同时提供这些组件的许可证文本
和源码获取方式（或允许替换它们的等价方式）。

## libreoffice-kit / LibreOfficeKit 说明

LAser 可选使用 **DeepSeek Harness 同款**的预编译 `libreoffice-kit`：
它把 LibreOfficeKit 内核静态链接进 `libreoffice-kit.exe`，再加一份精简的
`program/` 配置。这个目录约 182 MB，**不随发布包分发**；需要文档预览的用户
按 [`docs/LOCAL_OFFICE_KIT.md`](docs/LOCAL_OFFICE_KIT.md) 自行下载到：

    ext/libreoffice-kit/
      bin/libreoffice-kit.exe
      program/program/…
      licenses/…
      sources/…

程序优先找 `LIBREOFFICE_KIT_EXE` / `LIBREOFFICE_KIT_HOME`，其次是程序目录的
`ext/libreoffice-kit`；只有这个本地包完全缺失时才回退系统 LibreOffice
（`LIBREOFFICE_EXE` / `SOFFICE_EXE` / PATH / Program Files）。

LibreOffice 与 libreoffice-kit 均以 **MPL-2.0** 分发。如果用户或分发者把
`ext/libreoffice-kit` 随程序一起再分发，请保留 `licenses/`、`program/license.txt`、
`program/NOTICE` 和 `sources/`；MPL 要求接收者能够获取对应源码（仓库地址见上表）。
LAser 只调用 helper 的本地命令行，不修改其代码。

## 不包含在本项目 MIT 许可内的素材

- `web/splash/audio/`：第三方真人语音片段，`web/splash/NOTICE.md` 已注明权利不清晰；
  本项目不声称拥有其版权。对外分发前请替换为自有/已授权素材，或删除该目录。
- `ext/route/cache/web/station_name.js`、`ext/route/data/schedule/`：路线程序抓取数据，
  `ext/route/NOTICE.md` 明确不得再分发。源码包已排除这些文件。
- `demo-550c-boot/`：UEG 标识与示例脚本，已从工作区删除；历史提交中的副本不在本项目
  MIT 许可范围内。
