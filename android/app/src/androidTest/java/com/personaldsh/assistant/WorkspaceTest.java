package com.personaldsh.assistant;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Intent;
import android.content.IntentFilter;
import android.net.Uri;
import android.os.Build;
import android.os.SystemClock;
import android.provider.MediaStore;
import android.view.View;
import android.view.ViewGroup;
import android.view.MotionEvent;
import android.webkit.WebView;

import androidx.test.core.app.ActivityScenario;
import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;

import org.json.JSONObject;

import org.junit.Test;
import org.junit.runner.RunWith;

import java.io.ByteArrayOutputStream;
import java.io.FileNotFoundException;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

import static org.junit.Assert.*;

@RunWith(AndroidJUnit4.class)
public class WorkspaceTest {
    private final Instrumentation device = InstrumentationRegistry.getInstrumentation();

    private static WebView web(View v) {
        if (v instanceof WebView) return (WebView)v;
        if (v instanceof ViewGroup) {
            ViewGroup group = (ViewGroup)v;
            for (int i=0; i<group.getChildCount(); i++) {
                WebView child = web(group.getChildAt(i));
                if (child != null) return child;
            }
        }
        return null;
    }

    private String js(ActivityScenario<MainActivity> window, String script) throws Exception {
        ArrayBlockingQueue<String> result = new ArrayBlockingQueue<>(1);
        window.onActivity(a -> web(a.getWindow().getDecorView()).evaluateJavascript(script, result::offer));
        return result.poll(8, TimeUnit.SECONDS);
    }

    private void until(ActivityScenario<MainActivity> window, String condition) throws Exception {
        long deadline = SystemClock.elapsedRealtime()+150000;
        while (SystemClock.elapsedRealtime()<deadline) {
            if ("true".equals(js(window, "Boolean("+condition+")"))) return;
            SystemClock.sleep(550);
        }
        fail("Timed out waiting for "+condition);
    }

    private String string(InputStream stream) throws Exception {
        try (InputStream input = stream; ByteArrayOutputStream output = new ByteArrayOutputStream()) {
            byte[] bytes = new byte[16384]; int count;
            while ((count=input.read(bytes)) != -1) output.write(bytes,0,count);
            return output.toString("UTF-8");
        }
    }

    @Test public void launchAndUseSharedWorkspace() throws Exception {
        try (ActivityScenario<MainActivity> window = ActivityScenario.launch(MainActivity.class)) {
            until(window,"document.querySelector('#username') && !document.querySelector('#login').hidden");
            assertEquals("true",js(window,"Boolean(window.PersonalAndroid)"));
            JSONObject fixture;
            try { fixture=new JSONObject(string(device.getContext().getAssets().open("account.json"))); }
            catch (FileNotFoundException noAccount) { return; }
            js(window,"document.querySelector('#username').value="+JSONObject.quote(fixture.getString("username"))+
                    ";document.querySelector('#password').value="+JSONObject.quote(fixture.getString("password"))+
                    ";document.querySelector('#login-form').requestSubmit();void 0");
            until(window,"document.querySelector('#account-name')?.textContent==="+JSONObject.quote(fixture.getString("username")));
            String marker="ANDROID-"+System.currentTimeMillis();
            String prompt="请只回复 "+marker;
            window.onActivity(a -> a.startActivity(new Intent(a,MainActivity.class).setAction(Intent.ACTION_SEND)
                    .setType("text/plain").putExtra(Intent.EXTRA_TEXT,prompt)));
            until(window,"document.body.dataset.view==='chat' && document.querySelector('#request').value==="+JSONObject.quote(prompt));
            assertEquals("false",js(window,"document.querySelector('#chat-output').innerText.includes("+JSONObject.quote(marker)+")"));
            js(window,"document.querySelector('#send-chat').click()");
            until(window,"[...document.querySelectorAll('#chat-output .answer')].some(x=>x.innerText.includes("+JSONObject.quote(marker)+"))");
            window.recreate();
            until(window,"document.querySelector('#account-name')?.textContent==="+JSONObject.quote(fixture.getString("username")));
            js(window,"location.hash='chat'");until(window,"document.querySelector('#chat-output')?.innerText.includes("+JSONObject.quote(marker)+")");
            if (Build.VERSION.SDK_INT>=29) transferFile(window);
        }
    }

    @Test public void checkInstalledVersionFromLogin() throws Exception {
        try (ActivityScenario<MainActivity> window = ActivityScenario.launch(MainActivity.class)) {
            until(window, "document.querySelector('#login .android-update')?.pathname==='/android/check-update'"
                    + " && !document.querySelector('#login').hidden");
            tap(window, "#login .android-update");
            long end = SystemClock.elapsedRealtime() + 45000;
            while (SystemClock.elapsedRealtime() < end) {
                android.view.accessibility.AccessibilityNodeInfo root = device.getUiAutomation().getRootInActiveWindow();
                if (root != null && !root.findAccessibilityNodeInfosByText("当前已是最新版本").isEmpty()) return;
                SystemClock.sleep(250);
            }
            fail("Manual update check did not report the installed release");
        }
    }

