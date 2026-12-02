import com.android.build.api.dsl.ApplicationExtension
import org.gradle.api.Plugin
import org.gradle.api.Project
import org.gradle.kotlin.dsl.configure

class AndroidApplicationConventionPlugin : Plugin<Project> {
    override fun apply(target: Project) {
        with(target) {
            pluginManager.apply("com.android.application")
            pluginManager.apply("org.jetbrains.kotlin.android")
            pluginManager.apply("org.jetbrains.kotlin.plugin.compose")
            pluginManager.apply("org.jmailen.kotlinter")
            extensions.configure<ApplicationExtension> {
                namespace = "com.notes.app"
                compileSdk = 36
                defaultConfig {
                    applicationId = "com.notes.app"
                    minSdk = 26
                    // 34, not 36: API 35+ forces edge-to-edge on apps that target 35+, and the screens draw
                    // no insets, so on an API 37 emulator NoteDetailActivity sat under the action bar and
                    // Maestro saw none of its nodes. Raising it needs inset handling in every screen first.
                    targetSdk = 34
                }
                buildTypes {
                    getByName("debug") {
                        applicationIdSuffix = ".debug"
                    }
                }
                buildFeatures { compose = true }
                compileOptions {
                    sourceCompatibility = org.gradle.api.JavaVersion.VERSION_17
                    targetCompatibility = org.gradle.api.JavaVersion.VERSION_17
                }
                testOptions { unitTests.isIncludeAndroidResources = true }
            }
            kotlinJvm17()
            allowModulesWithoutTests()
            composeDependencies()
        }
    }
}
