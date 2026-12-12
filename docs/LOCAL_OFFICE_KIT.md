# 文档预览内核 libreoffice-kit（自行下载）

> 发布包**不内置**这个目录。需要 Word / PPT / Excel 转 PDF、逐页预览时再装；
> 不装也能用：程序会回退系统 LibreOffice，没有系统 LibreOffice 时仍可做基础结构预览。

## 什么时候需要

- **需要**：想在 LAser 里像看图一样预览 Word / PPT / Excel，或把 Office 文档导出成 PDF。
- **不需要**：只处理 HTML / PDF / CSV / 图片 / 音视频，或已经装了系统 LibreOffice 且接受回退。

## 下载

Windows x64 使用 npm 上的预编译包（约 182 MB）：

- 包名：`@deepseek-ai/libreoffice-kit-win32-x64`
- 版本：以 npm 最新版为准（本文示例 `0.2.4`）
- 页面：<https://www.npmjs.com/package/@deepseek-ai/libreoffice-kit-win32-x64>
- 直接下载：<https://registry.npmjs.org/@deepseek-ai/libreoffice-kit-win32-x64/-/libreoffice-kit-win32-x64-0.2.4.tgz>

上游仓库：<https://github.com/deepseek-ai/dsh-libreoffice-kit>

> GitHub Release 里的 `deepseek-ai-libreoffice-kit-0.2.5.tgz` 是 Node API 包；
> Windows 的 `libreoffice-kit.exe` 与 `program/` 引擎在 npm 的 `win32-x64` 包里。

## 放到程序目录

解压后，npm 包的内容在 `package/` 下。把它放进 LAser 程序目录的
`ext/libreoffice-kit/`，最终结构必须是：

```text
LAser.exe
ext/
└─ libreoffice-kit/
   ├─ bin/
   │  └─ libreoffice-kit.exe
   ├─ program/
   │  └─ program/
   ├─ licenses/
   ├─ sources/
   ├─ package.json
   └─ prebuilds.json
```

PowerShell 示例：

```powershell
$ver = "0.2.4"
Invoke-WebRequest `
  "https://registry.npmjs.org/@deepseek-ai/libreoffice-kit-win32-x64/-/libreoffice-kit-win32-x64-$ver.tgz" `
  -OutFile kit.tgz
tar -xzf kit.tgz
New-Item -ItemType Directory -Force ext\libreoffice-kit | Out-Null
Copy-Item -Path package\* -Destination ext\libreoffice-kit -Recurse -Force
```

也可以用 npm 打包后解压：

```powershell
npm pack @deepseek-ai/libreoffice-kit-win32-x64@0.2.4
tar -xzf deepseek-ai-libreoffice-kit-win32-x64-0.2.4.tgz
```

## 验证

1. 确认 `ext\libreoffice-kit\bin\libreoffice-kit.exe` 存在；
2. 启动 LAser，预览一个 `.docx` / `.pptx` / `.xlsx`；
3. 如果没生效，看 `laser.log` 里 `libreoffice` 相关行；
4. 也可以不放在默认目录，在 `.env` 里指定：

```dotenv
LIBREOFFICE_KIT_EXE=ext/libreoffice-kit/bin/libreoffice-kit.exe
# 或整个目录：
# LIBREOFFICE_KIT_HOME=ext/libreoffice-kit
```

相对路径按程序目录解析。

## 许可

`libreoffice-kit` 与其中静态链接的 LibreOfficeKit 内核均为 **MPL-2.0**。
如果把它随程序一起再分发，请保留 `licenses/`、`program/license.txt`、
`program/NOTICE` 和 `sources/`，并确保接收者能获取对应源码。
