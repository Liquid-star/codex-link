# Codex Link

用 Android 手机通过 SSH 接续自己 Linux 电脑上已经打开的 Codex 桌面会话。支持阅读历史、发送消息、处理审批，以及预览和保存会话文件。Codex Link 是独立的第三方客户端，复用电脑上的 Codex App。

## 连接自己的电脑

1. 在电脑上打开 Codex App。确认同一个 Linux 用户可以通过 SSH 登录，能运行 Python 3.10 或更新版本。需要 PDF 按页预览时，安装提供 `pdfinfo` 和 `pdftoppm` 的 Poppler 工具。
2. 为手机准备一把独立的 SSH 密钥，把公钥登记到该 Linux 用户。将私钥通过自己的安全渠道导入手机。若使用跳板，在两跳分别登记公钥，并准备两台 SSH 服务的主机指纹。
3. 安装 Releases 中的 Android APK（Android 8.0 及以上），打开「连接设置」，编辑「我的电脑」。选择直连并填写电脑的 SSH 地址、端口和用户名，导入私钥。首次直连时可以留空「网关主机标识」，并保持「连接预装网关」关闭。
4. 保存后连接，首次提示时对照电脑管理员提供的主机指纹。核对成功后，App 会通过 SSH 自动安装或更新用户目录里的电脑组件。电脑网关只监听本机回环地址。

例如，电脑 SSH 地址可填写 `workstation.example.invalid`，端口 `22`，用户名 `operator`。示例域名需要换成从手机可达的地址。使用第二条线路连接同一台电脑时，沿用首次连接显示的网关主机标识。

## 源码构建

使用 JDK 17、Gradle 8.11.1、Android SDK Platform 35 和 Android Build Tools 35.0.0。设置 `JAVA_HOME`、`ANDROID_HOME`，让 `gradle` 可以从终端运行。

```sh
python3 tools/package_backend.py
gradle :android:app:assembleDebug
```

调试包生成在 `android/app/build/outputs/apk/debug/app-debug.apk`。发布构建使用 `:android:app:assembleRelease`，并通过构建环境提供自己的签名。Android 应用标识为 `app.codexlink.remote`。Linux 安装目录和运行状态分别位于 `~/.local/share/codex-link-public` 和 `~/.local/state/codex-link-public`。

```sh
python3 -m unittest discover -s tests -v
for test in tests/*.cjs; do node "$test" || exit 1; done
gradle :android:app:testReleaseUnitTest :android:app:lintRelease
```

当前公开范围为 Android 和 Linux。桌面适配依赖 Codex App 的本地 IPC，升级桌面 App 后可能需要适配。请用合成会话和虚构的项目路径复现问题，再将日志或截图提交到公开议题。

## 许可证

项目自有代码采用 [MIT](LICENSE)。[第三方组件](THIRD_PARTY_NOTICES.md) 适用各自的许可证。
