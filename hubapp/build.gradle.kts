plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// «Хаб» — новий додаток: показує саму панель хаба (усе, що є в хабі, одразу є й тут)
// плюс те, чого браузер не вміє: віджети, сповіщення у фоні, прошивка плат по USB-OTG, мікрофон.
// Окремий applicationId — ставиться поруч зі старим додатком «IoT Devices».
val keystoreFile = rootProject.file("release.keystore")
val hasReleaseKey = keystoreFile.exists() && System.getenv("KEYSTORE_PASSWORD") != null

android {
    namespace = "ua.madeisy.hub"
    compileSdk = 35

    defaultConfig {
        applicationId = "ua.madeisy.hub"
        minSdk = 26
        targetSdk = 35
        versionCode = (System.getenv("GITHUB_RUN_NUMBER")?.toIntOrNull() ?: 1)
        versionName = "1.0." + (System.getenv("GITHUB_RUN_NUMBER") ?: "dev") +
            (if (System.getenv("GITHUB_REF_NAME") == "dev") " BETA" else "")
    }

    signingConfigs {
        getByName("debug") {
            storeFile = rootProject.file("app/debug.keystore")
            storePassword = "android"
            keyAlias = "androiddebugkey"
            keyPassword = "android"
        }
        if (hasReleaseKey) {
            create("release") {
                storeFile = keystoreFile
                storePassword = System.getenv("KEYSTORE_PASSWORD")
                keyAlias = System.getenv("KEY_ALIAS") ?: "iot"
                keyPassword = System.getenv("KEY_PASSWORD") ?: System.getenv("KEYSTORE_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            signingConfig = if (hasReleaseKey) signingConfigs.getByName("release") else signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    buildFeatures {
        buildConfig = true
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    // прошивка плат через USB-OTG (CH340, CP210x, FTDI, вбудований USB ESP32-C3/S3)
    implementation("com.github.mik3y:usb-serial-for-android:3.8.1")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    testImplementation("junit:junit:4.13.2")
}
