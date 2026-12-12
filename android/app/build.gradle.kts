import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

// The web app lives in <repo>/app and is packaged unchanged; its VERSION drives the app version.
val webAppDir = rootDir.resolve("../app").normalize()
val serverPy = webAppDir.resolve("server.py")
if (!serverPy.isFile) {
    throw GradleException(
        "$serverPy not found. The APK packages the Python web app from the repository's top-level app/ folder " +
            "(next to android/). Build from a full copy of the repository, not the android/ folder alone.",
    )
}
val webVersion: String = Regex("""^VERSION\s*=\s*"([^"]+)"""", RegexOption.MULTILINE)
    .find(serverPy.readText())?.groupValues?.get(1)
    ?: error("VERSION not found in app/server.py")
// Bump for Android-only changes between web app versions (0–99).
val androidRevision = 0
// "MAJOR.MINOR" -> MAJOR*10000 + MINOR*100 + androidRevision (2.0 = 20000). The old single-number versions
// (up to 13, codes 100–1399) stay below it, so 2.0 installs as an update over them.
val versionParts = Regex("""^(\d+)(?:\.(\d+))?""").find(webVersion)?.groupValues
    ?: error("VERSION in app/server.py must look like 2.0, got $webVersion")
val majorVersion = versionParts[1].toInt()
val minorVersion = versionParts[2].ifEmpty { "0" }.toInt()
check(minorVersion < 100) { "the minor version must be below 100" }

// Release signing: android/signing/keystore.properties (created by docker/build.sh on the first build).
val signingProps = rootDir.resolve("signing/keystore.properties")
    .takeIf { it.isFile }?.let { f -> Properties().apply { f.inputStream().use { load(it) } } }

android {
    namespace = "io.github.trtk.kaonmanager"
    compileSdk = 35

    defaultConfig {
        applicationId = "io.github.trtk.kaonmanager"
        minSdk = 24
        targetSdk = 35
        versionCode = majorVersion * 10000 + minorVersion * 100 + androidRevision
        versionName = if (androidRevision == 0) webVersion else "$webVersion.$androidRevision"
        // Python 3.12 on Chaquopy is 64-bit only; x86_64 is for emulators.
        ndk { abiFilters += listOf("arm64-v8a", "x86_64") }
    }

    signingConfigs {
        if (signingProps != null) {
            create("release") {
                storeFile = rootDir.resolve("signing").resolve(signingProps.getProperty("storeFile"))
                storePassword = signingProps.getProperty("storePassword")
                keyAlias = signingProps.getProperty("keyAlias")
                keyPassword = signingProps.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("release") ?: signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }

    packaging { resources.excludes += "/META-INF/{AL2.0,LGPL2.1}" }
    // Lint still runs with `gradle lint`; it does not block the APK build.
    lint { checkReleaseBuilds = false }
}

chaquopy {
    defaultConfig {
        version = "3.12"
        // Must be the same major.minor as `version`. The Docker image has python3.12 on PATH.
        buildPython(System.getenv("BUILD_PYTHON") ?: "python3.12")
        pip {
            install("paramiko==3.5.1")
        }
    }
    sourceSets {
        getByName("main") {
            srcDir(webAppDir)   // server.py, kaon.py, ssh_shell.py, lag.py, vlan.py, static/
        }
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("androidx.activity:activity-ktx:1.9.3")
    implementation("com.google.android.material:material:1.12.0")
}
