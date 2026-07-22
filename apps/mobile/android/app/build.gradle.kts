import java.io.FileInputStream
import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("dev.flutter.flutter-gradle-plugin")
}

android {
    namespace = "com.techspare.aipal"
    compileSdk = flutter.compileSdkVersion
    ndkVersion = flutter.ndkVersion

    compileOptions {
        isCoreLibraryDesugaringEnabled = true
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    val keystoreProperties = Properties()
    val keystorePropertiesFile = rootProject.file("key.properties")
    if (keystorePropertiesFile.exists()) {
        keystoreProperties.load(FileInputStream(keystorePropertiesFile))
    }
    fun releaseSecret(name: String, propertyName: String): String? {
        return System.getenv(name) ?: keystoreProperties.getProperty(propertyName)
    }

    val releaseStoreFilePath = releaseSecret("AIPAL_RELEASE_STORE_FILE", "storeFile")
    val releaseStorePassword = releaseSecret("AIPAL_RELEASE_STORE_PASSWORD", "storePassword")
    val releaseKeyAlias = releaseSecret("AIPAL_RELEASE_KEY_ALIAS", "keyAlias")
    val releaseKeyPassword = releaseSecret("AIPAL_RELEASE_KEY_PASSWORD", "keyPassword")
    val hasReleaseSigning = listOf(
        releaseStoreFilePath,
        releaseStorePassword,
        releaseKeyAlias,
        releaseKeyPassword,
    ).all { !it.isNullOrBlank() }

    defaultConfig {
        applicationId = "com.techspare.aipal"
        minSdk = flutter.minSdkVersion
        targetSdk = flutter.targetSdkVersion
        versionCode = flutter.versionCode
        versionName = flutter.versionName
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                storeFile = file(releaseStoreFilePath!!)
                storePassword = releaseStorePassword
                keyAlias = releaseKeyAlias
                keyPassword = releaseKeyPassword
            }
        }
    }

    buildTypes {
        release {
            signingConfig = if (hasReleaseSigning) {
                signingConfigs.getByName("release")
            } else {
                null
            }
            proguardFiles(
                getDefaultProguardFile("proguard-android-optimize.txt"),
                "proguard-rules.pro",
            )
        }
    }
}

dependencies {
    coreLibraryDesugaring("com.android.tools:desugar_jdk_libs:2.1.4")
}

flutter {
    source = "../.."
}

gradle.taskGraph.whenReady {
    val releaseRequested = allTasks.any {
        it.name.contains("Release", ignoreCase = true) ||
            it.name.contains("Bundle", ignoreCase = true)
    }
    if (releaseRequested && !hasReleaseSigning) {
        throw GradleException(
            "Release signing is missing. Provide android/key.properties or " +
                "AIPAL_RELEASE_STORE_FILE/AIPAL_RELEASE_STORE_PASSWORD/" +
                "AIPAL_RELEASE_KEY_ALIAS/AIPAL_RELEASE_KEY_PASSWORD.",
        )
    }
}
