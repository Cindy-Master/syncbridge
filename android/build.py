#!/usr/bin/env python3
"""打同桥安卓版的安装包。不用 Gradle，直接调安卓 SDK 里的几个工具，全程离线（第一次要下一个扫码库）。

    python android/build.py            正式版：只连 https 的中转
    python android/build.py --debug    测试版：另外允许连本机 127.0.0.1，网页可调试
    python android/build.py --publish  打好后放进电脑上同桥的数据目录（%LOCALAPPDATA%/SyncBridge/android-update），
                                       手机连上电脑时就会提示更新，不用再把安装包传到手机上；
                                       SB_ANDROID_PUBLISH 可以另指一个数据目录（测试用）

要准备：
  JDK 11 以上        用 JAVA_HOME 或 SB_JAVA_HOME 指出来
  安卓 SDK           用 ANDROID_HOME 指出来，里面要有 platforms/android-35 和 build-tools
  签名               正式版用 SB_ANDROID_KEYSTORE（.jks 文件）和 SB_ANDROID_KEYSTORE_PASS（存着密码的文件）；
                     没给就用测试签名。同一部手机上升级必须一直用同一个签名。

唯一的第三方库是 ZXing 3.5.3（Apache 2.0，认二维码用），从 Maven Central 下载并按写死的 SHA-256 核对。
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIST = HERE / "build"
ZXING = "https://repo1.maven.org/maven2/com/google/zxing/core/3.5.3/core-3.5.3.jar"
ZXING_SHA256 = "8d8064c1636fdaef7189dd9055c7d59950a8940a12f2293956446ec3c109fd82"
MIN_SDK, TARGET_SDK = "29", "34"


def run(*cmd):
    done = subprocess.run([str(c) for c in cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if done.returncode:
        sys.exit(f"失败：{Path(str(cmd[0])).name}\n{done.stdout.decode('utf-8', 'replace')}")
    return done.stdout.decode("utf-8", "replace")


def find_java():
    for home in (os.environ.get("SB_JAVA_HOME"), os.environ.get("JAVA_HOME")):
        if home and (Path(home) / "bin").is_dir():
            return Path(home) / "bin"
    found = shutil.which("javac")
    if not found:
        sys.exit("找不到 JDK：用 JAVA_HOME 或 SB_JAVA_HOME 指出来")
    return Path(found).parent


def find_sdk():
    home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not home or not (Path(home) / "platforms/android-35/android.jar").is_file():
        sys.exit("找不到安卓 SDK：用 ANDROID_HOME 指出来，里面要有 platforms/android-35")
    tools = sorted(p.parent.parent for p in (Path(home) / "build-tools").glob("*/lib/d8.jar"))
    if not tools:
        sys.exit("安卓 SDK 里没有 build-tools")
    return Path(home) / "platforms/android-35/android.jar", tools[-1]


def zxing():
    jar = HERE / "libs/zxing-core-3.5.3.jar"
    if not jar.is_file():
        jar.parent.mkdir(exist_ok=True)
        with urllib.request.urlopen(ZXING, timeout=60) as response:
            jar.write_bytes(response.read())
    if hashlib.sha256(jar.read_bytes()).hexdigest() != ZXING_SHA256:
        jar.unlink()
        sys.exit("ZXing 校验不通过，已删除，停止打包")
    return jar


def git(*args):
    try:
        return subprocess.check_output(["git", "-C", str(HERE), *args], encoding="utf-8").strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    debug = args.debug
    java, (platform, tools) = find_java(), find_sdk()
    exe = ".exe" if os.name == "nt" else ""
    version = git("rev-parse", "--short", "HEAD") or "dev"
    # 版本号按提交数递增，手机靠它判断电脑上的是不是更新的；SB_ANDROID_VERSION_CODE 可以指定（测试用）
    code = os.environ.get("SB_ANDROID_VERSION_CODE") or git("rev-list", "--count", "HEAD") or "1"
    # 安卓的打包工具不认带中文的路径：在临时目录里干活，最后把安装包拷回来。SB_ANDROID_WORK 可以另指一个纯英文目录。
    work = tempfile.mkdtemp(prefix="sb-apk-", dir=os.environ.get("SB_ANDROID_WORK"))
    try:
        apk = build(Path(work), debug, java, platform, tools, exe, version, code)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if args.publish:
        publish(apk, version, code)


def publish(apk, version, code):
    """放进电脑上同桥的数据目录：手机问 /api/app/android 就知道有新版本。先写好安装包再换说明，手机不会拿到半截的。"""
    import json
    state = Path(os.environ.get("SB_ANDROID_PUBLISH") or Path(os.environ["LOCALAPPDATA"]) / "SyncBridge")
    target = state / "android-update"
    target.mkdir(parents=True, exist_ok=True)
    data = apk.read_bytes()
    (target / "app.apk.tmp").write_bytes(data)
    os.replace(target / "app.apk.tmp", target / "app.apk")
    meta = {"versionCode": int(code), "versionName": version, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    (target / "app.json.tmp").write_text(json.dumps(meta), "utf-8")
    os.replace(target / "app.json.tmp", target / "app.json")
    print(f"已放进 {target}：版本 {version}（{code}），手机连上电脑时会提示更新")


def build(OUT, debug, java, platform, tools, exe, version, code):
    (OUT / "gen/app/syncbridge/mobile").mkdir(parents=True)
    shutil.copytree(HERE / "src", OUT / "src")
    shutil.copy(HERE / "AndroidManifest.xml", OUT / "AndroidManifest.xml")

    # 测试版才放行本机明文；正式版只认系统信任的 https
    res = OUT / "res"
    shutil.copytree(HERE / "res", res)
    (res / "xml").mkdir()
    local = '<domain-config cleartextTrafficPermitted="true"><domain>127.0.0.1</domain></domain-config>' if debug else ""
    (res / "xml/network.xml").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<network-security-config>'
        '<base-config cleartextTrafficPermitted="false"><trust-anchors><certificates src="system" /></trust-anchors></base-config>'
        f"{local}</network-security-config>\n", "utf-8")
    (OUT / "gen/app/syncbridge/mobile/BuildFlags.java").write_text(
        "package app.syncbridge.mobile;\n\nfinal class BuildFlags {\n"
        f"    static final boolean DEBUG = {'true' if debug else 'false'};\n"
        f'    static final String VERSION = "{version}{" 测试版" if debug else ""}";\n}}\n', "utf-8")

    run(tools / ("aapt2" + exe), "compile", "--dir", res, "-o", OUT / "res.zip")
    run(tools / ("aapt2" + exe), "link", "-o", OUT / "base.apk", "-I", platform, "--manifest", OUT / "AndroidManifest.xml",
        "--java", OUT / "gen", "--min-sdk-version", MIN_SDK, "--target-sdk-version", TARGET_SDK,
        "--version-code", code, "--version-name", version, OUT / "res.zip")
    sources = [*OUT.glob("src/**/*.java"), *OUT.glob("gen/**/*.java")]
    lib = OUT / "zxing.jar"
    shutil.copy(zxing(), lib)
    run(java / ("javac" + exe), "-encoding", "UTF-8", "-source", "8", "-target", "8", "-Xlint:-options", "-J-Duser.language=en",
        "-bootclasspath", os.pathsep.join([str(platform), str(tools / "core-lambda-stubs.jar")]), "-classpath", lib, "-d", OUT / "classes", *sources)
    classes = [p for p in (OUT / "classes").rglob("*.class")]
    run(java / ("java" + exe), "-cp", tools / "lib/d8.jar", "com.android.tools.r8.D8", "--release", "--lib", platform,
        "--min-api", MIN_SDK, "--output", OUT, *classes, lib)
    with zipfile.ZipFile(OUT / "base.apk", "a", zipfile.ZIP_DEFLATED) as apk:
        apk.write(OUT / "classes.dex", "classes.dex")
    run(tools / ("zipalign" + exe), "-f", "4", OUT / "base.apk", OUT / "aligned.apk")

    store, secret = os.environ.get("SB_ANDROID_KEYSTORE"), os.environ.get("SB_ANDROID_KEYSTORE_PASS")
    if debug or not (store and secret):
        store, secret = HERE / "debug.jks", HERE / "debug.pass"
        if not store.is_file():
            secret.write_text("android", "ascii")
            run(java / ("keytool" + exe), "-genkeypair", "-keystore", store, "-storepass:file", secret, "-alias", "sb",
                "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000", "-dname", "CN=SyncBridge test")
        if not debug:
            print("注意：没有指定正式签名，用的是测试签名。")
    name = f"tongqiao-{version}{'-debug' if debug else ''}.apk"
    run(java / ("java" + exe), "-jar", tools / "lib/apksigner.jar", "sign", "--ks", store, "--ks-pass", f"file:{secret}",
        "--ks-key-alias", "sb", "--out", OUT / name, OUT / "aligned.apk")
    run(java / ("java" + exe), "-jar", tools / "lib/apksigner.jar", "verify", "--min-sdk-version", MIN_SDK, OUT / name)
    DIST.mkdir(exist_ok=True)
    shutil.copy(OUT / name, DIST / name)
    print(f"好了：{DIST / name}（{(DIST / name).stat().st_size // 1024} KB）")
    return DIST / name


if __name__ == "__main__":
    main()
