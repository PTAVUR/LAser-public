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
    private static final String K_TOKEN = "token";
    private static final long REMOTE_TIMEOUT_MS = 12_000;

    // 模型同步：电脑页面加载完后拉一次 /api/mobile/api，交给 LaserLocalSave 桥。
    // 本机改过模型（dirty）时把本机的推回电脑，否则采用电脑的。
    private static final String SYNC_MODEL_JS =
            "(function(){try{fetch('/api/mobile/api',{credentials:'same-origin'})"
            + ".then(function(r){return r.json();})"
            + ".then(function(d){if(d&&window.LaserLocalSave){"
            + "if(d.model&&LaserLocalSave.syncModel)LaserLocalSave.syncModel(d.model);"
            + "if(d.base_url&&LaserLocalSave.syncBase)LaserLocalSave.syncBase(d.base_url);"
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
    private RemoteVoice remoteVoice;

    private FrameLayout connectOverlay;
    private EditText connUrl, connPaste, connToken;
    private TextView connMsg;
    private Button connGo, connScan, connCancel;

    private ValueCallback<Uri[]> fileCallback;
    private String baseUrl = "";
    private String pairToken = "";
    private String lastRemoteError = "";
    private volatile String remotePageUrl = "";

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
        baseUrl = sp.getString(K_SERVER, "");
        pairToken = sp.getString(K_TOKEN, "");

        root = new FrameLayout(this);
        setContentView(root);
        applyInsets();
        buildShell();
        showLocalTab();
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
        w.addJavascriptInterface(new LocalChatBridge(this, w), "LaserLocal");
        content.addView(w, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        w.loadUrl("file:///android_asset/local_chat.html");
    }

    private void showLocalTab() {
        pcTab = false;
        hideConnectOverlay();
        if (remoteVoice != null) remoteVoice.cancel();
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
        });
    }

    // ── 连接电脑 ───────────────────────────────────────────────

    private void onPcPill() {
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
        if (!remoteReady || remoteWeb == null) {
            onPcPill();
            return;
        }
        pcTab = true;
        hideConnectOverlay();
        if (localWeb != null) localWeb.setVisibility(View.GONE);
        remoteWeb.setVisibility(View.VISIBLE);
        updatePills();
    }

    private void ensureRemoteWeb() {
        if (remoteWeb != null) return;
        WebView w = new WebView(this);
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
                if (view == remoteWeb) remotePageUrl = url == null ? "" : url;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                if (view != remoteWeb) return;
                remotePageUrl = url == null ? "" : url;
                cancelRemoteTimeout();
                view.evaluateJavascript(
                        "(function(){try{document.body.style.paddingTop='0px';}catch(e){}})();",
                        null);

                if (connecting) {
                    connecting = false;
                    remoteReady = true;
                    lastRemoteError = "";
                    hideConnectOverlay();
                    showPcTab();
                    startNotifyServiceOnce();
                } else if (remoteReady) {
                    startNotifyServiceOnce();
                }
                // 页面加载完就同步模型；登录页会失败，登录后再来一次。
                view.evaluateJavascript(SYNC_MODEL_JS, null);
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
                if (handler != null) handler.cancel();
                if (view == remoteWeb) {
                    remoteFailed("HTTPS 证书校验失败，不能安全连接这台电脑");
                }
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
                runOnUiThread(() -> startScan(false));
            }
        }, "LaserScan");

        // 电脑页保存手机 API 时，本机留一份；syncModel 负责模型双向同步。
        // 这个桥**只写不读**，且只接受同源页面，完整 Key 不会从手机回传网页。
        w.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public void saveApi(String base, String model, String key) {
                if (!remoteSameOrigin()) return;
                if (base == null || base.trim().isEmpty()
                        || model == null || model.trim().isEmpty()) return;
                String err = LocalApi.saveFromPc(MainActivity.this, base, model,
                        key == null ? "" : key);
                if (err.isEmpty()) refreshLocalConfigUi();
            }

            @JavascriptInterface
            public void syncModel(String model) {
                if (!remoteSameOrigin()) return;
                if (model == null || model.trim().isEmpty()) return;
                if (LocalApi.isModelDirty(MainActivity.this)) {
                    pushModelToPc(LocalApi.model(MainActivity.this));
                } else {
                    LocalApi.setModelFromPc(MainActivity.this, model);
                    refreshLocalConfigUi();
                }
            }

            @JavascriptInterface
            public void syncBase(String base) {
                if (!remoteSameOrigin()) return;
                LocalApi.setBaseIfEmpty(MainActivity.this, base);
                refreshLocalConfigUi();
            }

            @JavascriptInterface
            public void modelPushed(String model) {
                if (model != null && model.equals(LocalApi.model(MainActivity.this))) {
                    LocalApi.clearModelDirty(MainActivity.this);
                }
            }
        }, "LaserLocalSave");

        remoteWeb = w;
        remoteVoice = new RemoteVoice(this, w);
        w.addJavascriptInterface(remoteVoice, "LaserVoice");
        content.addView(w, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        w.setVisibility(View.GONE);
        if (connectOverlay != null) connectOverlay.bringToFront();
    }

    private boolean remoteSameOrigin() {
        return !baseUrl.isEmpty() && sameOrigin(remotePageUrl, baseUrl);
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

    private void beginConnect() {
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

        String start = baseUrl + "/";
        if (!pairToken.isEmpty()) {
            start = baseUrl + "/login?pair=1#t=" + Uri.encode(pairToken);
            getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                    .putString(K_TOKEN, "").apply();
            pairToken = "";
        }
        remoteWeb.loadUrl(start);
        armRemoteTimeout();
    }

    private void remoteFailed(String reason) {
        cancelRemoteTimeout();
        boolean wasReady = remoteReady;
        connecting = false;
        remoteReady = false;
        loadedOnce = false;
        lastRemoteError = reason == null ? "" : reason;
        stopNotifyService();
        setConnBusy(false);
        updatePills();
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

        card.addView(label("电脑地址"));
        connUrl = input("http://192.168.1.10:8000 或 https://pc.tailxxxx.ts.net",
                InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        card.addView(connUrl);

        card.addView(label("粘贴配对链接（可选）"));
        connPaste = input("…/login?pair=1#t=…", InputType.TYPE_CLASS_TEXT);
        card.addView(connPaste);

        card.addView(label("配对码（可留空，已登录过会自动进入）"));
        connToken = input("扫码或粘贴链接后会自动填", InputType.TYPE_CLASS_TEXT);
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
            setConnMsg("地址里没有主机名，例如 http://192.168.1.10:8000", true);
            return;
        }
        baseUrl = u;
        pairToken = connToken.getText().toString().trim();
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putString(K_SERVER, baseUrl)
                .putString(K_TOKEN, pairToken)
                .apply();
        beginConnect();
    }

    private void cancelConnect() {
        connecting = false;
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
            String port = lu.getPort() > 0 ? ":" + lu.getPort() : "";
            connUrl.setText(sch + "://" + host + port);
            String t = lu.getQueryParameter("t");
            if (t == null && lu.getFragment() != null) {
                t = Uri.parse("http://x/?" + lu.getFragment()).getQueryParameter("t");
            }
            if (t != null) connToken.setText(t);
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
        CookieManager.getInstance().flush();
    }

    @Override
    protected void onDestroy() {
        cancelRemoteTimeout();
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
