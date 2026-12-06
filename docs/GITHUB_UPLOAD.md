# 上传 GitHub 前检查清单

> 本文只列“提交/发布前必须确认”的事项，不包含密钥或本机路径。

## 1. 绝对不要提交

以下文件/目录已经在 `.gitignore` 中，提交前仍要再确认一次：

- `.env`、`models.json`：含 API Key、网关地址、模型配置。
- `workspace/`：对话、运行记录、用户数据、模型权重、媒体缓存。
- `laser.log`、`*.log`：运行日志，可能含路径和请求细节。
- `release/`、`build/`、`dist/`、`_backup/`、`LAser.exe`、`*.bak`。
- `certs/`、`*.pem`、`*.key`、`*.p12`、`*.pfx`。
- `mobile/android/keystore.properties`、`*.jks`：Android 签名材料。
- `.plugin-data/`、`plugins/**/vendor/`、`ext/` 的抓取数据。
- `skills/.trash/` 和用户生成的课程/自造工具（当前已有部分文件被历史跟踪，`.gitignore` 只能挡住以后新增的；上传前需用 `git rm --cached` 并决定是否清理历史）。

检查命令：

```powershell
git status --short
git status --ignored --short
git ls-files | Select-String -Pattern '(^|/)(\.env|models\.json|workspace/|release/|.*\.(pem|key|p12|pfx|jks|log))$'
```

## 2. 必须加入仓库的新文件

当前这些模块/文档是 untracked，提交时不要漏：

- `app/api/media.py`
- `app/media_preview.py`
- `app/model_check.py`
- `app/remote_confirm.py`
- `app/remote_policy.py`
- `app/security/`
- `app/tailscale.py`
- `docs/ORCHESTRATOR.md`
- `docs/TAILSCALE.md`
- `docs/GITHUB_UPLOAD.md`
- `THIRD_PARTY_NOTICES.md`
- `mobile/android/app/src/main/assets/`（公开仓库自己的 `NOTICE.md` 保留）
- `mobile/android/app/src/main/java/com/laser/mobile/ApiKeyStore.java`
- `mobile/android/app/src/main/java/com/laser/mobile/TokenStore.java`

建议逐项 `git add`，不要直接 `git add -A` 后再猜哪些被带进去。

## 3. 第三方素材/许可证

以下内容不是 MIT，上传/分发前需要确认授权，不能直接当成本项目代码发布：

- `web/splash/audio/`：第三方真人语音，`web/splash/NOTICE.md` 已注明权利不清晰。
- `data/splash/ref-original.wav`、`data/splash/takes/`：克隆参考音频，文档写明“不分发”。
- `skills/.trash/teach__*`：用户课程内容。
- `demo-550c-boot/` 中的 UEG 标识/脚本（工作区已删除，但历史提交仍可能保留）。
- `ext/route/cache/web/station_name.js`、`ext/route/data/schedule/`：路线程序抓取数据，NOTICE 明确不得再分发；当前工作区未跟踪，源码包也已排除。
- 移动端 `marked.umd.js`、`purify.min.js`、AndroidX 依赖已在 `THIRD_PARTY_NOTICES.md` 补声明。

**公开仓库当前的决定**：

- `web/splash/audio/en/*.mp3`（6 个）**保留在仓库和 Release 中**，按根目录
  `NOTICE.md` 和 `web/splash/NOTICE.md` 明确声明“不属于 MIT、未获得再分发授权、
  权利人可联系删除”。不重写历史，也不 `git rm --cached`。源码包
  `LAser-src.zip` 为避免二次分发仍不含这 6 个文件（开发者可从仓库取得或自行生成）。
- `data/splash/`、`skills/.trash/`、`demo-550c-boot/` 不在公开仓库跟踪；源码包已排除。
- 如果权利人提出异议：优先删除 `web/splash/audio/` 并重新打包，或换成自有/已授权素材。
  只做 `git rm --cached` 只能让下一次提交的 HEAD 不含，旧提交仍可访问；彻底清理历史
  需要改写提交并 `git push --force`，会让所有克隆失效，必须单独确认。
- 发布前确认 `NOTICE.md`、`THIRD_PARTY_NOTICES.md`、`web/splash/NOTICE.md` 都在包内。

## 4. 代码与发布检查

```powershell
.\.venv\Scripts\python.exe -m compileall -q app skills scripts
.\.venv\Scripts\python.exe -m ruff check app skills scripts --select F,E9
node --check mobile\android\app\src\main\assets\local_chat.js
.\.venv\Scripts\python.exe -u scripts\selftest.py
```

当前作者环境自测：**356/356 通过**。干净环境依赖：

- Python 依赖见 `requirements.txt`。
- 可选：`ffmpeg`/`ffprobe`（媒体转码）、Node（部分插件）。
- 自测会创建并清理自己的 fixture；但仍建议在提交前用干净 clone 再跑一次。

## 5. 构建产物

发布包不要直接 `git add`。构建后上传到 GitHub Releases：

```powershell
.\.venv\Scripts\python.exe -m PyInstaller laser.spec --noconfirm --clean --distpath .
.\.venv\Scripts\python.exe scripts\make_release.py
```

`release/` 和 `LAser.exe` 应继续被 `.gitignore` 忽略；只把二进制作为 Release 资产上传。

以下为 v0.3.0 的构建校验值（2026-12-06 19:33 构建）：

| 产物 | SHA256 |
|---|---|
| `LAser.exe` | `C211799B5BB1C69B5C5744948D69F37F5EF7C8A897218576C3B2EC53A5F19E4E` |
| `release/LAser-win64.zip` | `013A551A6742E4A53686F9343040BDAF2700ED57CF92E45916062BF87E667AFA` |

`LAser.exe --selftest` 已通过；release zip 的 `.env` 三个 Key 字段均为空。
这些二进制不进 Git，只作为 GitHub Release 资产。

## 6. 提交前最后一眼

- `git diff --check`：没有多余空白/冲突标记。
- `git diff --stat`：确认没有把用户数据/日志/测试产物带进来。
- 确认 `app/sealed.py` 的 `_BLOB` 为空（或明确决定是否随包分发内置 Key）。
- 确认 `.env.example` 只有占位，不含真实 Key。
- 确认 README 的截图/链接/测试数量与当前版本一致。
