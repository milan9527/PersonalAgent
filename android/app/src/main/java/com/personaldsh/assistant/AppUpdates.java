package com.personaldsh.assistant;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.widget.ProgressBar;
import android.widget.Toast;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.IOException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

final class AppUpdates {
    static final int INSTALL_SETTINGS = 23;
    private final Activity activity;
    private final SharedPreferences prefs;
    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private boolean checking, manualCheck;
    private AlertDialog dialog;
    private AtomicBoolean download;
    private UpdatePackage awaitingPermission;

    AppUpdates(Activity activity, Bundle state) {
        this.activity = activity;
        prefs = activity.getSharedPreferences("client-updates", Activity.MODE_PRIVATE);
        if (state != null && state.containsKey("installRelease")) {
            try { awaitingPermission = new UpdatePackage(new JSONObject(state.getString("installRelease"))); }
            catch (IOException | JSONException ignored) {}
        }
    }

    void save(Bundle state) {
        if (awaitingPermission != null) {
            try { state.putString("installRelease", awaitingPermission.json().toString()); }
            catch (JSONException ignored) {}
        }
    }

    void check(boolean manual) {
        if (BuildConfig.DEBUG) {
            if (manual) message("调试版", "请使用正式版客户端接收更新。");
            return;
        }
        if (awaitingPermission != null || download != null || (dialog != null && dialog.isShowing())) return;
        long elapsed = System.currentTimeMillis() - prefs.getLong("lastCheck", 0);
        if (!manual && elapsed >= 0 && elapsed < TimeUnit.DAYS.toMillis(1)) return;
        if (manual) {
            manualCheck = true;
            Toast.makeText(activity, "正在检查客户端更新…", Toast.LENGTH_SHORT).show();
        }
        if (checking) return;
        checking = true;
        io.execute(() -> {
            try {
                UpdatePackage release = UpdatePackage.latest();
                activity.runOnUiThread(() -> checked(release));
            } catch (Exception error) {
                activity.runOnUiThread(() -> checked(null));
            }
        });
    }

    private void checked(UpdatePackage release) {
        checking = false;
        boolean manual = manualCheck;
        manualCheck = false;
        if (!alive()) return;
        if (release == null) {
            if (manual) dialog = new AlertDialog.Builder(activity).setTitle("无法检查更新").setMessage("请检查网络后重试。")
                    .setNegativeButton("关闭", null).setPositiveButton("重试", (d, w) -> { dialog = null; check(true); }).show();
            return;
        }
        prefs.edit().putLong("lastCheck", System.currentTimeMillis()).apply();
        if (release.code <= BuildConfig.VERSION_CODE) {
            if (manual) message("当前已是最新版本", "已安装 v" + BuildConfig.VERSION_NAME);
            return;
        }
        String details = "当前版本 v" + BuildConfig.VERSION_NAME;
        if (!release.notes.isEmpty()) details += "\n\n" + release.notes;
        dialog = new AlertDialog.Builder(activity).setTitle("发现新版本 v" + release.version).setMessage(details)
                .setNegativeButton("稍后", null).setPositiveButton("下载并安装", (d, w) -> prepare(release)).show();
    }

    private void prepare(UpdatePackage release) {
        if (activity.getPackageManager().canRequestPackageInstalls()) { fetch(release); return; }
        dialog = new AlertDialog.Builder(activity).setTitle("允许安装客户端更新")
                .setMessage("在系统设置中开启“允许来自此来源的应用”，返回后将继续下载并打开安装程序。")
                .setNegativeButton("取消", null).setPositiveButton("打开设置", (d, w) -> {
                    awaitingPermission = release;
                    try {
                        activity.startActivityForResult(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                Uri.parse("package:" + activity.getPackageName())), INSTALL_SETTINGS);
                    } catch (ActivityNotFoundException | SecurityException error) {
                        awaitingPermission = null;
                        message("无法打开系统设置", "请在系统的“安装未知应用”设置中允许个人助理安装更新，再次检查更新。");
                    }
                }).show();
    }

    void settingsReturned() {
        UpdatePackage release = awaitingPermission;
        awaitingPermission = null;
        if (release == null || release.code <= BuildConfig.VERSION_CODE) return;
        if (activity.getPackageManager().canRequestPackageInstalls()) fetch(release);
        else message("尚未允许安装", "需要更新时，可以再次点“检查更新”。");
    }

    private void fetch(UpdatePackage release) {
        AtomicBoolean cancelled = new AtomicBoolean();
        download = cancelled;
        ProgressBar bar = new ProgressBar(activity, null, android.R.attr.progressBarStyleHorizontal);
        bar.setMax(100);
        AlertDialog progress = new AlertDialog.Builder(activity).setTitle("正在下载 v" + release.version)
                .setView(bar).setNegativeButton("取消", (d, w) -> cancelled.set(true)).create();
        progress.setCanceledOnTouchOutside(false);
        progress.setOnCancelListener(d -> cancelled.set(true));
        dialog = progress;
        progress.show();
        io.execute(() -> {
            try {
                File apk = release.download(activity, cancelled, percent -> activity.runOnUiThread(() -> bar.setProgress(percent)));
                activity.runOnUiThread(() -> {
                    if (!finished(progress, cancelled)) return;
                    try { activity.startActivity(UpdatePackage.installIntent(activity, apk)); }
                    catch (ActivityNotFoundException | SecurityException error) {
                        message("无法启动安装程序", "请确认系统允许安装此来源的应用，再试一次。");
                    }
                });
            } catch (Exception error) {
                activity.runOnUiThread(() -> {
                    if (finished(progress, cancelled))
                        dialog = new AlertDialog.Builder(activity).setTitle("下载或校验失败")
                                .setMessage("请检查网络与可用存储空间后重试。")
                                .setNegativeButton("关闭", null).setPositiveButton("重试", (d, w) -> prepare(release)).show();
                });
            }
        });
    }

    private boolean finished(AlertDialog progress, AtomicBoolean cancelled) {
        download = null;
        if (!alive()) return false;
        progress.dismiss();
        return !cancelled.get();
    }

    private boolean alive() { return !activity.isFinishing() && !activity.isDestroyed() && !io.isShutdown(); }

    private void message(String title, String body) {
        dialog = new AlertDialog.Builder(activity).setTitle(title).setMessage(body).setPositiveButton("知道了", null).show();
    }

    void close() {
        if (download != null) download.set(true);
        if (dialog != null) dialog.dismiss();
        io.shutdownNow();
    }
}
