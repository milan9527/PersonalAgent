# Android 客户端

客户端使用系统 WebView 打开生产工作区，登录、会话、文件、记忆和授权都沿用现有服务。支持 Android 8.0（API 26）及以上，请使用较新的 Android System WebView。系统分享菜单可将文字或链接放入对话草稿。文件上传和导出通过 Android 系统文件选择器授权，应用读写用户选定的文件。微软授权页和其他外部网站在系统浏览器中打开。

[下载 1.0.1 APK](https://agent.zhangwangshu.com/android/personal-assistant-1.0.1.apk)

## 本地构建

可用 Android Studio 打开本目录。命令行构建使用 JDK 17、Android SDK Platform 35 和 Build Tools 35.0.0。

```sh
./gradlew :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

调试包的应用 ID 有 `.debug` 后缀，可以与正式版同时安装。若部署到其他工作区，修改 MainActivity 的 HOST 并在对应站点部署仓库中的前端。系统文件保存与分享消息只允许该 HTTPS 来源的主页面调用。

## 发布

正式包的应用 ID 是 `com.personaldsh.assistant`。已有生产签名的 PKCS#12 和密码保存在部署账号 us-east-1 的 Secrets Manager，名称为 `personal-dsh/android-release-signing`。使用现有签名才能覆盖升级。构建环境通过 `PERSONAL_ANDROID_KEYSTORE` 指定临时密钥文件，通过 `PERSONAL_ANDROID_KEY_PASSWORD` 提供密码。密钥别名为 `personal-assistant`。

```sh
./gradlew :app:assembleRelease
apksigner verify --verbose --print-certs app/build/outputs/apk/release/app-release.apk
```

升级时递增 `app/build.gradle` 中的 versionCode 和 versionName。把签名包作为新版本对象上传到现有 S3 前端桶的 `android/` 路径，设置 MIME 为 `application/vnd.android.package-archive`。更新 `frontend/vite.config.js` 中的 `androidApk` 并发布前端。首页二维码和下载链接由同一地址生成。线上 APK 签名证书的 SHA-256 为 `f7b3e642f170e2f1cb48e4ba5fb2d89e667263f0e6bfde5a9662045db384c104`。

## 设备验收

`WorkspaceTest` 使用安装后的 WebView 验证登录页。设置 `PERSONAL_ANDROID_TEST_ASSETS` 可指向仅用于测试的目录，其中的 `account.json` 包含一次性测试账号的 username 和 password。该目录仅打入 instrumentation 测试包。测试打开真实工作区，检查系统分享待发送草稿、聊天、Activity 重建和文件往返。文件选择器的返回值由测试提供，读写使用 Android ContentResolver。设备验收使用上述发布签名配置，测试后撤销临时账号。

```sh
./gradlew :app:connectedReleaseAndroidTest
```
