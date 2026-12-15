package com.personaldsh.assistant;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.CookieManager;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;

import androidx.webkit.JavaScriptReplyProxy;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.Collections;
import java.util.UUID;

public final class MainActivity extends Activity {
    private static final String HOST = "agent.zhangwangshu.com";
    static final String ORIGIN = "https://" + HOST;
    private static final int PICK_FILE = 11;
    private WebView web;
    private AppUpdates updates;
    private ProgressBar progress;
    private LinearLayout offline;
    private DocumentExport export;
    private ValueCallback<Uri[]> chosen;
    private JavaScriptReplyProxy activePage;
    private String sharedText, shareId;
    private boolean failed;

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.rgb(248,250,247));
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                android.graphics.Insets bars = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                view.setPadding(bars.left, bars.top, bars.right, bars.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(root);
        updates = new AppUpdates(this, state);
        web = new WebView(this); root.addView(web);
        web.setBackgroundColor(Color.rgb(248,250,247));
        progress = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        root.addView(progress, new FrameLayout.LayoutParams(-1, dp(3), Gravity.TOP));
        offline = new LinearLayout(this); offline.setOrientation(LinearLayout.VERTICAL);
        offline.setGravity(Gravity.CENTER); offline.setPadding(dp(24), dp(24), dp(24), dp(24));
        TextView title = new TextView(this); title.setText("暂时无法连接工作区"); title.setTextSize(21);
        TextView detail = new TextView(this); detail.setText("请检查网络连接，再试一次。"); detail.setPadding(0, dp(10), 0, dp(16));
        Button retry = new Button(this); retry.setText("重新连接"); retry.setOnClickListener(v -> web.loadUrl(ORIGIN + "/"));
        Button check = new Button(this); check.setText("检查客户端更新"); check.setOnClickListener(v -> updates.check(true));
        offline.addView(title); offline.addView(detail); offline.addView(retry); offline.addView(check);
        offline.setVisibility(View.GONE); root.addView(offline);

        WebSettings settings = web.getSettings();
        settings.setUserAgentString(settings.getUserAgentString() + " PersonalAssistantAndroid/" + BuildConfig.VERSION_NAME);
        settings.setJavaScriptEnabled(true); settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false); settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setSafeBrowsingEnabled(true);
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        export = new DocumentExport(this);
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            WebViewCompat.addWebMessageListener(web, "PersonalAndroid", Collections.singleton(ORIGIN),
                (view, message, origin, mainFrame, port) -> {
                    if (!mainFrame || !trusted(origin) || !trusted(Uri.parse(safeUrl()))) return;
                    String body = message.getData();
                    if (body == null || body.length() > 140000) return;
                    try {
                        JSONObject data = new JSONObject(body);
                        String op = data.getString("op");
                        if ("ready".equals(op)) { activePage = port; deliverShare(); }
                        else if ("received".equals(op)) {
                            if (shareId != null && shareId.equals(data.optString("id"))) {
                                shareId = null; sharedText = null;
                            }
                        } else if ("begin".equals(op) || "chunk".equals(op) || "finish".equals(op) || "abort".equals(op)) {
                            export.handle(data, port);
                        }
                    } catch (JSONException ignored) {}
                });
        } else {
            new android.app.AlertDialog.Builder(this).setTitle("请更新 Android System WebView")
                    .setMessage("更新后可使用系统分享和文件保存，也可以在浏览器中打开工作区。")
                    .setNegativeButton("继续", null)
                    .setPositiveButton("浏览器打开", (dialog, which) -> openExternal(Uri.parse(ORIGIN))).show();
        }

        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri url = req.getUrl();
                if (trusted(url) && "/android/check-update".equals(url.getPath())) {
                    if (req.isForMainFrame() && req.hasGesture() && trusted(Uri.parse(safeUrl()))) updates.check(true);
                    return true;
                }
                if (trusted(url)) return false;
                if (req.isForMainFrame() && req.hasGesture()) openExternal(url);
                return true;
            }
            @Override public void onPageStarted(WebView view, String url, Bitmap icon) {
                activePage = null; export.pageChanged(); failed = false;
                offline.setVisibility(View.GONE); web.setVisibility(View.VISIBLE);
            }
            @Override public void onReceivedError(WebView view, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) showOffline();
            }
            @Override public void onReceivedHttpError(WebView view, WebResourceRequest r, WebResourceResponse response) {
                if (r.isForMainFrame() && response.getStatusCode() >= 400) showOffline();
            }
        });
        web.setWebChromeClient(new WebChromeClient() {
            @Override public void onProgressChanged(WebView view, int value) {
                progress.setProgress(value);
                progress.setVisibility(failed || value == 100 ? View.GONE : View.VISIBLE);
            }
            @Override public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (chosen != null) chosen.onReceiveValue(null);
                chosen = callback;
                Intent picker = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*");
                try { startActivityForResult(picker, PICK_FILE); }
                catch (ActivityNotFoundException error) { chosen.onReceiveValue(null); chosen = null; }
                return true;
            }
        });
        if (Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::goBack);
        }
        if (state != null) { sharedText = state.getString("shareText"); shareId = state.getString("shareId"); }
        else readShare(getIntent());
        if (state == null || web.restoreState(state) == null) web.loadUrl(ORIGIN + "/");
    }

    private int dp(int value) { return Math.round(getResources().getDisplayMetrics().density * value); }
    private String safeUrl() { return web.getUrl() == null ? "" : web.getUrl(); }
    private boolean trusted(Uri uri) {
        return "https".equalsIgnoreCase(uri.getScheme()) && HOST.equalsIgnoreCase(uri.getHost())
                && uri.getUserInfo() == null && (uri.getPort() == -1 || uri.getPort() == 443);
    }
    private void openExternal(Uri uri) {
        if (!"https".equalsIgnoreCase(uri.getScheme()) && !"http".equalsIgnoreCase(uri.getScheme())) return;
        try { startActivity(new Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE)); }
        catch (ActivityNotFoundException error) { Toast.makeText(this, "找不到可打开链接的浏览器。", Toast.LENGTH_SHORT).show(); }
    }
    private void showOffline() {
        failed = true; web.setVisibility(View.GONE); progress.setVisibility(View.GONE); offline.setVisibility(View.VISIBLE);
    }
    private void readShare(Intent intent) {
        if (!Intent.ACTION_SEND.equals(intent.getAction()) || !"text/plain".equals(intent.getType())) return;
        CharSequence value = intent.getCharSequenceExtra(Intent.EXTRA_TEXT);
        if (value == null || value.length() == 0) return;
        if (value.length() > 12000) {
            Toast.makeText(this, "分享内容超过 12000 字，请选择较短的内容。", Toast.LENGTH_LONG).show(); return;
        }
        sharedText = value.toString(); shareId = UUID.randomUUID().toString();
        deliverShare();
    }
    private void deliverShare() {
        if (activePage == null || sharedText == null) return;
        DocumentExport.reply(activePage, "share", shareId, sharedText);
    }
    @Override protected void onNewIntent(Intent intent) { super.onNewIntent(intent); readShare(intent); }
    @Override protected void onSaveInstanceState(Bundle state) {
        super.onSaveInstanceState(state); updates.save(state); web.saveState(state); state.putString("shareText", sharedText); state.putString("shareId", shareId);
    }
    @Override protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == AppUpdates.INSTALL_SETTINGS) { updates.settingsReturned(); return; }
        Uri uri = resultCode == RESULT_OK && data != null ? data.getData() : null;
        if (requestCode == DocumentExport.SAVE_DOCUMENT) export.finish(uri);
        if (requestCode == PICK_FILE && chosen != null) {
            chosen.onReceiveValue(uri != null && "content".equals(uri.getScheme()) ? new Uri[]{uri} : null); chosen = null;
        }
    }
    @Override public void onBackPressed() { goBack(); }
    private void goBack() {
        if (failed || !trusted(Uri.parse(safeUrl()))) { finish(); return; }
        web.evaluateJavascript("(function(){const d=document.querySelector('dialog[open]');if(d){d.close();return true;}" +
                "if(document.body.classList.contains('nav-open')){document.getElementById('close-menu').click();return true;}" +
                "if(document.body.classList.contains('show-threads')){document.body.classList.remove('show-threads');return true;}return false;})()", value -> {
            if (!"true".equals(value)) { if (web.canGoBack()) web.goBack(); else finish(); }
        });
    }
    @Override protected void onStart() { super.onStart(); updates.check(false); }
    @Override protected void onPause() { super.onPause(); CookieManager.getInstance().flush(); }
    @Override protected void onDestroy() {
        if (chosen != null) chosen.onReceiveValue(null);
        updates.close(); activePage = null; web.stopLoading(); web.destroy(); export.close();
        super.onDestroy();
    }
}
