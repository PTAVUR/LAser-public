# Tailscale 跨网络访问教程

> 适用：手机和电脑不在同一个 Wi-Fi，或者手机用流量、电脑连家里 Wi-Fi。
> 目标：不配置路由器端口映射，也能让手机安全地连回电脑上的 LAser。

---

## 1. Tailscale 是什么

Tailscale 是一个基于 WireGuard 的私有网络（tailnet）。装在电脑和手机上的设备，
会获得一个 `100.x.y.z` 的私有地址和一个 `*.ts.net` 域名。它们之间的流量是加密的，
优先点对点直连；直连不通时才会经过 Tailscale 的中继（DERP）。

对 LAser 来说，它解决的是：

- 手机和电脑不在同一个网络；
- 家庭宽带没有公网 IP，或不想在路由器上开端口；
- 需要一个浏览器/手机系统都信任的 HTTPS 证书。

它不能解决：

- 电脑关机、休眠、Tailscale 没启动时仍然访问；
- 完全离线（Tailscale 的协调服务需要网络）；
- 不安装 Tailscale 客户端的设备（这类设备走 LAN 模式）。

---

## 2. 安装

### Windows 电脑

1. 打开 <https://tailscale.com/download/windows>，下载安装。
2. 安装后登录（建议用同一账号）。
3. 任务栏出现 Tailscale 图标，状态为 **Connected**。

### Android 手机

1. 在应用商店安装 **Tailscale**。
2. 用**同一个账号**登录。
3. 打开开关，确认状态为 Connected。

> 手机和电脑必须在同一个 tailnet（同一账号，或被邀请到同一 tailnet）。

---

## 3. 在管理台开启 MagicDNS 和 HTTPS

这一步只做一次，但不做的话 `tailscale serve` 拿不到受信证书。

1. 打开 <https://login.tailscale.com/admin/dns>。
2. 开启 **MagicDNS**。
3. 找到 **HTTPS Certificates**，点 **Enable HTTPS**。
4. 确认提示。注意：证书会进入公开的 Certificate Transparency 日志，
   **机器名会公开**；不要把敏感信息写进机器名。

---

## 4. 确认机器名

在电脑上执行：

```powershell
tailscale status
```

输出里会有类似：

```text
100.101.102.103   laser-pc   you@example.com   windows   -
```

也可以直接看 MagicDNS 名字：

```powershell
tailscale status --json
```

其中的 `Self.DNSName` 就是 `laser-pc.tailxxxx.ts.net`。LAser 会自动读取，
一般不需要手抄。

---

## 5. 让 LAser 自动配置 Serve

推荐用程序自动配置：

1. 打开 LAser → 设置 → 远程。
2. 点「检测 Tailscale」。
3. 确认显示：已安装、已登录、MagicDNS 机器名。
4. 点「启用 Tailscale 访问」。
5. 程序会执行类似下面的命令，并把 Tailscale 主机名填进配对链接：

```powershell
tailscale serve --bg --yes --https=443 http://127.0.0.1:<内部HTTP端口>
```

> `<内部HTTP端口>` 是 LAser 内部 HTTP 后端的端口，**不是** LAN 的 8443。
> 自动配置时程序自己知道当前值；手动排查可用 `tailscale serve status` 查看 target，
> 不要手填 LAN 端口。

如果 443 已被其他 Serve 配置占用，程序会改用 9443、9444…，并且不会重置你已有的
Tailscale Serve 配置。程序记录的是外部 HTTPS 端口 + 内部 target；重启后再次点启用，
会通过 `tailscale serve status --json` 精确找回原映射，不会把别人同端口的路径一起关掉。
非 443 端口生成的配对链接会自动带上实际端口（例如 `https://pc.tailxxxx.ts.net:9443`）。

### 手动排查（可选）

只有自动配置失败时才需要手动执行。先看当前配置：

```powershell
tailscale serve status
```

再按 LAser 设置页显示的内部端口启动：

```powershell
tailscale serve --bg --yes --https=443 http://127.0.0.1:<内部HTTP端口>
```

查看结果：

```powershell
tailscale serve status
```

应该能看到 `https://<机器名>.<tailnet>.ts.net` 指向本机端口。

