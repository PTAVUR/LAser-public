package com.laser.mobile;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.DownloadManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.content.res.Configuration;
import android.graphics.Insets;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
import android.webkit.JavascriptInterface;
import android.webkit.SslErrorHandler;
import android.webkit.ValueCallback;
import android.webkit.WebBackForwardList;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.net.HttpURLConnection;
import java.net.URL;

import javax.net.ssl.HttpsURLConnection;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.UUID;

import com.google.zxing.integration.android.IntentIntegrator;
import com.google.zxing.integration.android.IntentResult;

import org.json.JSONObject;

/**
 * LAser 手机壳（M3 · 2026-11-27）。
 *
 * 两个入口始终在顶上：
 *   - 本机对话：手机直接连网关，电脑 APP 关掉也能问答；
 *   - 连接电脑：WebView 打开电脑上的完整 LAser，任务仍然在电脑上跑。
 *
 * 两个 WebView 都常驻，切换只是显示/隐藏：从电脑切到本机对话不会断开电脑，
 * 电脑上的任务和通知继续；切回去页面也还在。
 *
 * 首次启动不再强制填电脑地址。没连接时点「连接电脑」才在屏幕中间弹出
 * 配对卡片（扫码 / 粘链接 / 手填地址）。
 */
public class MainActivity extends Activity {

    private static final int REQ_FILE = 1001;
    private static final int REQ_NOTIFY = 1002;
    private static final int REQ_MIC = 1003;
    private static final String PREFS = "laser";
    private static final String K_SERVER = "server";
    private static final String K_LAN = "lan_url";
    private static final String K_TS = "ts_url";
    private static final String K_MODE = "remote_mode";
    private static final String K_CA = "lan_ca_fingerprint";
    private static final String K_LEAF = "lan_leaf_fingerprint";
    private static final long REMOTE_TIMEOUT_MS = 12_000;
    private static final long SWITCH_COOLDOWN_MS = 15_000;
    static final String EXTRA_CONVERSATION = "laser_conv";

    // 模型同步：电脑页面加载完后拉一次 /api/mobile/api，交给 LaserLocalSave 桥。
    // 本机改过模型（dirty）时把本机的推回电脑，否则采用电脑的。
    private static final String SYNC_MODEL_JS =
            "(function(){try{fetch('/api/mobile/api',{credentials:'same-origin'})"
            + ".then(function(r){return r.json();})"
            + ".then(function(d){if(d&&window.LaserLocalSave){"
            + "if(d.model&&LaserLocalSave.syncModel)LaserLocalSave.syncModel(d.model);"
            + "if(d.base_url&&LaserLocalSave.syncBase)LaserLocalSave.syncBase(d.base_url);"
            + "}}).catch(function(){});}catch(e){}})();";

    // 个性化提示词同步：电脑端开关开着才采用；手机关掉同步时 syncPrompt 会自己忽略。
    // 单独一个请求，避免把 /api/mobile/api 的职责（模型/网关/Key）搅在一起。
    private static final String SYNC_PROMPT_JS =
            "(function(){try{fetch('/api/mobile/prompt',{credentials:'same-origin'})"
            + ".then(function(r){return r.json();})"
            + ".then(function(d){if(d&&window.LaserLocalSave&&LaserLocalSave.syncPrompt){"
            + "LaserLocalSave.syncPrompt(d.prompt||'', d.sync!==false);"
            + "}}).catch(function(){});}catch(e){}})();";

    // 页面每次加载完把双地址同步给 Java：LAN/Tailscale 都可能被电脑端
    // 重新生成（端口/IP/机器名变化），手机不能一直用旧地址。
    private static final String SYNC_ENDPOINTS_JS =
            "(function(){try{fetch('/api/remote/status',{credentials:'same-origin'})"
            + ".then(function(r){return r.json();})"
            + ".then(function(d){if(d&&window.LaserEndpoints&&LaserEndpoints.save){"
            + "LaserEndpoints.save(d.lan_url||'', d.tailscale_url||'', d.mode||'auto');"
            + "}}).catch(function(){});}catch(e){}})();";

    private FrameLayout root;
    private FrameLayout content;
    private TextView pillPc, pillLocal;
    private boolean dark;
    private int cBg, cBgApp, cBgSubtle, cInk, cInk2, cInk3, cInk4;
    private int cLine1, cLine2, cBrand, cBrand50, cBrand200;
    private int cBadInk;

    private WebView remoteWeb;
    private WebView localWeb;
    private LocalChatBridge localChatBridge;
    private RemoteVoice remoteVoice;

    private FrameLayout connectOverlay;
    private EditText connUrl, connPaste, connToken;
    private TextView connMsg;
    private Button connGo, connScan, connCancel;

    private ValueCallback<Uri[]> fileCallback;
    private volatile String baseUrl = "";
    private String pairToken = "";
    private volatile String pairCaFp = "";
    private volatile String pairLeafFp = "";
    private volatile String lanUrl = "";
    private volatile String tsUrl = "";
    private volatile String remoteMode = "auto";
    private boolean switching = false;
    private volatile boolean probeScheduled = false;
    private volatile boolean destroyed = false;
    private volatile boolean probePinMismatch = false;
    private String pendingConvId = "";
    private long lastSwitchAt = 0L;
    private ConnectivityManager.NetworkCallback networkCallback;
    private String lastRemoteError = "";
    private volatile String remotePageUrl = "";
    /** 只注入主框架的桥 token；预览 iframe 拿不到，也就无法调用敏感 Java 桥。 */
    private String bridgeToken = "";

    private boolean pcTab = false;
    private boolean remoteReady = false;
    private boolean connecting = false;
    private boolean overlayShown = false;
    private boolean loadedOnce = false;
    private boolean scanForConnect = false;

    private Handler uiHandler;
    private Runnable remoteTimeout;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        uiHandler = new Handler(Looper.getMainLooper());
        if ((getApplicationInfo().flags & ApplicationInfo.FLAG_DEBUGGABLE) != 0) {
            WebView.setWebContentsDebuggingEnabled(true);
        }
        initPalette();

        SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
        lanUrl = sp.getString(K_LAN, "");
        tsUrl = sp.getString(K_TS, "");
        if (!lanUrl.startsWith("https://")) lanUrl = "";
        if (!tsUrl.startsWith("https://")) tsUrl = "";
        remoteMode = sp.getString(K_MODE, "auto");
        pairCaFp = sp.getString(K_CA, "");
        pairLeafFp = sp.getString(K_LEAF, "");
        String saved = sp.getString(K_SERVER, "");
        if (!saved.startsWith("https://")) saved = "";   // 旧 http 链接不再使用
        if ("lan".equals(remoteMode) && !lanUrl.isEmpty()) {
            baseUrl = lanUrl;
        } else if ("tailscale".equals(remoteMode) && !tsUrl.isEmpty()) {
            baseUrl = tsUrl;
        } else {
            baseUrl = !saved.isEmpty() ? saved : (!lanUrl.isEmpty() ? lanUrl : tsUrl);
        }
        pairToken = TokenStore.load(this);
        registerNetworkCallback();

