# Todo add (Android quick-add)

Tiny native app to add items to the todo server fast: home-screen widget, quick-settings tile, share target. The PWA is the main app. API: `../docs/API.md`.

## Build

Needs JDK 17 and the Android SDK (platform 35, build-tools 35.0.0) in `~/Android/Sdk`. `local.properties` (not in git) has `sdk.dir=/home/you/Android/Sdk`.

```
export JAVA_HOME=<path to a JDK 17>
cd <path to the repo>/android
systemd-run --user --scope -p MemoryMax=6G -p CPUQuota=400% nice -n 10 ./gradlew testDebugUnitTest assembleDebug
./gradlew --stop
```

APK: `app/build/outputs/apk/debug/app-debug.apk`

## Install

Copy the APK to the phone and open it (allow "install unknown apps" once), or with USB debugging: `~/Android/Sdk/platform-tools/adb install -r app/build/outputs/apk/debug/app-debug.apk`

## First-time setup

Open "Todo add", enter the server URL (`https://host.tailnet.ts.net`), username and password, tap Log in. Allow notifications (used when you must log in again). Choose the list for the tile and share target under "List for the quick-settings tile and share".

## Widget, tile, share

- Widget: long-press the home screen, Widgets, "Todo add", place it, pick a list. Repeat for more lists.
- Tile: pull down quick settings, edit (pencil), drag "Todo add" in. It opens the default list chosen in the app.
- Share: share text from any app, choose "Todo add".

In the dialog: type `milk 2l @hofer` and press Enter or Add. The dialog stays open for the next item. Items are queued on the phone and sent when online.
