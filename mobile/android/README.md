# LAser 手机壳（Android）

手机有两个入口，顶部的两个胶囊随时可切：

- **本机对话**：手机直接连 OpenAI 兼容网关，做纯文本问答。电脑 APP 关掉也能用；
  不跑工具、不读电脑文件、不执行任务。
- **连接电脑**：WebView 打开电脑上的完整 LAser，规划/工具/数据仍在电脑上跑。

两个 WebView 都常驻，切换只是显示/隐藏。从电脑切到本机对话不会断开电脑，
电脑上的任务和通知继续；切回去页面也还在。

> 首次启动不再强制填电脑地址。没连接时点「连接电脑」，屏幕中间会弹出配对卡片：
> 扫码、粘配对链接或手填地址都行。

## 模型同步

本机与电脑的模型默认保持一致：

- 本机改模型 → 已连接电脑时自动 `POST /api/mobile/api`（只推 `model`）；
- 电脑页面加载完 → 自动拉一次 `/api/mobile/api`，本机没改过就采用电脑的模型；
- 本机离线时改过模型（dirty）→ 下次连上电脑时把本机模型推回电脑。

接口地址与 API Key 仍由用户分别填写；手机本地保存的 Key 只存在应用私有目录，
`allowBackup=false`，不上传、不写日志。

> 升级后第一次：如果 Key 以前只填在电脑上，手机本机需要再输一次（电脑接口只回打码值）；
> 之后在手机设置页保存时会自动留一份。网关地址会在本机为空时自动从电脑抄过来。

本机对话页的视觉与电脑端共用同一套设计令牌：白色主区、灰底用户气泡、无气泡的助手正文、
圆角输入卡与圆形发送键；顶部两个胶囊也用同一组品牌色/描边色。

## 本机对话（M4）

本机页现在是完整的会话界面，数据在手机 SQLite（`laser_chat.db`），不依赖电脑：

- **对话记录**：左侧抽屉里新建 / 打开 / 改名；置顶的会话排在最前；
- **消息树**：`parent_id + selected_child_id`；重新生成、编辑重发都新建兄弟分支，
  旧回答不删除；
- **撤回**：把当前路径退回父节点，分支仍保留；从上一轮的「分支」里可以恢复；
- **思考过程**：固定在上方的「思考过程」条，展开后是独立窗口；历史消息的
  思考也可以点开。窗口有自己的滚动跟随，不会拽动主对话；
- **流式输出**：SSE 增量渲染；用户往上滑后只更新内容，不再强制滚回底部，
  回到底部附近才恢复跟随；切换分支时保持切换按钮在视口里的位置；
- **Markdown**：助手正文/思考用 marked + DOMPurify 渲染并清洗，代码块、列表、
  表格可用；
- 旧版本 SharedPreferences 里的 `history` 首次打开自动迁成一条会话。

## 语音输入（电脑端转写）

手机不装模型，也不在手机做识别。小模型是电脑端的选装件：LAser 会检测电脑上
有没有装好本地 Gemma 4 E2B（仓库、Python 环境、权重），并且服务实际就绪时，
「连接电脑」页的输入框才会出现麦克风：

1. 手机原生 `AudioRecord` 录 16kHz 单声道 WAV（单次最多 20 秒）；
2. 传到电脑 `POST /api/asr/transcribe`；
3. 电脑用 Gemma 4 E2B 的音频塔转文字（不回答问题）；
4. 文字插到输入框光标处，用户确认后再发送。

要让电脑开机自动拉起服务，在电脑设置 → 本地小模型里开启；不开启也可以手动
启动服务，只要服务实际就绪，麦克风就会出现。Sub-LAser 的 `state_service.py`
需要有 `/transcribe`（本仓库的 Sub-LAser 已补），其 Python 环境需要 `librosa`：

```powershell
F:\sub-LAser\Sub-LAser\.venv\Scripts\python.exe -m pip install librosa
```

没有连接电脑、没装本地小模型、或服务没就绪时，按钮直接隐藏。文字输入、
本机对话和云端大模型的任务执行都不依赖这个选装件。


## 构建

需要本机 Android SDK（`local.properties` 里的 `sdk.dir`）与 JDK 17+。

