package com.personaldsh.assistant;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.util.Base64;
import android.webkit.MimeTypeMap;

import androidx.webkit.JavaScriptReplyProxy;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

final class DocumentExport {
    static final int SAVE_DOCUMENT = 12;
    private static final int LIMIT = 20 * 1024 * 1024;
    private final Activity activity;
    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final File stage;
    // Transfer state is owned by the single I/O worker.
    private String id, filename;
    private long expected, written;
    private FileOutputStream output;
    private JavaScriptReplyProxy waiting;

    DocumentExport(Activity activity) {
        this.activity = activity;
        stage = new File(activity.getCacheDir(), "document-export.part");
        io.execute(stage::delete);
    }

    static void reply(JavaScriptReplyProxy port, String type, String id, String message) {
        try {
            JSONObject json = new JSONObject().put("type", type).put("id", id).put("message", message);
            port.postMessage(json.toString());
        } catch (JSONException | IllegalStateException ignored) {
            // The originating page can disappear during a system picker.
        }
    }

    private void respond(JavaScriptReplyProxy port, String type, String key, String message) {
        activity.runOnUiThread(() -> reply(port, type, key, message));
    }

    void handle(JSONObject msg, JavaScriptReplyProxy port) {
        String key = msg.optString("id");
        io.execute(() -> {
            try {
                String op = msg.getString("op");
                if ("begin".equals(op)) {
                    if (id != null) {
                        respond(port, "error", key, "请先完成当前文件的保存。"); return;
                    }
                    long size = msg.getLong("size");
                    if (key.isEmpty() || key.length() > 64 || size < 0 || size > LIMIT)
                        throw new IOException("文件应在 20 MiB 以内。");
                    id = key;
                    expected = size;
                    filename = msg.getString("name").replaceAll("[\\p{Cntrl}/\\\\]", "_").trim();
                    if (filename.isEmpty()) filename = "document";
                    if (filename.length() > 180) filename = filename.substring(0, 180);
                    output = new FileOutputStream(stage);
                } else {
                    if (!key.equals(id) || output == null) {
                        respond(port, "error", key, "文件传输已结束，请重新下载。"); return;
                    }
                    if ("chunk".equals(op)) {
                        String encoded = msg.getString("data");
                        if (encoded.length() > 131072) throw new IOException("文件分块过大。");
                        byte[] part = Base64.decode(encoded, Base64.DEFAULT);
                        if (written + part.length > expected) throw new IOException("文件大小不一致。");
                        output.write(part);
                        written += part.length;
                    } else if ("finish".equals(op)) {
                        if (written != expected) throw new IOException("文件尚未传完。");
                        output.close();
                        output = null;
                        waiting = port;
                        String title = filename;
                        activity.runOnUiThread(() -> pickDestination(title));
                        return;
                    } else if ("abort".equals(op)) {
                        reset();
                    } else throw new IOException("未知文件操作。");
                }
                respond(port, "ok", key, "");
            } catch (IOException | JSONException | IllegalArgumentException error) {
                reset();
                respond(port, "error", key, "未能准备文件，请重试。");
            }
        });
    }

    private void pickDestination(String title) {
        int dot = title.lastIndexOf('.');
        String ext = dot == -1 ? "" : title.substring(dot + 1).toLowerCase(Locale.ROOT);
        String mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext);
        Intent picker = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType(mime == null ? "application/octet-stream" : mime)
                .putExtra(Intent.EXTRA_TITLE, title);
        try { activity.startActivityForResult(picker, SAVE_DOCUMENT); }
        catch (android.content.ActivityNotFoundException error) { finish(null); }
    }

    void finish(Uri destination) {
        io.execute(() -> {
            if (waiting == null) return;
            try {
                if (destination == null || !"content".equals(destination.getScheme())) {
                    respond(waiting, "error", id, "已取消保存。"); return;
                }
                try (FileInputStream input = new FileInputStream(stage);
                     OutputStream target = activity.getContentResolver().openOutputStream(destination, "wt")) {
                    if (target == null) throw new IOException();
                    byte[] buffer = new byte[65536];
                    int count;
                    while ((count = input.read(buffer)) != -1) target.write(buffer, 0, count);
                }
                respond(waiting, "ok", id, "");
            } catch (IOException | SecurityException error) {
                respond(waiting, "error", id, "无法写入所选位置。");
            } finally { reset(); }
        });
    }

    private void reset() {
        if (output != null) try { output.close(); } catch (IOException ignored) {}
        stage.delete();
        id = null; output = null; waiting = null; written = 0; expected = 0;
    }

    void pageChanged() { io.execute(this::reset); }
    void close() { io.execute(this::reset); io.shutdown(); }
}
