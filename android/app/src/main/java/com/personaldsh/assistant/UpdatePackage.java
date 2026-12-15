package com.personaldsh.assistant;

import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import android.os.Build;

import androidx.core.content.FileProvider;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Arrays;
import java.util.HashSet;
import java.util.concurrent.CancellationException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.IntConsumer;

final class UpdatePackage {
    final int code;
    final String version, notes, sha256;
    final long bytes;

    UpdatePackage(JSONObject json) throws JSONException, IOException {
        code = json.getInt("versionCode");
        version = json.getString("versionName");
        bytes = json.getLong("size");
        sha256 = json.getString("sha256");
        notes = json.optString("notes");
        if (code < 1 || !version.matches("[0-9]+(?:\\.[0-9]+){1,3}") || bytes <= 0 || !sha256.matches("[0-9a-f]{64}"))
            throw new IOException("更新信息格式无效。");
    }

    JSONObject json() throws JSONException {
        return new JSONObject().put("versionCode", code).put("versionName", version).put("size", bytes)
                .put("sha256", sha256).put("notes", notes);
    }

    private static HttpURLConnection connect(String path) throws IOException {
        HttpURLConnection http = (HttpURLConnection)new URL(MainActivity.ORIGIN + "/android/" + path).openConnection();
        http.setInstanceFollowRedirects(false);
        http.setUseCaches(false);
        http.setConnectTimeout(12000);
        http.setReadTimeout(20000);
        try {
            if (http.getResponseCode() != 200) throw new IOException("更新服务暂时不可用。");
            return http;
        } catch (IOException error) { http.disconnect(); throw error; }
    }

    static UpdatePackage latest() throws Exception {
        HttpURLConnection http = connect("latest.json");
        try (InputStream in = http.getInputStream(); ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[4096];
            int n;
            while ((n = in.read(buffer)) != -1) {
                if (out.size() + n > 16384) throw new IOException("更新信息过大。");
                out.write(buffer, 0, n);
            }
            return new UpdatePackage(new JSONObject(out.toString(StandardCharsets.UTF_8.name())));
        } finally { http.disconnect(); }
    }

    File download(Context context, AtomicBoolean cancelled, IntConsumer progress) throws Exception {
        File dir = new File(context.getCacheDir(), "updates");
        if (!dir.isDirectory() && !dir.mkdirs()) throw new IOException("无法保存安装包。");
        File partial = File.createTempFile("download-", ".apk", dir);
        try {
            HttpURLConnection http = connect("personal-assistant-" + version + ".apk");
            MessageDigest hash = MessageDigest.getInstance("SHA-256");
            long received = 0;
            try (InputStream in = http.getInputStream(); FileOutputStream out = new FileOutputStream(partial)) {
                byte[] buffer = new byte[32768];
                int n, last = -1;
                while ((n = in.read(buffer)) != -1) {
                    if (cancelled.get()) throw new CancellationException();
                    received += n;
                    if (received > bytes) throw new IOException("安装包大小与发布信息不符。");
                    out.write(buffer, 0, n);
                    hash.update(buffer, 0, n);
                    int percent = (int)(100.0 * received / bytes);
                    if (percent != last) { last = percent; progress.accept(percent); }
                }
            } finally { http.disconnect(); }
            StringBuilder hex = new StringBuilder();
            for (byte b : hash.digest()) hex.append(Character.forDigit((b & 255) >> 4, 16)).append(Character.forDigit(b & 15, 16));
            if (received != bytes || !sha256.contentEquals(hex)) throw new IOException("安装包完整性校验失败。");
            verifyIdentity(context, partial);
            if (cancelled.get()) throw new CancellationException();
            File apk = new File(dir, "release-" + code + ".apk");
            if (!partial.renameTo(apk)) throw new IOException("无法保存已校验的安装包。");
            return apk;
        } finally { partial.delete(); }
    }

    @SuppressWarnings("deprecation")
    private void verifyIdentity(Context context, File file) throws Exception {
        PackageManager pm = context.getPackageManager();
        int flags = Build.VERSION.SDK_INT >= 28 ? PackageManager.GET_SIGNING_CERTIFICATES : PackageManager.GET_SIGNATURES;
        PackageInfo installed = pm.getPackageInfo(context.getPackageName(), flags);
        PackageInfo next = pm.getPackageArchiveInfo(file.getAbsolutePath(), flags);
        if (next == null || !installed.packageName.equals(next.packageName) || !version.equals(next.versionName)
                || (Build.VERSION.SDK_INT >= 28 ? next.getLongVersionCode() : next.versionCode) != code)
            throw new IOException("安装包的应用或版本不匹配。");
        Signature[] expected = signers(installed), actual = signers(next);
        if (expected == null || expected.length == 0 || actual == null
                || !new HashSet<>(Arrays.asList(expected)).equals(new HashSet<>(Arrays.asList(actual))))
            throw new IOException("安装包签名与已安装的客户端不一致。");
    }

    @SuppressWarnings("deprecation")
    private static Signature[] signers(PackageInfo info) {
        if (Build.VERSION.SDK_INT >= 28) return info.signingInfo == null ? null : info.signingInfo.getApkContentsSigners();
        return info.signatures;
    }

    static Intent installIntent(Context context, File apk) {
        Uri uri = FileProvider.getUriForFile(context, context.getPackageName() + ".updates", apk);
        return new Intent(Intent.ACTION_VIEW).setDataAndType(uri, "application/vnd.android.package-archive")
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
    }
}