        root = new FrameLayout(this);
        setContentView(root);
        applyInsets();
        buildShell();
        showLocalTab();
        handleIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIntent(intent);
    }

    /** 点“任务结束/待确认”通知时带着会话编号进来，连上电脑后直接打开那条。 */
    private void handleIntent(Intent intent) {
        if (intent == null) return;
        String cid = intent.getStringExtra(EXTRA_CONVERSATION);
        if (cid == null || cid.isEmpty()) return;
        pendingConvId = cid;
        if (baseUrl.isEmpty() || connecting) return;
        final String next = "/?c=" + Uri.encode(cid);
        final String current = baseUrl;
        Runnable open = () -> {
            if (remoteReady) {
                beginConnectTo(current, next);
            } else if (!switching) {
                beginConnectTo(current, next);
            }
        };
        if (current.equals(lanUrl) && !pairCaFp.isEmpty()) {
            // 证书探测要摸网络/TLS，绝不能在主线程做（Android 会直接抛
            // NetworkOnMainThreadException）。探完回主线程再继续打开会话。
            probeReachableAsync(current, 2500, pairCaFp, (reachable, mismatch) -> {
                if (mismatch) {
                    remoteFailed("LAN 证书指纹与配对链接不一致，请重新配对");
                    return;
                }
                open.run();
            });
        } else {
            open.run();
        }
    }

    // ── 顶部：两个胶囊 ─────────────────────────────────────────

    /** 原生顶栏跟 web/index.html 的 --ds-* 令牌保持同一套明暗色。 */
    private void initPalette() {
        dark = (getResources().getConfiguration().uiMode & Configuration.UI_MODE_NIGHT_MASK)
                == Configuration.UI_MODE_NIGHT_YES;
        if (dark) {
            cBg = 0xFF17181A; cBgApp = 0xFF101113; cBgSubtle = 0xFF1C1E21;
            cInk = 0xFFE8EAED; cInk2 = 0xFFA8ADB4; cInk3 = 0xFF83888F; cInk4 = 0xFF5E6369;
            cLine1 = 0x14FFFFFF; cLine2 = 0x1FFFFFFF;
            cBrand = 0xFF5B8CF0; cBrand50 = 0xFF1B2536;
            cBrand200 = 0xFF2A3E5E;
            cBadInk = 0xFFFCA5A5;
        } else {
            cBg = 0xFFFFFFFF; cBgApp = 0xFFF5F6F7; cBgSubtle = 0xFFF9FAFB;
            cInk = 0xFF0F1115; cInk2 = 0xFF61666B; cInk3 = 0xFF81858C; cInk4 = 0xFFADB2B8;
            cLine1 = 0x0F000000; cLine2 = 0x1A000000;
            cBrand = 0xFF4176E6; cBrand50 = 0xFFEDF3FE;
            cBrand200 = 0xFFD3E2FF;
            cBadInk = 0xFFB4362A;
        }
    }

    private void buildShell() {
        LinearLayout shell = new LinearLayout(this);
        shell.setOrientation(LinearLayout.VERTICAL);
        shell.setBackgroundColor(cBgApp);

        LinearLayout header = new LinearLayout(this);
        header.setOrientation(LinearLayout.VERTICAL);
        header.setBackgroundColor(cBg);
        header.setElevation(dp(2));

        FrameLayout row = new FrameLayout(this);
        row.setLayoutParams(new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(50)));
        header.addView(row);

        LinearLayout pills = new LinearLayout(this);
        pills.setOrientation(LinearLayout.HORIZONTAL);
        pills.setGravity(Gravity.CENTER);
        FrameLayout.LayoutParams pillsLp = new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER);
        row.addView(pills, pillsLp);

        pillPc = makePill("连接电脑");
        LinearLayout.LayoutParams p1 = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        p1.leftMargin = dp(4);
        p1.rightMargin = dp(4);
        pills.addView(pillPc, p1);
        pillPc.setOnClickListener(v -> onPcPill());

        pillLocal = makePill("本机对话");
        LinearLayout.LayoutParams p2 = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        p2.leftMargin = dp(4);
        p2.rightMargin = dp(4);
        pills.addView(pillLocal, p2);
        pillLocal.setOnClickListener(v -> {
            if (overlayShown) cancelConnect();
            else showLocalTab();
        });

        View divider = new View(this);
        divider.setBackgroundColor(cLine1);
        header.addView(divider, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(1)));

        shell.addView(header, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        content = new FrameLayout(this);
        content.setBackgroundColor(cBgApp);
        shell.addView(content, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f));

        root.addView(shell, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        updatePills();
    }

    private TextView makePill(String text) {
        TextView v = new TextView(this);
        v.setText(text);
        v.setTextSize(13f);
        v.setTypeface(Typeface.DEFAULT);
        v.setGravity(Gravity.CENTER);
        v.setPadding(dp(16), dp(8), dp(16), dp(8));
        v.setClickable(true);
        return v;
    }

    private void stylePill(TextView v, boolean active) {
        GradientDrawable bg = new GradientDrawable();
        bg.setCornerRadius(dp(18));
        bg.setColor(active ? cBrand50 : cBg);
        bg.setStroke(dp(1), active ? cBrand200 : cLine2);
        v.setBackground(bg);
        v.setTextColor(active ? cBrand : cInk2);
    }

    private void updatePills() {
        if (pillPc == null || pillLocal == null) return;
        boolean pcActive = pcTab || overlayShown;
        stylePill(pillPc, pcActive);
        stylePill(pillLocal, !pcActive);
    }

    // ── 本机对话页 ─────────────────────────────────────────────

    private void ensureLocalWeb() {
        if (localWeb != null) return;
        WebView w = new WebView(this);
        WebSettings s = w.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setUseWideViewPort(true);
        s.setLoadWithOverviewMode(true);
        s.setSupportZoom(false);
        s.setAllowFileAccess(true);
        s.setAllowContentAccess(false);
        s.setAllowFileAccessFromFileURLs(false);
        s.setAllowUniversalAccessFromFileURLs(false);
        w.setBackgroundColor(0xFFF6F7FB);
        w.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                if (url != null && url.startsWith("file:///android_asset/")) return false;
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                } catch (Exception ignored) { }
                return true;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                if (view != localWeb) return;
                view.evaluateJavascript(
                        "(function(){try{document.body.style.paddingTop='0px';}catch(e){}})();",
                        null);
            }
        });

        localWeb = w;
        localChatBridge = new LocalChatBridge(this, w);
        w.addJavascriptInterface(localChatBridge, "LaserLocal");
        content.addView(w, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        w.loadUrl("file:///android_asset/local_chat.html");
    }

    private void showLocalTab() {
        pcTab = false;
        hideConnectOverlay();
        if (remoteVoice != null) remoteVoice.cancelNow();
        if (remoteWeb != null) {
            remoteWeb.evaluateJavascript(
                    "if(window._laserVoiceReset){window._laserVoiceReset();}", null);
        }
        ensureLocalWeb();
        if (localWeb != null) localWeb.setVisibility(View.VISIBLE);
        if (remoteWeb != null) remoteWeb.setVisibility(View.GONE);
        updatePills();
    }

    private void openLocalSettings() {
        ensureLocalWeb();
        showLocalTab();
        if (localWeb == null) return;
        localWeb.evaluateJavascript(
                "(window._openSettings && window._openSettings())", null);
    }

    void refreshLocalConfigUi() {
        runOnUiThread(() -> {
            if (localWeb == null) return;
            localWeb.evaluateJavascript(
                    "(window._refreshConfig && window._refreshConfig())", null);
        });
    }

    void onLocalConfigSaved() {
        runOnUiThread(() -> {
            if (remoteReady && remoteWeb != null && LocalApi.isModelDirty(this)) {
                pushModelToPc(LocalApi.model(this));
            }
            if (remoteReady && remoteWeb != null && LocalApi.isPromptDirty(this)) {
                pushPromptToPc(LocalApi.customPrompt(this));
            }
        });
    }

    // ── 连接电脑 ───────────────────────────────────────────────

    private void onPcPill() {
        android.util.Log.i("LAserUI", "onPcPill connecting=" + connecting
                + " ready=" + remoteReady + " overlay=" + overlayShown
                + " base=" + baseUrl + " page=" + pagePathOf(remotePageUrl));
        if (connecting) {
            if (!overlayShown) showConnectOverlay("正在连接电脑…");
            return;
        }
        if (remoteReady && remoteWeb != null) {
            showPcTab();
            return;
        }
        // 先把本机设置弹层关掉，避免两个浮层叠在一起。
        if (localWeb != null) {
            localWeb.evaluateJavascript(
                    "(window._localBack && window._localBack())", null);
        }
        showConnectOverlay(lastRemoteError);
    }

    private void showPcTab() {
        android.util.Log.i("LAserUI", "showPcTab ready=" + remoteReady
                + " page=" + pagePathOf(remotePageUrl));
        if (!remoteReady || remoteWeb == null) {
            onPcPill();
            return;
        }
        String page = remotePageUrl == null ? "" : remotePageUrl.trim();
        if (page.isEmpty() || page.startsWith("about:")) {
            // 页面还是空白却把 remoteReady 置了 true：回到连接遮罩，
            // 不要给用户一个看不到任何东西的空白 WebView。
            remoteReady = false;
            onPcPill();
            return;
        }
        pcTab = true;
        hideConnectOverlay();
        if (localWeb != null) localWeb.setVisibility(View.GONE);
        remoteWeb.setVisibility(View.VISIBLE);
        updatePills();
    }

    private void verifyRemotePage(WebView view, String url, int retries) {
        view.evaluateJavascript(
                "(function(){try{var b=document.body;"
                        + "return b?String((b.innerText||'').trim().length):-1;}"
                        + "catch(e){return -1;}})();",
                value -> {
                    if (destroyed || view != remoteWeb) return;
                    int len;
                    try {
                        len = Integer.parseInt(String.valueOf(value).replace("\"", ""));
                    } catch (Exception e) {
                        len = -1;
                    }
                    android.util.Log.i("LAserUI", "verifyRemotePage len=" + len
                            + " retries=" + retries + " url=" + url);
                    if (len <= 0 && retries > 0) {
                        uiHandler.postDelayed(
                                () -> verifyRemotePage(view, url, retries - 1), 600);
                        return;
                    }
                    if (len <= 0) {
                        connecting = false;
                        remoteReady = false;
                        remoteFailed("电脑页面是空白的，请重新连接或重新配对");
                        return;
                    }
                    connecting = false;
                    remoteReady = true;
                    lastRemoteError = "";
                    hideConnectOverlay();
                    showPcTab();
                    startNotifyServiceOnce();
                });
    }

    private void ensureRemoteWeb() {
        if (remoteWeb != null) return;
        WebView w = new WebView(this);
        bridgeToken = newBridgeToken();
        WebSettings s = w.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setUseWideViewPort(true);
        s.setLoadWithOverviewMode(true);
        s.setSupportZoom(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(w, false);

        w.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                if (sameOrigin(url, baseUrl)) return false;
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                } catch (Exception ignored) { }
                return true;
            }

            @Override
            public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
                super.onPageStarted(view, url, favicon);
                if (view == remoteWeb) {
                    remotePageUrl = url == null ? "" : url;
                    remoteReady = false;
                }
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                if (view != remoteWeb) return;
                remotePageUrl = url == null ? "" : url;
                cancelRemoteTimeout();
                boolean trusted = sameOrigin(remotePageUrl, baseUrl);
                android.util.Log.i("LAserUI", "onPageFinished url=" + pagePathOf(remotePageUrl)
                        + " trusted=" + trusted + " base=" + baseUrl
                        + " connecting=" + connecting);
                if (trusted) injectBridgeWrappers(view);
                view.evaluateJavascript(
                        "(function(){try{document.body.style.paddingTop='0px';}catch(e){}})();",
                        null);
                if (!trusted) {
                    // 非同源页面不注入桥、不标记“已连接”；否则 token wrapper
                    // 会被装到外部页面上，等于把桥交出去。
                    remoteReady = false;
                    stopNotifyService();
                    if (connecting) remoteFailed("电脑页面跳到了非同源地址");
                    return;
                }
                String pagePath = Uri.parse(url == null ? "" : url).getPath();
                if ("/login".equals(pagePath)) {
                    // 登录页只是过程页，不能当成“已连接”。**不要隐藏连接遮罩**：
                    // 登录页本身可能是空白的（token 失效/脚本没跑起来），把遮罩藏掉
                    // 用户就只能看到一块白屏。保持遮罩可见，登录成功跳到 / 后
                    // verifyRemotePage 再收起；失败时用户还能重新填配对码。
                    switching = false;
                    connecting = false;
                    remoteReady = false;
                    setConnBusy(false);
                    if (!overlayShown) {
                        showConnectOverlay(lastRemoteError);
                    }
                    stopNotifyService();
                    loadedOnce = false;
                    return;
                }

                switching = false;
                // onPageFinished 不等于“页面上真的有东西”：证书错误页、空响应、
                // 登录跳转失败都可能是同源空白页。必须等页面出现非空正文才标记已连接，
                // 否则用户点“连接电脑”只会看到一块空白 WebView。
                verifyRemotePage(view, url, 2);
                // 页面加载完就同步模型；登录页会失败，登录后再来一次。
                // 非本机页面不注入：否则 token wrapper 会被装到外部页面上。
                if (trusted) {
                    view.evaluateJavascript(SYNC_MODEL_JS, null);
                    view.evaluateJavascript(SYNC_PROMPT_JS, null);
                    view.evaluateJavascript(SYNC_ENDPOINTS_JS, null);
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request,
                                        WebResourceError error) {
                super.onReceivedError(view, request, error);
                if (view != remoteWeb || request == null || !request.isForMainFrame()) return;
                String why = error == null ? "" : String.valueOf(error.getDescription());
                remoteFailed("电脑没有响应" + (why.isEmpty() ? "" : "：" + why));
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request,
                                            WebResourceResponse response) {
                super.onReceivedHttpError(view, request, response);
                if (view != remoteWeb || request == null || !request.isForMainFrame()) return;
                int code = response == null ? 0 : response.getStatusCode();
                if (code >= 500) remoteFailed("电脑返回 HTTP " + code);
            }

            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                if (view != remoteWeb) {
                    if (handler != null) handler.cancel();
                    return;
                }
                // 只处理主框架（/ 或 /login）的证书错误；图片等子资源证书错误
                // 不能把整页切走。
                String eu = error == null ? "" : String.valueOf(error.getUrl());
                if (!eu.isEmpty()) {
                    String ep = Uri.parse(eu).getPath();
                    if (!"/".equals(ep) && !"/login".equals(ep)) {
                        if (handler != null) handler.cancel();
                        return;
                    }
                    if (!sameOrigin(eu, baseUrl)) {
                        if (handler != null) handler.cancel();
                        return;
                    }
                }
                if (!sameOrigin(remotePageUrl, baseUrl)) {
                    if (handler != null) handler.cancel();
                    return;
                }
                // CA 没装进系统时，只对“不受信任”错误放行配对时 pin 的 leaf；
                // 域名不符/过期/其它错误仍然拒绝。
                if (handler != null && error != null
                        && error.getPrimaryError() == SslError.SSL_UNTRUSTED
                        && leafMatchesPin(error, pairLeafFp)) {
                    handler.proceed();
                    return;
                }
                if (handler != null) handler.cancel();
                // LAN 证书还没安装时，如果已经保存了 Tailscale 地址且没有
                // 固定在 LAN，直接切过去；不要因为 TCP 还通就卡在证书错误页。
                if (baseUrl.equals(lanUrl) && !tsUrl.isEmpty()
                        && !"lan".equals(remoteMode) && !switching) {
                    switching = true;
                    lastSwitchAt = System.currentTimeMillis();
                    beginConnectTo(tsUrl, "/");
                    return;
                }
                remoteFailed("HTTPS 证书校验失败，不能安全连接这台电脑");
            }
        });

        w.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb,
                                             FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = cb;
                try {
                    Intent i = new Intent(Intent.ACTION_GET_CONTENT);
                    i.addCategory(Intent.CATEGORY_OPENABLE);
                    i.setType("*/*");
                    i.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                    startActivityForResult(Intent.createChooser(i, "选择文件"), REQ_FILE);
                    return true;
                } catch (Exception e) {
                    fileCallback = null;
                    return false;
                }
            }
        });

        w.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String contentDisposition,
                                        String mimeType, long contentLength) {
                try {
                    DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                    if (sameOrigin(url, baseUrl)) {
                        String cookie = CookieManager.getInstance().getCookie(url);
                        if (cookie != null && !cookie.isEmpty()) {
                            req.addRequestHeader("Cookie", cookie);
                        }
                    }
                    String name = android.webkit.URLUtil.guessFileName(url, contentDisposition, mimeType);
                    req.setTitle(name);
                    req.setNotificationVisibility(
                            DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                    req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
                    DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                    dm.enqueue(req);
                    Toast.makeText(MainActivity.this, "开始下载：" + name, Toast.LENGTH_SHORT).show();
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "下载失败：" + e.getMessage(), Toast.LENGTH_LONG).show();
                }
            }
        });

        // 登录页扫码（电脑页面里的 LaserScan 桥）。
        w.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public void scan() {
                // 只用于页面加载时的能力探测；真正调用必须走带 token 的包装。
            }

            @JavascriptInterface
            public void scanWithToken(String token) {
                if (!bridgeTokenOk(token)) return;
                runOnUiThread(() -> startScan(false));
            }
        }, "LaserScan");

        // 电脑页保存手机 API 时，本机留一份；syncModel 负责模型双向同步。
        // 这个桥**只写不读**，且只接受同源页面，完整 Key 不会从手机回传网页。
        w.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public void saveApiWithToken(String base, String model, String key, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                if (base == null || base.trim().isEmpty()
                        || model == null || model.trim().isEmpty()) return;
                String err = LocalApi.saveFromPc(MainActivity.this, base, model,
                        key == null ? "" : key);
                if (err.isEmpty()) refreshLocalConfigUi();
            }

            @JavascriptInterface
            public void syncModelWithToken(String model, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                if (model == null || model.trim().isEmpty()) return;
                if (LocalApi.isModelDirty(MainActivity.this)) {
                    pushModelToPc(LocalApi.model(MainActivity.this));
                } else {
                    LocalApi.setModelFromPc(MainActivity.this, model);
                    refreshLocalConfigUi();
                }
            }

            @JavascriptInterface
            public void syncBaseWithToken(String base, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                LocalApi.setBaseIfEmpty(MainActivity.this, base);
                refreshLocalConfigUi();
            }

            @JavascriptInterface
            public void syncPromptWithToken(String prompt, boolean sync, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                // 电脑端关同步：手机保留自己的提示词，不覆盖。
                if (!sync) return;
                // 手机端自己关同步：尊重本机选择。
                if (!LocalApi.promptSync(MainActivity.this)) return;
                if (LocalApi.isPromptDirty(MainActivity.this)) {
                    pushPromptToPc(LocalApi.customPrompt(MainActivity.this));
                } else {
                    LocalApi.setPromptFromPc(MainActivity.this, prompt, true);
                    refreshLocalConfigUi();
                }
            }

            @JavascriptInterface
            public void savePromptFromPcWithToken(String prompt, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                // 电脑端明确保存且同步开关是开的：以电脑这份为准（包括把手机端
                // 之前因电脑关同步而落下的 prompt_sync=false 重新打开）。
                LocalApi.setPromptFromPc(MainActivity.this, prompt, true);
                refreshLocalConfigUi();
            }

            @JavascriptInterface
            public void setPromptSyncWithToken(boolean sync, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                LocalApi.setPromptSyncFromPc(MainActivity.this, sync);
                refreshLocalConfigUi();
            }

            @JavascriptInterface
            public void promptPushedWithToken(String prompt, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                if (prompt != null && prompt.trim().equals(LocalApi.customPrompt(MainActivity.this))) {
                    LocalApi.clearPromptDirty(MainActivity.this);
                }
            }

            @JavascriptInterface
            public void modelPushedWithToken(String model, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                if (model != null && model.equals(LocalApi.model(MainActivity.this))) {
                    LocalApi.clearModelDirty(MainActivity.this);
                }
            }

            @JavascriptInterface
            public void clearPairingWithToken(String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                runOnUiThread(() -> {
                    stopNotifyService();
                    cancelRemoteTimeout();
                    TokenStore.clear(MainActivity.this);
                    pairToken = "";
                    pairCaFp = "";
                    pairLeafFp = "";
                    baseUrl = "";
                    lanUrl = "";
                    tsUrl = "";
                    remoteMode = "auto";
                    remotePageUrl = "";
                    pendingConvId = "";
                    connecting = false;
                    switching = false;
                    remoteReady = false;
                    pcTab = false;
                    loadedOnce = false;
                    if (connUrl != null) connUrl.setText("");
                    if (connPaste != null) connPaste.setText("");
                    if (connToken != null) connToken.setText("");
                    getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                            .remove(K_SERVER)
                            .remove(K_LAN)
                            .remove(K_TS)
                            .remove(K_CA)
                            .remove(K_LEAF)
                            .commit();
                    if (remoteWeb != null) {
                        try {
                            remoteWeb.clearHistory();
                            remoteWeb.loadUrl("about:blank");
                        } catch (Exception ignored) { }
                    }
                    showLocalTab();
                });
            }
        }, "LaserLocalSave");

        // 电脑页面把当前 LAN/Tailscale 地址同步给壳；只接受主框架 token。
        w.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public void saveWithToken(String lan, String tailscale, String mode, String token) {
                if (!bridgeTokenOk(token) || !remoteSameOrigin()) return;
                runOnUiThread(() -> saveEndpoints(lan, tailscale, mode));
            }
        }, "LaserEndpoints");

        remoteWeb = w;
        remoteVoice = new RemoteVoice(this, w);
        remoteVoice.setBridgeToken(bridgeToken);
        w.addJavascriptInterface(remoteVoice, "LaserVoice");
        content.addView(w, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        w.setVisibility(View.GONE);
        if (connectOverlay != null) connectOverlay.bringToFront();
    }

    private static String pagePathOf(String url) {
        try {
            String path = Uri.parse(url == null ? "" : url).getPath();
            return path == null ? "" : path;
        } catch (Exception e) {
            return "";
        }
    }

    private boolean remoteSameOrigin() {
        return !baseUrl.isEmpty() && sameOrigin(remotePageUrl, baseUrl);
    }

    private void saveEndpoints(String lan, String tailscale, String mode) {
        String l = normalizeUrl(lan);
        String t = normalizeUrl(tailscale);
        // 状态接口成功返回时，空值代表服务端明确没有启用该路径；
        // 清掉旧地址，避免自动切换继续尝试已关闭的 Tailscale/LAN。
        lanUrl = l;
        tsUrl = t;
        if (mode != null && (mode.equals("auto") || mode.equals("lan")
                || mode.equals("tailscale"))) {
            remoteMode = mode;
        }
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putString(K_LAN, lanUrl)
                .putString(K_TS, tsUrl)
                .putString(K_MODE, remoteMode)
                .apply();
        // 电脑端刚改了模式/地址：立即受控探测一次，不要等下一次网络事件。
        if (!baseUrl.isEmpty()) scheduleProbe(600);
    }

    private static String normalizeUrl(String raw) {
        String u = raw == null ? "" : raw.trim();
        while (u.endsWith("/")) u = u.substring(0, u.length() - 1);
        if (u.isEmpty()) return "";
        if (!u.startsWith("https://")) return "";
        return u;
    }

    private void registerNetworkCallback() {
        try {
            ConnectivityManager cm = (ConnectivityManager)
                    getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm == null) return;
            networkCallback = new ConnectivityManager.NetworkCallback() {
                @Override public void onAvailable(Network network) {
                    scheduleProbe(900);
                }
                @Override public void onLost(Network network) {
                    scheduleProbe(900);
                }
            };
            cm.registerDefaultNetworkCallback(networkCallback);
        } catch (Exception ignored) { }
    }

    private void unregisterNetworkCallback() {
        if (networkCallback == null) return;
        try {
            ConnectivityManager cm = (ConnectivityManager)
                    getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null) cm.unregisterNetworkCallback(networkCallback);
        } catch (Exception ignored) { }
        networkCallback = null;
    }

    private void scheduleProbe(long delayMs) {
        if (destroyed || uiHandler == null || probeScheduled) return;
        probeScheduled = true;
        uiHandler.postDelayed(() -> {
            probeScheduled = false;
            if (!destroyed) probeAndSwitch(false);
        }, Math.max(100, delayMs));
    }

    /** 当前地址不通就试另一条；网络变化/页面报错都会调用。 */
    private void probeAndSwitch(boolean force) {
        final String current = baseUrl;
        if (destroyed || current.isEmpty() || connecting || switching) return;
        if (!force && System.currentTimeMillis() - lastSwitchAt < SWITCH_COOLDOWN_MS) return;
        new Thread(() -> {
            if (destroyed) return;
            boolean currentOk = httpsReachable(current, 1500);
            if (currentOk) {
                // auto：当前走 Tailscale、回到家里 Wi-Fi 时优先切回 LAN。
                // lan/tailscale：按用户固定偏好，当前不是偏好地址就切回去。
                String preferred = "";
                if ("auto".equals(remoteMode)) {
                    if (current.equals(tsUrl)) preferred = lanUrl;
                } else if ("lan".equals(remoteMode)) {
                    preferred = current.equals(lanUrl) ? "" : lanUrl;
                } else if ("tailscale".equals(remoteMode)) {
                    preferred = current.equals(tsUrl) ? "" : tsUrl;
                }
                if (!preferred.isEmpty() && !preferred.equals(current)
                        && httpsReachable(preferred, 1500)) {
                    final String target = preferred;
                    runOnUiThread(() -> { if (!destroyed) switchTo(target); });
                }
                return;
            }
            String other;
            if ("lan".equals(remoteMode)) {
                other = current.equals(lanUrl) ? "" : lanUrl;
            } else if ("tailscale".equals(remoteMode)) {
                other = current.equals(tsUrl) ? "" : tsUrl;
            } else if (current.equals(lanUrl)) {
                other = tsUrl;
            } else if (current.equals(tsUrl)) {
                other = lanUrl;
            } else {
                other = !lanUrl.isEmpty() ? lanUrl : tsUrl;
            }
            if (other.isEmpty() || other.equals(current)) return;
            if (!httpsReachable(other, 2000)) return;
            final String target = other;
            runOnUiThread(() -> { if (!destroyed) switchTo(target); });
        }, "laser-endpoint-probe").start();
    }

    private static final int PROBE_OK = 0;
    private static final int PROBE_FAILED = 1;
    private static final int PROBE_PIN_MISMATCH = 2;

    private interface ProbeDone {
        void onDone(boolean reachable, boolean mismatch);
    }

    /** 证书/端口探测必须在后台线程；回调会自动切回主线程。 */
    private void probeReachableAsync(final String url, final int timeoutMs,
                                    final String wantPin, final ProbeDone done) {
        new Thread(() -> {
            final int code = probeCode(url, timeoutMs, wantPin);
            runOnUiThread(() -> {
                if (!destroyed) {
                    done.onDone(code == PROBE_OK, code == PROBE_PIN_MISMATCH);
                }
            });
        }, "laser-tls-probe").start();
    }

    private boolean httpsReachable(String url, int timeoutMs) {
        String want = "";
        if (!pairCaFp.isEmpty() && url.equals(lanUrl)) want = pairCaFp;
        return httpsReachable(url, timeoutMs, want);
    }

    private boolean httpsReachable(String url, int timeoutMs, String wantPin) {
        return probeCode(url, timeoutMs, wantPin) == PROBE_OK;
    }

    private int probeCode(String url, int timeoutMs, String wantPin) {
        probePinMismatch = false;
        // 不只判断端口开着：必须完成 TLS 握手、证书链匹配（LAN 有 CA 指纹时）
        // 并拿到 /api/ping.gif 200。这样证书未安装、被错误设备占用、或只是
        // 别的服务监听时都不会切过去，也不会把长期配对码带过去。
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url + "/api/ping.gif").openConnection();
            c.setConnectTimeout(timeoutMs);
            c.setReadTimeout(timeoutMs);
            c.setInstanceFollowRedirects(false);
            c.setRequestMethod("GET");
            int code = c.getResponseCode();
            if (code != 200) {
                android.util.Log.w("LAserCA", "ping " + url + " -> HTTP " + code);
                return PROBE_FAILED;
            }
            if (!wantPin.isEmpty() && !chainEndsWithCa(c, wantPin)) {
                // 与旧逻辑一致：只有链里有多张证书却都不匹配时才判“指纹不匹配”；
                // 部分代理只回 leaf 时 chainEndsWithCa 返回 true（系统 CA 已校验）。
                if (probePinMismatch) return PROBE_PIN_MISMATCH;
            }
            return PROBE_OK;
        } catch (Exception e) {
            android.util.Log.e("LAserCA", "probe " + url + " failed: "
                    + e.getClass().getSimpleName() + ": " + e.getMessage());
            return PROBE_FAILED;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    /** IPv4 / IPv6 字面量都算本机地址；IPv6 用方括号包起来再拼 origin。 */
    private static boolean isIpLiteral(String host) {
        if (host == null || host.isEmpty()) return false;
        String raw = host;
        if (raw.startsWith("[") && raw.endsWith("]")) {
            raw = raw.substring(1, raw.length() - 1);
        }
        if (raw.matches("\\d+\\.\\d+\\.\\d+\\.\\d+")) return true;
        return raw.contains(":");
    }

    private static String originOf(Uri parsed) {
        String scheme = parsed.getScheme();
        String host = parsed.getHost();
        if (scheme == null || host == null || host.isEmpty()) return "";
        String raw = host;
        if (raw.startsWith("[") && raw.endsWith("]")) {
            raw = raw.substring(1, raw.length() - 1);
        }
        if (raw.contains(":") && !raw.startsWith("[")) raw = "[" + raw + "]";
        String authority = raw + (parsed.getPort() > 0 ? ":" + parsed.getPort() : "");
        return new Uri.Builder().scheme(scheme).encodedAuthority(authority)
                .build().toString();
    }

    private static String httpsOrigin(Uri parsed) {
        String origin = originOf(parsed);
        return origin.startsWith("https://") ? origin : "";
    }

    /** 服务端证书链最后一张应是配对时固定的本机 CA。 */
    private boolean leafMatchesPin(SslError error, String wantHex) {
        if (wantHex == null || wantHex.isEmpty() || error == null) return false;
        try {
            android.net.http.SslCertificate ssl = error.getCertificate();
            if (ssl == null) return false;
            java.security.cert.X509Certificate cert = ssl.getX509Certificate();
            if (cert == null) return false;
            byte[] digest = MessageDigest.getInstance("SHA-256")
                    .digest(cert.getEncoded());
            StringBuilder sb = new StringBuilder(digest.length * 2);
            for (byte b : digest) sb.append(String.format("%02x", b & 0xff));
            return MessageDigest.isEqual(
                    sb.toString().getBytes(StandardCharsets.UTF_8),
                    wantHex.getBytes(StandardCharsets.UTF_8));
        } catch (Exception e) {
            return false;
        }
    }

    private boolean chainEndsWithCa(HttpURLConnection c, String wantHex) {
        try {
            java.security.cert.Certificate[] chain =
                    ((HttpsURLConnection) c).getServerCertificates();
            if (chain == null || chain.length == 0) return false;
            for (java.security.cert.Certificate cert : chain) {
                byte[] digest = MessageDigest.getInstance("SHA-256")
                        .digest(cert.getEncoded());
                StringBuilder sb = new StringBuilder(digest.length * 2);
                for (byte b : digest) sb.append(String.format("%02x", b & 0xff));
                if (MessageDigest.isEqual(
                        sb.toString().getBytes(StandardCharsets.UTF_8),
                        wantHex.getBytes(StandardCharsets.UTF_8))) {
                    return true;
                }
            }
            // 部分 Android/代理只回 leaf，不回自签根 CA；此时无法用 CA 指纹判断。
            // TLS 本身已经由系统/用户 CA 校验过，允许连接但留日志便于排查。
            StringBuilder got = new StringBuilder();
            for (java.security.cert.Certificate cert : chain) {
                byte[] d = MessageDigest.getInstance("SHA-256")
                        .digest(cert.getEncoded());
                for (byte b : d) got.append(String.format("%02x", b & 0xff));
                got.append(",");
            }
            android.util.Log.w("LAserCA", "证书链未包含配对 CA，want=" + wantHex
                    + " got=" + got + " length=" + chain.length);
            if (chain.length > 1) probePinMismatch = true;
            return chain.length <= 1;
        } catch (Exception e) {
            return false;
        }
    }

    private void switchTo(String url) {
        if (url == null || url.isEmpty() || url.equals(baseUrl) || switching) return;
        switching = true;
        lastSwitchAt = System.currentTimeMillis();
        setConnMsg("当前网络不可达，正在切换…", false);
        String js = "(window.LaserGetConversationId?LaserGetConversationId():'')";
        if (remoteWeb == null) {
            beginConnectTo(url, "/");
            return;
        }
        remoteWeb.evaluateJavascript(js, value -> {
            if (destroyed) return;
            String cid = value == null ? "" : value.replace("\"", "").trim();
            String next = cid.isEmpty() ? "/" : "/?c=" + Uri.encode(cid);
            beginConnectTo(url, next);
        });
    }

    private void beginConnectTo(String url, String nextPath) {
        String nextUrl = normalizeUrl(url);
        if (nextUrl.isEmpty()) {
            switching = false;
            setConnMsg("地址不是有效的 HTTPS 地址，请重新配对。", true);
            return;
        }
        baseUrl = nextUrl;
        // 切 origin/重新加载时换桥 token：旧页面（含 bfcache）持有的包装立即失效。
        bridgeToken = newBridgeToken();
        if (remoteVoice != null) remoteVoice.setBridgeToken(bridgeToken);
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putString(K_SERVER, baseUrl)
                .apply();
        beginConnect(nextPath);
    }

    private static String newBridgeToken() {
        return UUID.randomUUID().toString().replace("-", "");
    }

    private boolean bridgeTokenOk(String token) {
        if (token == null || bridgeToken.isEmpty()) return false;
        return MessageDigest.isEqual(
                token.getBytes(StandardCharsets.UTF_8),
                bridgeToken.getBytes(StandardCharsets.UTF_8));
    }

    /** 只在主框架安装“公开名 -> 带 token 的私有方法”包装；iframe 拿不到 token。 */
    private void injectBridgeWrappers(WebView view) {
        if (bridgeToken.isEmpty()) return;
        String js = "(function(){var t=" + JSONObject.quote(bridgeToken) + ";"
                + "function wrap(o,p,k){try{if(!o||typeof o[k]!=='function')return;"
                + "if(o[p]&&o[p].__laserWrapped)return;var f=o[k];"
                + "var w=function(){var a=Array.prototype.slice.call(arguments);"
                + "a.push(t);return f.apply(o,a);};w.__laserWrapped=true;o[p]=w;}"
                + "catch(e){}}"
                + "var s=window.LaserLocalSave;if(s){"
                + "wrap(s,'saveApi','saveApiWithToken');"
                + "wrap(s,'syncModel','syncModelWithToken');"
                + "wrap(s,'syncBase','syncBaseWithToken');"
                + "wrap(s,'syncPrompt','syncPromptWithToken');"
                + "wrap(s,'savePromptFromPc','savePromptFromPcWithToken');"
                + "wrap(s,'setPromptSync','setPromptSyncWithToken');"
                + "wrap(s,'promptPushed','promptPushedWithToken');"
                + "wrap(s,'modelPushed','modelPushedWithToken');"
                + "wrap(s,'clearPairing','clearPairingWithToken');}"
                + "var ep=window.LaserEndpoints;if(ep){"
                + "wrap(ep,'save','saveWithToken');}"
                + "var sc=window.LaserScan;if(sc)wrap(sc,'scan','scanWithToken');"
                + "var v=window.LaserVoice;if(v){"
                + "wrap(v,'start','startWithToken');"
                + "wrap(v,'stop','stopWithToken');"
                + "wrap(v,'cancel','cancelWithToken');}"
                + "})();";
        view.evaluateJavascript(js, null);
    }

    /** 本机模型改过（dirty）时，把它推回电脑；电脑页面必须已登录且同源。 */
    void pushModelToPc(final String model) {
        runOnUiThread(() -> {
            if (!remoteReady || remoteWeb == null || model == null || model.isEmpty()) return;
            String js = "(function(){try{fetch('/api/mobile/api',{method:'POST',"
                    + "headers:{'Content-Type':'application/json'},credentials:'same-origin',"
                    + "body:JSON.stringify({fields:['model'],model:" + JSONObject.quote(model) + "})})"
                    + ".then(function(r){if(r.ok&&window.LaserLocalSave&&LaserLocalSave.modelPushed){"
                    + "LaserLocalSave.modelPushed(" + JSONObject.quote(model) + ");}})"
                    + ".catch(function(){});}catch(e){}})();";
            remoteWeb.evaluateJavascript(js, null);
        });
    }

    /** 本机提示词改过（dirty）时推回电脑；电脑端关了同步就不落盘，并回退本机开关。 */
    void pushPromptToPc(final String prompt) {
        runOnUiThread(() -> {
            if (!remoteReady || remoteWeb == null || prompt == null) return;
            String js = "(function(){try{fetch('/api/mobile/prompt',{method:'POST',"
                    + "headers:{'Content-Type':'application/json'},credentials:'same-origin',"
                    + "body:JSON.stringify({prompt:" + JSONObject.quote(prompt) + "})})"
                    + ".then(function(r){return r.json();})"
                    + ".then(function(d){if(window.LaserLocalSave){"
                    + "if(d&&d.ok&&LaserLocalSave.promptPushed){LaserLocalSave.promptPushed("
                    + JSONObject.quote(prompt) + ");}"
                    + "else if(d&&d.sync===false&&LaserLocalSave.setPromptSync){"
                    + "LaserLocalSave.setPromptSync(false);}}})"
                    + ".catch(function(){});}catch(e){}})();";
            remoteWeb.evaluateJavascript(js, null);
        });
    }

    private void beginConnect() {
        beginConnect("/");
    }

    private void beginConnect(String nextPath) {
        if (destroyed) return;
        if (baseUrl.isEmpty()) {
            setConnMsg("先填电脑地址。", true);
            setConnBusy(false);
            return;
        }
        ensureRemoteWeb();
        connecting = true;
        remoteReady = false;
        loadedOnce = false;
        lastRemoteError = "";
        stopNotifyService();
        maybeRequestNotifyPermission();
        setConnBusy(true);
        setConnMsg("正在连接电脑…", false);
        if (remoteWeb != null) remoteWeb.setVisibility(View.VISIBLE);
        if (localWeb != null) localWeb.setVisibility(View.GONE);
        if (connectOverlay != null) connectOverlay.bringToFront();
        updatePills();

        String next = (nextPath == null || nextPath.isEmpty()) ? "/" : nextPath;
        if (!pendingConvId.isEmpty()
                && ("/".equals(next) || next.isEmpty())) {
            next = "/?c=" + Uri.encode(pendingConvId);
        }
        if (!pendingConvId.isEmpty()) pendingConvId = "";
        String start = baseUrl + next;
        if (!pairToken.isEmpty()) {
            // 保留配对码：切到另一个 origin 时要重新登录；TokenStore 加密存储。
            start = baseUrl + "/login?pair=1&next=" + Uri.encode(next)
                    + "#t=" + Uri.encode(pairToken);
        }
        remoteWeb.loadUrl(start);
        armRemoteTimeout();
    }

    private void remoteFailed(String reason) {
        android.util.Log.i("LAserUI", "remoteFailed reason=" + reason
                + " ready=" + remoteReady + " page=" + pagePathOf(remotePageUrl));
        cancelRemoteTimeout();
        boolean wasReady = remoteReady;
        boolean wasSwitching = switching;
        switching = false;
        connecting = false;
        remoteReady = false;
        loadedOnce = false;
        lastRemoteError = reason == null ? "" : reason;
        stopNotifyService();
        setConnBusy(false);
        updatePills();
        // 当前地址断了：先让另一条路径试一下；如果它能连上，beginConnect
        // 会把界面接回去，不会真的把用户留在本机页。
        if (!wasSwitching) probeAndSwitch(true);
        if (overlayShown) {
            setConnMsg(lastRemoteError, true);
        } else if (pcTab) {
            showLocalTab();
            Toast.makeText(this, "电脑连接断了，已切回本机对话", Toast.LENGTH_LONG).show();
        } else if (wasReady) {
            Toast.makeText(this, "电脑连接断了", Toast.LENGTH_SHORT).show();
        }
    }

    private void armRemoteTimeout() {
        cancelRemoteTimeout();
        if (uiHandler == null) return;
        remoteTimeout = () -> {
            if (connecting) remoteFailed("电脑 12 秒没有响应");
        };
        uiHandler.postDelayed(remoteTimeout, REMOTE_TIMEOUT_MS);
    }

    private void cancelRemoteTimeout() {
        if (uiHandler != null && remoteTimeout != null) {
            uiHandler.removeCallbacks(remoteTimeout);
        }
        remoteTimeout = null;
    }

    // ── 居中连接卡片 ───────────────────────────────────────────

    private void ensureConnectOverlay() {
        if (connectOverlay != null) return;

        FrameLayout overlay = new FrameLayout(this);
        overlay.setBackgroundColor(0x66000000);
        overlay.setClickable(true);

        ScrollView sc = new ScrollView(this);
        sc.setFillViewport(true);
        overlay.addView(sc, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        LinearLayout wrap = new LinearLayout(this);
        wrap.setOrientation(LinearLayout.VERTICAL);
        wrap.setGravity(Gravity.CENTER);
        wrap.setPadding(dp(18), dp(18), dp(18), dp(18));
        sc.addView(wrap, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        LinearLayout card = new LinearLayout(this);
        card.setOrientation(LinearLayout.VERTICAL);
        card.setPadding(dp(20), dp(18), dp(20), dp(18));
        card.setBackground(round(cBg, 16));
        card.setElevation(dp(10));
        wrap.addView(card, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        TextView title = new TextView(this);
        title.setText("连接电脑");
        title.setTextSize(15f);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        title.setTextColor(cInk);
        card.addView(title);

        TextView hint = new TextView(this);
        hint.setText("电脑上打开 LAser → 设置 → 远程，生成配对链接或二维码。"
                + "手机连上后，完整功能在电脑上跑；切到本机对话不会断开。");
        hint.setTextSize(12.5f);
        hint.setTextColor(cInk3);
        hint.setLineSpacing(dp(2), 1f);
        hint.setPadding(0, dp(7), 0, dp(12));
        card.addView(hint);

        Button ca = smallButton("安装 LAN 证书（首次用 LAN 时）", true);
        LinearLayout.LayoutParams caLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(40));
        caLp.topMargin = dp(0);
        caLp.bottomMargin = dp(4);
        card.addView(ca, caLp);
        ca.setOnClickListener(v -> openCaInstall());

        card.addView(label("电脑地址"));
        connUrl = input("https://192.168.1.10:8443 或 https://pc.tailxxxx.ts.net",
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        card.addView(connUrl);

        card.addView(label("粘贴配对链接（可选）"));
        connPaste = input("…/login?pair=1#t=…", InputType.TYPE_CLASS_TEXT);
        card.addView(connPaste);

        card.addView(label("配对码（可留空，已登录过会自动进入）"));
        // 配对码是长期钥匙：输入框按密码显示，避免肩窥/录屏直接看到。
        connToken = input("扫码或粘贴链接后会自动填",
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        card.addView(connToken);

        LinearLayout btns = new LinearLayout(this);
        btns.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams btnsLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        btnsLp.topMargin = dp(14);
        card.addView(btns, btnsLp);

        connScan = smallButton("扫码配对", true);
        LinearLayout.LayoutParams scanLp = new LinearLayout.LayoutParams(
                0, dp(44), 1f);
        scanLp.rightMargin = dp(8);
        btns.addView(connScan, scanLp);
        connScan.setOnClickListener(v -> startScan(true));

        connGo = smallButton("连接", false);
        btns.addView(connGo, new LinearLayout.LayoutParams(0, dp(44), 1f));
        connGo.setOnClickListener(v -> connectFromOverlay());

        connCancel = smallButton("取消", false);
        LinearLayout.LayoutParams cancelLp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, dp(42));
        cancelLp.topMargin = dp(9);
        card.addView(connCancel, cancelLp);
        connCancel.setOnClickListener(v -> cancelConnect());

        connMsg = new TextView(this);
        connMsg.setTextSize(12.5f);
        connMsg.setLineSpacing(dp(2), 1f);
        connMsg.setPadding(0, dp(9), 0, 0);
        connMsg.setMinHeight(dp(18));
        card.addView(connMsg);

        connectOverlay = overlay;
        connectOverlay.setVisibility(View.GONE);
        content.addView(connectOverlay, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
    }

    private TextView label(String text) {
        TextView v = new TextView(this);
        v.setText(text);
        v.setTextSize(12f);
        v.setTextColor(cInk2);
        v.setPadding(0, dp(9), 0, dp(5));
        return v;
    }

    private EditText input(String hint, int inputType) {
        EditText e = new EditText(this);
        e.setHint(hint);
        e.setHintTextColor(cInk4);
        e.setTextSize(13f);
        e.setSingleLine(true);
        e.setInputType(inputType);
        e.setTextColor(cInk);
        e.setBackground(round(cBgSubtle, 8));
        e.setPadding(dp(11), dp(9), dp(11), dp(9));
        return e;
    }

    private Button smallButton(String text, boolean primary) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextSize(13f);
        b.setTypeface(Typeface.DEFAULT_BOLD);
        GradientDrawable bg = new GradientDrawable();
        bg.setCornerRadius(dp(8));
        bg.setColor(primary ? cBrand : cBg);
        if (!primary) bg.setStroke(dp(1), cBrand200);
        b.setBackground(bg);
        b.setTextColor(primary ? 0xFFFFFFFF : cBrand);
        return b;
    }

    private GradientDrawable round(int color, int radiusDp) {
        GradientDrawable g = new GradientDrawable();
        g.setColor(color);
        g.setCornerRadius(dp(radiusDp));
        return g;
    }

    private void showConnectOverlay(String error) {
        android.util.Log.i("LAserUI", "showConnectOverlay error=" + error
                + " base=" + baseUrl + " tokenLen=" + (pairToken == null ? 0 : pairToken.length()));
        ensureConnectOverlay();
        overlayShown = true;
        if (connUrl != null && connUrl.getText().toString().trim().isEmpty() && !baseUrl.isEmpty()) {
            connUrl.setText(baseUrl);
        }
        if (connToken != null && connToken.getText().toString().trim().isEmpty() && !pairToken.isEmpty()) {
            connToken.setText(pairToken);
        }
        if (error != null && !error.isEmpty()) setConnMsg(error, true);
        else if (!connecting) setConnMsg("", false);
        setConnBusy(connecting);
        connectOverlay.setVisibility(View.VISIBLE);
        connectOverlay.bringToFront();
        updatePills();
    }

    private void hideConnectOverlay() {
        overlayShown = false;
        if (connectOverlay != null) connectOverlay.setVisibility(View.GONE);
        updatePills();
    }

    private void openCaInstall() {
        String u = baseUrl;
        if ((u == null || u.isEmpty()) && connUrl != null) {
            u = normalizeUrl(connUrl.getText().toString().trim());
        }
        if (u == null || u.isEmpty()) {
            setConnMsg("先填电脑地址，或先扫码/粘贴配对链接。", true);
            return;
        }
        try {
            Toast.makeText(this,
                    "下载后到系统设置 → 安全 → 加密与凭据 → 安装 CA 证书",
                    Toast.LENGTH_LONG).show();
            startActivity(new Intent(Intent.ACTION_VIEW,
                    Uri.parse(u + "/api/remote/ca.crt")));
        } catch (Exception e) {
            setConnMsg("打不开证书下载：" + e.getMessage(), true);
        }
    }

    private void connectFromOverlay() {
        if (connPaste == null || connUrl == null || connToken == null) return;
        fillFromPairLink(connPaste.getText().toString().trim());
        String u = connUrl.getText().toString().trim();
        while (u.endsWith("/")) u = u.substring(0, u.length() - 1);
        if (!u.startsWith("http://") && !u.startsWith("https://")) {
            setConnMsg("地址要以 http:// 或 https:// 开头", true);
            return;
        }
        Uri parsed = Uri.parse(u);
        String host = parsed.getHost();
        if (host == null || host.isEmpty()) {
            setConnMsg("地址里没有主机名，例如 https://192.168.1.10:8443", true);
            return;
        }
        if (!"https".equalsIgnoreCase(parsed.getScheme())) {
            setConnMsg("请用 https 链接；旧 http 链接请到电脑重新生成。", true);
            return;
        }
        // 只保留 origin：用户粘贴 /login 或 /api/... 时不能把路径拼进 base。
        // 用 Uri.Builder 而不是字符串拼，IPv6 的方括号和端口才不会拼坏。
        String origin = httpsOrigin(parsed);
        if (origin.isEmpty()) {
            setConnMsg("地址解析失败，请重新粘贴配对链接", true);
            return;
        }
        String typedToken = connToken.getText().toString().trim();
        if (!typedToken.isEmpty() && typedToken.equals(pairToken)
                && !origin.equals(baseUrl) && !origin.equals(lanUrl)
                && !origin.equals(tsUrl)) {
            // 地址换成另一台电脑/未知 origin 时，不能把旧配对码自动送过去。
            setConnMsg("地址已经变了，请重新粘贴这台电脑的配对链接/配对码。", true);
            return;
        }
        boolean lanTarget = isIpLiteral(host) || host.endsWith(".local");
        // 只有“证书链明确不匹配”才阻断；网络抖动/证书尚未装好交给
        // WebView 的 SSL 错误处理，不要在这里误判成指纹不匹配。
        if (lanTarget && !pairCaFp.isEmpty()) {
            setConnMsg("正在校验电脑证书…", false);
            if (connGo != null) connGo.setEnabled(false);
            probeReachableAsync(origin, 2500, pairCaFp, (reachable, mismatch) -> {
                if (connGo != null) connGo.setEnabled(true);
                if (mismatch) {
                    setConnMsg("LAN 证书指纹与配对链接不一致；请重新生成二维码/链接。", true);
                    return;
                }
                applyConnection(origin, lanTarget, typedToken);
            });
            return;
        }
        applyConnection(origin, lanTarget, typedToken);
    }

    private void applyConnection(String origin, boolean lanTarget, String typedToken) {
        boolean knownOrigin = origin.equals(baseUrl) || origin.equals(lanUrl)
                || origin.equals(tsUrl);
        baseUrl = origin;
        if (lanTarget) lanUrl = origin; else tsUrl = origin;
        // 留空表示“沿用已保存的配对码”，但只在同一台电脑/同一 origin 时成立；
        // 换成新地址还沿用旧 token，会把旧电脑的长期钥匙发给新服务器。
        if (typedToken != null && !typedToken.isEmpty()) {
            pairToken = typedToken;
            TokenStore.save(this, pairToken);
        } else if (!knownOrigin) {
            pairToken = "";
            pairCaFp = "";
            pairLeafFp = "";
            TokenStore.clear(this);
        }
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putString(K_SERVER, baseUrl)
                .putString(K_LAN, lanUrl)
                .putString(K_TS, tsUrl)
                .putString(K_CA, pairCaFp)
                .putString(K_LEAF, pairLeafFp)
                .apply();
        if (connPaste != null) connPaste.setText("");
        beginConnect();
    }

    private void cancelConnect() {
        connecting = false;
        switching = false;
        cancelRemoteTimeout();
        if (remoteWeb != null && remoteWeb.getUrl() != null
                && !remoteWeb.getUrl().startsWith("file:")) {
            remoteWeb.stopLoading();
        }
        setConnBusy(false);
        hideConnectOverlay();
        showLocalTab();
    }

    private void setConnBusy(boolean busy) {
        if (connGo != null) connGo.setEnabled(!busy);
        if (connScan != null) connScan.setEnabled(!busy);
        // 取消始终可点：连接慢的时候要能退回本机。
        if (connCancel != null) connCancel.setEnabled(true);
    }

    private void setConnMsg(String text, boolean bad) {
        if (connMsg == null) return;
        connMsg.setText(text == null ? "" : text);
        connMsg.setTextColor(bad ? cBadInk : (connecting ? cBrand : cInk3));
    }

    /** 从配对链接里拆出地址和 token；也接受"只扫到一个 token"的情况。 */
    private void fillFromPairLink(String raw) {
        String text = raw == null ? "" : raw.trim();
        if (text.isEmpty() || connUrl == null || connToken == null) return;
        try {
            Uri lu = Uri.parse(text);
            String sch = lu.getScheme();
            String host = lu.getHost();
            if (sch == null || host == null) {
                connToken.setText(text);      // 二维码里只有配对码
                return;
            }
            if (!sch.equals("http") && !sch.equals("https")) return;
            String origin = originOf(lu);
            connUrl.setText(origin);
            String t = lu.getQueryParameter("t");
            if (t == null && lu.getFragment() != null) {
                t = Uri.parse("http://x/?" + lu.getFragment()).getQueryParameter("t");
            }
            if (t != null) connToken.setText(t);
            else {
                if (!origin.equals(baseUrl) && !origin.equals(lanUrl)
                        && !origin.equals(tsUrl)) {
                    connToken.setText("");   // 只给了新 URL，不能复用旧电脑的配对码
                }
            }
            String ca = lu.getQueryParameter("ca");
            if (ca != null && ca.matches("[0-9a-fA-F]{64}")) {
                pairCaFp = ca.toLowerCase();
            } else {
                // 旧链接/只含 token 的链接没有 CA 指纹：不要拿上一次配对的
                // 旧指纹去套新地址，否则会误报“证书或指纹不匹配”。
                pairCaFp = "";
            }
            String tls = lu.getQueryParameter("tls");
            pairLeafFp = (tls != null && tls.matches("[0-9a-fA-F]{64}"))
                    ? tls.toLowerCase() : "";
        } catch (Exception ignored) { }
    }

    // ── 扫码 ───────────────────────────────────────────────────

    private void startScan(boolean forConnect) {
        scanForConnect = forConnect;
        new IntentIntegrator(this)
                .setDesiredBarcodeFormats(IntentIntegrator.QR_CODE)
                .setPrompt(forConnect ? "扫描电脑上的配对二维码" : "扫描电脑上的配对二维码")
                .setBeepEnabled(false)
                .setOrientationLocked(true)
                .initiateScan();
    }

    // ── 文件选择 / 扫码结果 ───────────────────────────────────

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        IntentResult scan = IntentIntegrator.parseActivityResult(requestCode, resultCode, data);
        if (scan != null) {
            String content = scan.getContents();
            boolean forConnect = scanForConnect;
            scanForConnect = false;
            if (content != null && !content.isEmpty()) {
                if (forConnect) {
                    fillFromPairLink(content);
                    Toast.makeText(this, "二维码已识别，正在连接…", Toast.LENGTH_SHORT).show();
                    connectFromOverlay();
                } else if (remoteWeb != null) {
                    // 登录页会接住这个回调，把 token 填进去并自动提交
                    remoteWeb.evaluateJavascript(
                            "if(window.onLaserScan){onLaserScan(" + JSONObject.quote(content) + ");}",
                            null);
                }
            }
            return;
        }
        if (requestCode != REQ_FILE) {
            super.onActivityResult(requestCode, resultCode, data);
            return;
        }
        if (fileCallback == null) return;
        Uri[] result = null;
        if (resultCode == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                int n = data.getClipData().getItemCount();
                result = new Uri[n];
                for (int i = 0; i < n; i++) {
                    result[i] = data.getClipData().getItemAt(i).getUri();
                }
            } else if (data.getData() != null) {
                result = new Uri[]{data.getData()};
            }
        }
        fileCallback.onReceiveValue(result);
        fileCallback = null;
    }

    // ── 返回键 ─────────────────────────────────────────────────

    @Override
    public void onBackPressed() {
        if (overlayShown) {
            cancelConnect();
            return;
        }
        if (pcTab) {
            final WebView view = remoteWeb;
            if (view == null) {
                showLocalTab();
                return;
            }
            view.evaluateJavascript(
                    "(window._laserBackStack && window._laserBackStack()) ? '1' : '0'",
                    value -> {
                        if (view != remoteWeb) return;
                        if ("\"1\"".equals(value) || "1".equals(value)) return;
                        if (view.canGoBack()) {
                            WebBackForwardList hist = view.copyBackForwardList();
                            int i = hist.getCurrentIndex();
                            if (i > 0) {
                                String prev = hist.getItemAtIndex(i - 1).getUrl();
                                if (prev != null && prev.startsWith(baseUrl)) {
                                    view.goBack();
                                    return;
                                }
                            }
                        }
                        showLocalTab();      // 电脑页退到头：先回本机，不直接退出
                    });
            return;
        }
        final WebView view = localWeb;
        if (view == null) {
            askExit();
            return;
        }
        view.evaluateJavascript(
                "(window._localBack && window._localBack()) ? '1' : '0'",
                value -> {
                    if (view != localWeb) return;
                    if ("\"1\"".equals(value) || "1".equals(value)) return;
                    askExit();
                });
    }

    private void askExit() {
        String[] items = {"本机设置", "连接电脑", "退出"};
        new AlertDialog.Builder(this)
                .setTitle("LAser")
                .setItems(items, (d, which) -> {
                    if (which == 0) openLocalSettings();
                    else if (which == 1) onPcPill();
                    else finish();
                })
                .setNegativeButton("取消", null)
                .show();
    }

    // ── 通知服务 ───────────────────────────────────────────────

    private void maybeRequestNotifyPermission() {
        if (Build.VERSION.SDK_INT < 33) return;
        if (checkSelfPermission("android.permission.POST_NOTIFICATIONS")
                == PackageManager.PERMISSION_GRANTED) return;
        requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, REQ_NOTIFY);
    }

    private void startNotifyServiceOnce() {
        if (!remoteReady || baseUrl.isEmpty() || loadedOnce) return;
        loadedOnce = startNotifyService();
    }

    private boolean startNotifyService() {
        try {
            Intent i = new Intent(this, NotifyService.class);
            i.setAction(NotifyService.ACTION_START);
            if (Build.VERSION.SDK_INT >= 26) startForegroundService(i);
            else startService(i);
            return true;
        } catch (Exception ignored) {
            return false;
        }
    }

    // ── 生命周期 / 基础工具 ───────────────────────────────────

    @Override
    protected void onResume() {
        super.onResume();
        if (remoteReady) startNotifyServiceOnce();
    }

    @Override
    protected void onPause() {
        super.onPause();
        // 录音中切后台/锁屏不能再继续收麦克风：隐私优先，直接取消。
        if (remoteVoice != null) remoteVoice.cancelNow();
        CookieManager.getInstance().flush();
    }

    @Override
    protected void onDestroy() {
        destroyed = true;
        if (uiHandler != null) uiHandler.removeCallbacksAndMessages(null);
        cancelRemoteTimeout();
        unregisterNetworkCallback();
        destroyRemoteWeb();
        destroyLocalWeb();
        super.onDestroy();
    }

    private void destroyRemoteWeb() {
        connecting = false;
        remoteReady = false;
        loadedOnce = false;
        cancelRemoteTimeout();
        if (remoteVoice != null) {
            remoteVoice.shutdown();
            remoteVoice = null;
        }
        if (remoteWeb != null) {
            content.removeView(remoteWeb);
            remoteWeb.destroy();
            remoteWeb = null;
        }
    }

    private void destroyLocalWeb() {
        if (localChatBridge != null) {
            localChatBridge.shutdown();
            localChatBridge = null;
        }
        if (localWeb != null) {
            content.removeView(localWeb);
            localWeb.destroy();
            localWeb = null;
        }
    }

    private void stopNotifyService() {
        try { stopService(new Intent(this, NotifyService.class)); }
        catch (Exception ignored) { }
    }

    /** Android 15/16 强制 edge-to-edge：给根布局补系统栏/键盘 insets。 */
    private void applyInsets() {
        if (Build.VERSION.SDK_INT < 35) return;
        try {
            getWindow().setDecorFitsSystemWindows(false);
            root.setOnApplyWindowInsetsListener((v, insets) -> {
                Insets bars = insets.getInsets(
                        WindowInsets.Type.systemBars() | WindowInsets.Type.ime());
                v.setPadding(0, bars.top, 0, bars.bottom);
                return insets;
            });
        } catch (Exception ignored) { }
    }

    /** scheme/host/port 完全一致才算同源；默认端口按 scheme 归一。 */
    private boolean sameOrigin(String a, String b) {
        try {
            Uri ua = Uri.parse(a), ub = Uri.parse(b);
            return ua.getScheme() != null && ub.getScheme() != null
                    && ua.getScheme().equalsIgnoreCase(ub.getScheme())
                    && ua.getHost() != null && ub.getHost() != null
                    && ua.getHost().equalsIgnoreCase(ub.getHost())
                    && effectivePort(ua) == effectivePort(ub);
        } catch (Exception e) {
            return false;
        }
    }

    private int effectivePort(Uri u) {
        if (u.getPort() != -1) return u.getPort();
        return "https".equalsIgnoreCase(u.getScheme()) ? 443 : 80;
    }

    boolean isLocalWeb(WebView v) {
        return v != null && v == localWeb;
    }

    boolean isRemoteWeb(WebView v) {
        return v != null && v == remoteWeb;
    }

    String currentBaseUrl() {
        return baseUrl == null ? "" : baseUrl;
    }

    void requestVoiceStart() {
        if (remoteVoice == null || !pcTab) return;
        if (Build.VERSION.SDK_INT >= 23
                && checkSelfPermission("android.permission.RECORD_AUDIO")
                != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{"android.permission.RECORD_AUDIO"}, REQ_MIC);
            return;
        }
        remoteVoice.startNow();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions,
                                           int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != REQ_MIC) return;
        boolean ok = grantResults.length > 0
                && grantResults[0] == PackageManager.PERMISSION_GRANTED;
        if (remoteVoice == null) return;
        if (!pcTab) return;
        if (ok) remoteVoice.startNow();
        else remoteVoice.fail("需要麦克风权限，请在系统设置里允许");
    }

    void onPcPillFromBridge() {
        runOnUiThread(this::onPcPill);
    }

    void onConnectionSetupFromBridge() {
        runOnUiThread(this::onPcPill);
    }

    void retryRemote() {
        runOnUiThread(() -> {
            if (remoteReady && remoteWeb != null) showPcTab();
            else onPcPill();
        });
    }

    private int dp(int v) {
        return Math.round(getResources().getDisplayMetrics().density * v);
    }
}
