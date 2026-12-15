# Android 客户端

客户端使用系统 WebView 打开生产工作区，登录、会话、文件、记忆和授权都沿用现有服务。支持 Android 8.0（API 26）及以上，请使用较新的 Android System WebView。系统分享菜单可将文字或链接放入对话草稿。文件上传和导出通过 Android 系统文件选择器授权，应用读写用户选定的文件。微软授权页和其他外部网站在系统浏览器中打开。

[下载 1.1.0 APK](https://agent.zhangwangshu.com/android/personal-assistant-1.1.0.apk)

## 检查更新

在登录页或侧栏点「检查更新」可查看已安装的版本。客户端启动时每天自动检查一次，有新版本时显示更新说明。选择「下载并安装」，按系统提示允许此应用安装更新，再确认安装。安装前会核对 APK 大小、SHA-256、应用 ID、版本与签名。覆盖安装保留登录与本地数据。

1.0.1 用户重新打开工作区后，可以点「下载新版 Android 客户端」，由系统浏览器下载并覆盖安装。网站与助理服务的功能随线上部署更新。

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

在 `android/release.json` 递增 versionCode 和 versionName，并填写更新说明。Gradle、网站下载链接及二维码共用这份版本信息。从仓库根目录执行下列命令发布已签名的包。将 Android Build Tools 加入 PATH，使用站点所在 AWS 账号的凭据。

```sh
python deploy/publish_android.py --distribution-id "$DISTRIBUTION_ID"
```

脚本先校验签名与版本，再上传不可变的版本 APK，最后更新 `/android/latest.json` 并刷新 CloudFront 缓存。随后按项目部署流程构建并发布前端，更新首页二维码与旧客户端的下载入口。线上签名证书 SHA-256 为 `f7b3e642f170e2f1cb48e4ba5fb2d89e667263f0e6bfde5a9662045db384c104`。自建站点需同步调整原生工作区域名、Vite 中的公开下载域名和旧版下载用的 CloudFront 域名，并指定自己的签名指纹。

## 设备验收

`WorkspaceTest` 使用安装后的 WebView 验证登录页。设置 `PERSONAL_ANDROID_TEST_ASSETS` 可指向仅用于测试的目录，其中的 `account.json` 包含一次性测试账号的 username 和 password。该目录仅打入 instrumentation 测试包。测试打开真实工作区，检查系统分享待发送草稿、聊天、Activity 重建和文件往返。文件选择器的返回值由测试提供，读写使用 Android ContentResolver。更新测试需在当前版本的 APK、更新清单和网页发布后运行，覆盖登录页手动检查、正式包校验和错误摘要拒绝。设备验收使用上述发布签名配置，测试后撤销临时账号。

```sh
./gradlew :app:connectedReleaseAndroidTest
```
