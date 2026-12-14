# Abdita

A macOS desktop utility to inspect iPhone storage over USB, break down System Data, browse device files, and clear app caches.
<img width="1920" height="1080" alt="image" src="https://github.com/user-attachments/assets/fa4cf59d-47ef-42e7-929c-34958e689c67" />

## Features
- **Storage Breakdown:** Separates App Binaries, App Documents & Caches, Photos, Media & Downloads, APFS Purgeable Space, and System Data.
- **Installed Apps Inspector:** Sort installed apps by cache size and clear accessible app containers or view step-by-step offload instructions.
- **AFC File Browser & Crash Logs:** Browse `/DCIM`, `/Downloads`, and `/Recordings`, open or export files directly to your Mac, and delete diagnostic crash logs.
- **Deep System Data Analysis:** Inspect unencrypted Finder backups or iOS `sysdiagnose` archives to locate hidden caches and support folders.

## Installation (macOS)
1. Download `Abdita-macOS.zip` from the [Releases](../../releases) page and unzip it.
2. Move `Abdita.app` to your **Applications** folder.
3. Because the app is unsigned, **Right-click** (or Control-click) `Abdita.app` and choose **Open** on first launch.
4. Connect your iPhone via USB, unlock it, and tap **Trust** if prompted.

## Build from Source
```bash
python3 -m venv .venv
source .venv/bin/activate
./build_mac.sh
```
