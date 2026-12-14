[app]

title = Py Music
package.name = pymusic
package.domain = org.koteuka404

source.dir = android_src
source.include_exts = py,kv,png,jpg,jpeg,svg,ttf,json,txt
source.include_patterns = images/*.png, ico/*.png, ico/*.svg, *.kv, *.py, *.json
source.exclude_patterns = *.so, *.pyd, *.pyc
source.exclude_dirs = __pycache__, .git, .idea, .vscode, venv, venv311, .venv, build, bin

version = 1.0

# The current UI still uses KivyMD 1.2 APIs such as OneLineListItem,
# MDRaisedButton and MDRoundFlatButton. KivyMD 2.x removed/reworked those APIs,
# so keep the Android package on the compatible 1.2 release until the UI is migrated.
requirements = python3, kivy, kivymd==1.2.0, pillow, ffpyplayer, yt_dlp>=2025.10.0, pycryptodome, httpx, beautifulsoup4, urllib3, charset-normalizer, certifi, idna, httpcore, cryptography, h11, requests, typing_extensions, pyjnius, ffpyplayer_codecs, filetype


orientation = portrait
fullscreen = 0

icon.filename = android_src/ico/icopymusic.png

android.permissions = INTERNET,ACCESS_NETWORK_STATE,ACCESS_WIFI_STATE,WAKE_LOCK,FOREGROUND_SERVICE,MODIFY_AUDIO_SETTINGS,RECORD_AUDIO,READ_EXTERNAL_STORAGE,WRITE_EXTERNAL_STORAGE,POST_NOTIFICATIONS,READ_MEDIA_VIDEO,READ_MEDIA_IMAGES

android.api = 33
android.minapi = 21
# Current p4a develop recommends NDK 28c. NDK 25b uses an older LLVM runtime
# layout that breaks the libthorvg recipe while locating libomp.so.
android.ndk = 28c
android.ndk_api = 21
android.kivy_version = 2.3.1

android.private_storage = True
android.copy_libs = 1
android.allow_backup = True

android.entrypoint = org.koteuka404.pymusic.MediaKeyActivity
android.apptheme = @android:style/Theme.NoTitleBar
android.add_src = java_src
android.extra_manifest_application_arguments = android_media_service.xml
# Register PyMusic's existing PNG action icons as real Android drawable
# resources. Android 13 SystemUI PlaybackState.CustomAction requires a
# resource ID; an image path inside the Python/Kivy APK is not sufficient.
android.add_resources = android_src/ico/notification_repeat.png:drawable/pymusic_repeat.png, android_src/ico/notification_repeat_active.png:drawable/pymusic_repeat_active.png, android_src/ico/notification_favorite.png:drawable/pymusic_favorite.png, android_src/ico/notification_favorite_active.png:drawable/pymusic_favorite_active.png

android.archs = arm64-v8a
p4a.bootstrap = sdl2
p4a.branch = develop
# p4a develop currently pairs FFmpeg 8 with ffpyplayer 4.5.1. The upstream
# ffpyplayer recipe still enables removed libpostproc when ffpyplayer_codecs is
# requested, so use the local compatibility recipe until upstream is fixed.
p4a.local_recipes = p4a-recipes
android.gradle_options = -Xmx6144m -XX:MaxMetaspaceSize=2048m -Dfile.encoding=UTF-8 -XX:+UseG1GC

log_level = 2
warn_on_root = 1

android.env =
    SDL_AAUDIO_ENABLED=0
    SDL_AUDIODRIVER=opensl_es

android.services = audio_service:audio_service.py
