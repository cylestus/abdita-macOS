# iPhone Storage Inspector

A native macOS desktop app for viewing an iPhone or iPad's available, used, and total storage through `pymobiledevice3` and `pywebview`.

## Requirements

- macOS 12 or newer
- Python 3.10 or newer
- A USB-connected iPhone/iPad, or a device reachable through usbmuxd
- Finder's "Trust" prompt accepted on the Mac

## Run from source

```bash
cd /Users/parth/iphone-storage-mac
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 main.py
```

Unlock the device before launching the inspector. If macOS asks the device to trust this computer, unlock the iPhone/iPad and tap **Trust**. For devices that have not been paired before, accept the on-device pairing dialog.

## Build a macOS app

```bash
chmod +x build_mac.sh
./build_mac.sh
```

The app bundle will be created at:

```text
dist/iPhone Storage Inspector.app
```

Open it with Finder or run:

```bash
open "dist/iPhone Storage Inspector.app"
```

## Privacy

The app reads storage and basic device metadata only. It does not copy, modify, upload, or delete user files. Device communication remains local to the Mac.

## Inspectors

- Storage breakdown for app binaries, app data/caches, photos, media, purgeable space, and system data
- Searchable and sortable installed-user-app size table with Heavy Cache indicators
- AFC folder, largest-file, and crash-log inspection
- Deep local inspection of unencrypted Finder backups and sysdiagnose archives
- Clickable AFC folder browsing with Finder export and confirmed permanent deletion
- Auto-detected latest unencrypted Finder backup
- Confirmed crash-log, folder, and accessible app-cache cleanup