    @Test public void verifiedDownloadIsReadableByInstallerAndRejectsWrongDigest() throws Exception {
        android.content.Context context = device.getTargetContext();
        UpdatePackage release = UpdatePackage.latest();
        assertEquals(BuildConfig.VERSION_CODE, release.code);
        assertEquals(BuildConfig.VERSION_NAME, release.version);
        File apk = release.download(context, new AtomicBoolean(), percent -> {});
        try {
            Intent intent = UpdatePackage.installIntent(context, apk);
            assertEquals(Intent.ACTION_VIEW, intent.getAction());
            assertEquals("application/vnd.android.package-archive", intent.getType());
            assertEquals("content", intent.getData().getScheme());
            assertTrue((intent.getFlags() & Intent.FLAG_GRANT_READ_URI_PERMISSION) != 0);
            try (android.os.ParcelFileDescriptor fd = context.getContentResolver().openFileDescriptor(intent.getData(), "r")) {
                assertEquals(release.bytes, fd.getStatSize());
            }
            JSONObject corrupted = release.json().put("sha256",
                    "0000000000000000000000000000000000000000000000000000000000000000");
            try {
                new UpdatePackage(corrupted).download(context, new AtomicBoolean(), percent -> {});
                fail("Digest mismatch accepted");
            } catch (IOException expected) {
                assertTrue(expected.getMessage().contains("完整性"));
            }
        } finally { apk.delete(); }
    }

    private Uri document(ContentResolver resolver, String name) {
        ContentValues info=new ContentValues();
        info.put(MediaStore.Downloads.DISPLAY_NAME,name);info.put(MediaStore.Downloads.MIME_TYPE,"text/plain");
        return resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI,info);
    }

    private void tap(ActivityScenario<MainActivity> window, String selector) throws Exception {
        String target = "document.querySelector(" + JSONObject.quote(selector) + ")";
        js(window,target + ".scrollIntoView({block:'center'});void 0");
        String coordinates = js(window,"(()=>{const r=" + target + ".getBoundingClientRect();"+
                "return {x:r.left+r.width/2,y:r.top+r.height/2,width:innerWidth}})()");
        JSONObject css = new JSONObject(coordinates);
        int[] origin = new int[2];
        int[] width = new int[1];
        window.onActivity(a -> {
            WebView view = web(a.getWindow().getDecorView());
            view.getLocationOnScreen(origin); width[0] = view.getWidth();
        });
        float scale = width[0] / (float)css.getDouble("width");
        float x = origin[0] + (float)css.getDouble("x") * scale;
        float y = origin[1] + (float)css.getDouble("y") * scale;
        long start=SystemClock.uptimeMillis();
        for(int action : new int[]{MotionEvent.ACTION_DOWN,MotionEvent.ACTION_UP}){
            MotionEvent event=MotionEvent.obtain(start,SystemClock.uptimeMillis(),action,x,y,0);
            event.setSource(android.view.InputDevice.SOURCE_TOUCHSCREEN);
            device.getUiAutomation().injectInputEvent(event,true);event.recycle();
            SystemClock.sleep(40);
        }
    }

    private Instrumentation.ActivityMonitor picker(String action, Uri selected) throws IntentFilter.MalformedMimeTypeException {
        Instrumentation.ActivityResult result=new Instrumentation.ActivityResult(Activity.RESULT_OK,new Intent().setData(selected));
        IntentFilter filter = new IntentFilter(action);
        filter.addCategory(Intent.CATEGORY_OPENABLE);
        filter.addDataType("*/*");
        return device.addMonitor(filter,result,true);
    }

    private void transferFile(ActivityScenario<MainActivity> window) throws Exception {
        ContentResolver resolver=device.getTargetContext().getContentResolver();
        String name="android-"+System.currentTimeMillis()+".txt";
        Uri source=document(resolver,name),target=document(resolver,"saved-"+name);
        String message="手机文件往返验证 Android file round trip";
        try {
            try (OutputStream bytes=resolver.openOutputStream(source)) { bytes.write(message.getBytes(StandardCharsets.UTF_8)); }
            // MediaStore reserves a URI before its backing file exists.
            try (OutputStream bytes=resolver.openOutputStream(target)) { bytes.write(0); }
            js(window,"location.hash='files'");until(window,"!document.querySelector('#file-form').hidden");
            Instrumentation.ActivityMonitor open=picker(Intent.ACTION_OPEN_DOCUMENT,source);
            try {
                tap(window,"#doc-file");
                until(window,"document.querySelector('#doc-file').files.length===1");
            } finally { device.removeMonitor(open); }
            js(window,"document.querySelector('#file-form').requestSubmit()");
            until(window,"document.querySelector('#resource-panel')?.innerText.includes("+JSONObject.quote(name)+")");
            Instrumentation.ActivityMonitor save=picker(Intent.ACTION_CREATE_DOCUMENT,target);
            try {
                js(window,"[...[...document.querySelectorAll('#resource-panel article')].find(x=>x.innerText.includes("+
                        JSONObject.quote(name)+")).querySelectorAll('button')].find(b=>b.textContent==='下载').click()");
                long end=SystemClock.elapsedRealtime()+90000;
                while (SystemClock.elapsedRealtime()<end && !message.equals(string(resolver.openInputStream(target)))) SystemClock.sleep(500);
                assertEquals(message,string(resolver.openInputStream(target)));
            } finally { device.removeMonitor(save); }
        } finally { resolver.delete(source,null,null);resolver.delete(target,null,null); }
    }
}
