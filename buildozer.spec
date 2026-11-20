[app]

# (str) Title of your application
title = AISHA

# (str) Package name
package.name = aisha

# (str) Package domain (needed for Android)
package.domain = org.aisha

# (str) Source code where the main.py lives
source.dir = .

# (list) Source files to include (let empty to include all the files)
source.include_exts = py,png,jpg,kv,atlas,html,js,css,toml

# (str) Application versioning (method 1)
version = 0.1.0

# (str) Application versioning (method 2)
version.code = 1

# (str) Minimum API level
android.minapi = 21

# (str) Android API level to use
android.api = 33

# (str) Android NDK version to use
android.ndk = 25.1.8937393

# (str) Android SDK version to use
android.sdk = 33

# (str) Android entry point
android.entrypoint = org.kivy.android.PythonActivity

# (list) Add permissions
android.permissions = INTERNET, ACCESS_NETWORK_STATE, ACCESS_WIFI_STATE

# (str) Android window theme
android.window_theme = Theme.MaterialComponents.DayNight.NoActionBar

# (str) Android window style
android.window_style = Theme.MaterialComponents.DayNight.NoActionBar

# (str) Application name
android.application_name = AISHA

# (str) Application icon
android.icon = src/aisha/assets/webui/favicon.ico

# (str) Architechtures to build
android.archs = armeabi-v7a, arm64-v8a

# (bool) Enable Java dependencies
android.add_java_deps = androidx.webkit:webkit:1.5.0

# (list) Add Java source directories
android.add_src = android_src

# (bool) Enable multi-threading for build
android.buildozer_threads = 2

[buildozer]

# (str) Log level
log_level = 2

# (int) Display warning if buildozer is run as root
warn_on_root = 1

# (str) Path to buildozer working directory
build_dir = .buildozer

# (str) Path to SDK/NDK downloads
sdk_download_dir = ~/.buildozer/android/platform

# (bool) Do not download dependencies
no_downloads = 0

[android]

# (str) Android architecture to build
arch = armeabi-v7a

# (str) Android NDK version to use
ndk = 25.1.8937393

# (str) Android API level to use
api = 33

# (str) Minimum API level
minapi = 21

# (bool) Enable multi-threading for build
buildozer_threads = 2

# (str) Android entry point
entrypoint = org.kivy.android.PythonActivity

# (list) Add permissions
permissions = INTERNET, ACCESS_NETWORK_STATE, ACCESS_WIFI_STATE

# (str) Android window theme
window_theme = Theme.MaterialComponents.DayNight.NoActionBar

# (str) Application name
application_name = AISHA

# (str) Application icon
icon = src/aisha/assets/webui/favicon.ico

# (str) Version
version = 0.1.0

# (str) Version code
version.code = 1

# (str) Add Java dependencies
add_java_deps = androidx.webkit:webkit:1.5.0

# (str) Add Java source directories
add_src = android_src