---

## 6. 手机连接

### 用 LAser Android App

1. 电脑设置 → 远程 → 生成 Tailscale 配对链接/二维码。
2. 手机 App → 连接电脑 → 扫码或粘贴链接。
3. App 会同时保存 LAN 和 Tailscale 两个地址；网络变化时自动切换并保留会话。
4. 首次用 LAN 时，在连接卡片里点「安装 LAN 证书」并按系统提示安装一次；Tailscale 不需要。
   如果只打算用 Tailscale，可以不安装 LAN 证书。

### 用手机浏览器

1. 手机也安装并登录 Tailscale（或在能访问 tailnet 的设备上）。
2. 打开电脑生成的 Tailscale 配对链接。
3. 输入配对码，进入主界面。
4. 浏览器第一次从 LAN 切到 Tailscale 需要登录一次；之后 30 天免登。
   想完全无缝，使用「Tailscale 优先」模式。

---

## 7. 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `tailscale: command not found` | 没安装或 PATH 未刷新 | 重新安装/重启终端；LAser 也会查默认安装目录 |
| `Tailscale 还没登录` | 客户端未登录 | 打开 Tailscale 登录，确认 Connected |
| `HTTPS 未开启` / 证书申请失败 | 管理台没开 HTTPS Certificates | 按第 3 节开启后重试 |
| `MagicDNS 不解析` | 管理台或本机 DNS 没开 | 开启 MagicDNS；Windows 可 `ipconfig /flushdns` |
| `tailscale serve` 没有输出/失败 | 端口被占用、权限不足 | 换 9443+；确认不是用管理员以外的受限账户 |
| 手机能 ping 通但打不开 | ACL 拦截、HTTPS 没开 | 检查 tailnet ACL 和 HTTPS 证书 |
| 连接很慢 | 走了 DERP 中继 | `tailscale ping <电脑名>` 看是否 direct；检查 NAT/UDP |
| LAser 返回 403 | 远程 HTTPS 强制、未登录、写入未开启 | 用 HTTPS 链接；重新登录；电脑端开临时写入 |
| LAser 返回 401 | 配对码错误/过期 | 电脑端重新生成配对码 |
| 机器名不想公开 | 证书会进 CT 日志 | 改机器名，或改用 LAN 模式 |

---

## 8. 安全建议

- 只在可信设备上登录 Tailscale；开启 MFA。
- 用 Tailscale ACL 限制哪些设备能访问电脑的 LAser 端口。
- 不需要公网访问时，**不要开 Funnel**。Funnel 会把服务暴露到整个互联网。
- 电脑上的 Tailscale 建议关闭密钥过期（或定期重新认证），否则长期离线后要重新登录。
- LAser 仍然有自己的配对码和远程权限；Tailscale 只解决“网络可达 + 传输加密”。
- 远程写入默认关闭；需要上传/删除/装插件时，在电脑上开 30 分钟临时写入。
- 定期看 `workspace/remote-audit.jsonl`，确认没有异常来源。

---

## 9. 关闭 / 重置

查看当前配置：

```powershell
tailscale serve status
```

关闭某一条 Serve（把端口和目标换成你自己的）：

```powershell
tailscale serve --https=443 http://127.0.0.1:<内部HTTP端口> off
```

如果你确定没有其他 Serve 服务，才使用：

```powershell
tailscale serve reset
```

> `serve reset` 会清空**所有** Serve 配置；LAser 不会自动替你执行它。

退出 Tailscale：

```powershell
tailscale down
```

重新连接：

```powershell
tailscale up
```

---

## 10. 和 LAser 双模式的关系

- **LAN 模式**：不依赖 Tailscale，同一 Wi-Fi 下直接连；程序自动生成本机 HTTPS 证书。
- **Tailscale 模式**：跨网络；证书由 Tailscale 提供，不需要本地 CA。
- **自动切换**：App 优先 LAN，失败切 Tailscale，并保留会话/自动重登。
- **Tailscale 优先**：始终使用同一个 Tailscale 地址，没有 origin 切换，是浏览器端最无缝的方式。

更完整的远程安全模型见 [`REMOTE.md`](REMOTE.md)。
