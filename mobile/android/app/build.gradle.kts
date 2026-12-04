import java.util.Properties

// LAser 手机壳（M2）：纯 Java + 零第三方运行时依赖。
// 版本与参考工程 chat-deepseek 对齐：AGP 9.0.1 / Gradle 9.1.0（wrapper）。
plugins {
    id("com.android.application")
}

// 正式签名：从 rootProject 的 keystore.properties 读（该文件与 .jks 都已 gitignore）。
// 没有这两个文件时 release 产物不签名 —— 开发用 assembleDebug 即可。
val keystoreFile = rootProject.file("keystore.properties")
val keystore = Properties().apply {
    if (keystoreFile.isFile) keystoreFile.inputStream().use { load(it) }
}

android {
    namespace = "com.laser.mobile"
    compileSdk = 37
    buildToolsVersion = "37.0.0"

    defaultConfig {
        applicationId = "com.laser.mobile"
        minSdk = 29          // Android 10：WebView 足够新，且参考工程已验证
        targetSdk = 36
        versionCode = 10
        versionName = "0.3.7"
    }

    signingConfigs {
        if (keystoreFile.isFile) {
            create("release") {
                storeFile = file(keystore.getProperty("storeFile"))
                storePassword = keystore.getProperty("storePassword")
                keyAlias = keystore.getProperty("keyAlias")
                keyPassword = keystore.getProperty("keyPassword")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildTypes {
        debug {
            // 调试包用独立包名，能和正式包并排安装；测试本机聊天不会碰正式包数据。
            applicationIdSuffix = ".debug"
            versionNameSuffix = "-debug"
        }
        release {
            isMinifyEnabled = false
            if (keystoreFile.isFile) {
                signingConfig = signingConfigs.getByName("release")
            }
        }
    }
}

dependencies {
    // 扫码配对：CaptureActivity + 相机预览由这个库提供；没有它就只能手输配对码。
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")
    // 它的 CaptureActivity 用了 ContextCompat，但 POM 没把这个依赖带进来。
    implementation("androidx.core:core:1.13.1")
}