```powershell
cd F:\LAser\mobile\android
$env:JAVA_HOME = "E:\Android\AndroidStudio\jbr"
.\gradlew.bat assembleDebug
# 产物：app\build\outputs\apk\debug\app-debug.apk
```

首次构建会下载 Gradle 9.1（约 128MB）。wrapper 已指向腾讯云镜像；
海外网络可把 `gradle/wrapper/gradle-wrapper.properties` 的 `distributionUrl`
改回官方地址。Maven 仓库同理预置了阿里云镜像（`settings.gradle.kts`），官方源兜底。

正式分发用 `assembleRelease`，**务必自建 keystore 并长期保存**：
换签名后只能卸载重装（会丢登录态与本地数据）。

### 已验证的构建（2026-11-28）

- `com.laser.mobile` / versionName **0.3.0**（versionCode 3）；
- debug 包名 `com.laser.mobile.debug`，可与正式包并排安装；
- minSdk 29、targetSdk 36、compileSdk 37；
- 权限：INTERNET / CAMERA / RECORD_AUDIO / POST_NOTIFICATIONS / FOREGROUND_SERVICE(+SPECIAL_USE)；
- 应用名「LAser 远程」，5 档图标全部打进（mipmap 48~192）；
- **debug**：Android Debug 签名；**release**：自建 keystore（CN=LAser，`apksigner` V2 验证通过）；
- 分发包：`dist/laser-mobile-0.3.0-debug.apk`、`dist/laser-mobile-0.3.0.apk` + `SHA256SUMS.txt`。

> **签名密钥务必长期保存**：`laser-release.jks` + `keystore.properties`（密码在后者里）。
> 丢失后无法覆盖升级，只能卸载重装（丢登录态与本地数据）。

## 扫码配对

电脑设置页「生成配对链接」会同时显示**二维码**（服务端用 `qrcode` 库生成 SVG，
仅本机可生成）。手机点顶部「连接电脑」→ 中间卡片的「扫码配对」直接调相机；
扫到后自动填地址/配对码并连接。也可以把链接粘到「粘贴配对链接」栏。

登录页（退出登录后）也有「扫码配对」按钮，走同一个原生扫码桥。

## 用法

1. 安装 APK → 默认进入「本机对话」；
2. 点右上角「设置」填本机网关 / 模型 / Key，电脑关掉也能问答；
3. 点顶部「连接电脑」→ 扫码或填地址 → 连上后自动切到完整电脑界面；
4. 运行中可随时点顶部「本机对话」切回本机，电脑任务不受影响；再点「连接电脑」切回去；
5. 电脑上的 LAser 跑完一轮 → 锁屏通知；点通知回到结果；
6. 返回键：先关确认框 / 文档 / 设置 / 抽屉 / 全屏预览等浮层，再在本应用内后退；
   电脑页退到头会先回本机对话，再按一次才问是否退出。

## 手机端显示什么

- **本机对话**：纯文本聊天，网关直连，聊天记录保存在本机；
- **连接电脑**：聊天、发任务、停止、运行中排队、远程确认（允许 / 拒绝）、
  上传附件、查看产物、下载、会话切换/搜索/重命名/置顶/分支查看；
- 设置里只保留「用量」「远程（连接状态 / 退出登录）」「关于」；
- 电脑本机的管理项不在手机设置里显示：插件与 dsh 内核、本地小模型、修错、
  多智能体、技能开关、工作区、定时任务。

## 与桌面版的关系

- 同一份前端：移动布局由 `≤900px` 断点自动生效，桌面视觉零变化；
- 手机不跑工具：规划、数据、产物全在电脑；
- 任务完成通知：前台服务每 30 秒轮询 `/api/conversations`（带会话 Cookie），
  不依赖推送服务；断网/关机静默重试。

## 已知边界

- 本机对话只做纯文本问答；文件、工具、插件、定时任务仍然要用「连接电脑」；
- 本机 API Key 存在应用私有 SharedPreferences（明文，依赖 Android 应用沙箱）；
- 明文 HTTP 仅建议用于局域网（Tailscale 请用 `tailscale serve` 的 HTTPS）；
- 仅打包现代 WebView（minSdk 29）；Android 10 以下不装；
- **WebView 没有内置 PDF 阅读器**：PDF 产物请用顶栏「下载」后用系统应用打开；
- 前台服务常驻期间会有一条低优先级通知，可从通知里「停止监视」。
