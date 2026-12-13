from __future__ import annotations

import asyncio
import base64
import datetime
import enum
import errno
import inspect
import math
import os
import platform
import posixpath
import re
import sqlite3
import sys
import tarfile
import tempfile
import shutil
import subprocess
import uuid
from collections import abc
from decimal import Decimal
from pathlib import Path
from typing import Any

import webview

try:
    from pymobiledevice3 import usbmux
    from pymobiledevice3.lockdown import create_using_usbmux
except ImportError:
    usbmux = None
    create_using_usbmux = None


def run_async(value: Any) -> Any:
    if inspect.isawaitable(value):
        return asyncio.run(value)
    return value


def numeric_value(value: Any, default: int | float = 0) -> int | float:
    if value is None or isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(number):
        return default
    if number.is_integer():
        return int(number)
    return number


def nonnegative_value(value: Any) -> int | float:
    number = numeric_value(value)
    return number if number >= 0 else 0


def safe_json_value(value: Any, seen: set[int] | None = None) -> Any:
    """Convert values into JSON-compatible types for pywebview."""
    if value is None:
        return None
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None

    if seen is None:
        seen = set()

    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return {
            "encoding": "base64",
            "data": base64.b64encode(raw).decode("ascii"),
        }
    if isinstance(value, enum.Enum):
        return safe_json_value(value.value, seen)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)

    value_id = id(value)
    if value_id in seen:
        return "<recursive>"

    if isinstance(value, abc.Mapping):
        seen.add(value_id)
        result: dict[str, Any] = {}
        try:
            for key, item in value.items():
                safe_key = safe_json_value(key, seen)
                if isinstance(safe_key, (dict, list)):
                    safe_key = str(safe_key)
                elif safe_key is None:
                    safe_key = "null"
                else:
                    safe_key = str(safe_key)
                result[safe_key] = safe_json_value(item, seen)
        finally:
            seen.remove(value_id)
        return result

    if isinstance(value, (list, tuple)):
        seen.add(value_id)
        try:
            return [safe_json_value(item, seen) for item in value]
        finally:
            seen.remove(value_id)
    if isinstance(value, (set, frozenset)):
        items = [safe_json_value(item, seen) for item in value]
        return sorted(items, key=lambda item: str(item))

    if hasattr(value, "__dict__"):
        seen.add(value_id)
        try:
            return safe_json_value(vars(value), seen)
        except (TypeError, ValueError):
            return str(value)
        finally:
            seen.remove(value_id)

    try:
        return str(value)
    except Exception:
        return "<non-serializable>"


def normalize_disk_usage(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    normalized: dict[str, Any] = {}
    for key, item in value.items():
        safe_key = safe_json_value(key)
        if not isinstance(safe_key, str):
            safe_key = str(safe_key)
        if isinstance(item, dict):
            normalized[safe_key] = normalize_disk_usage(item)
        elif isinstance(item, (list, tuple)):
            normalized[safe_key] = [
                numeric_value(entry) if isinstance(entry, (str, int, float)) and entry is not None
                else safe_json_value(entry)
                for entry in item
            ]
        elif item is None:
            normalized[safe_key] = 0
        else:
            normalized[safe_key] = (
                numeric_value(item)
                if isinstance(item, (str, int, float, bool))
                else safe_json_value(item)
            )
    return normalized


def format_bytes(value: Any) -> str:
    size = float(nonnegative_value(value))
    if size == 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    unit = 0
    while size >= 1000 and unit < len(units) - 1:
        size /= 1000
        unit += 1
    if unit == 0:
        return f"{int(size)} B"
    return f"{size:.1f} {units[unit]}"


def category_from_usage(disk_usage: dict[str, Any], device_info: dict[str, Any]) -> list[dict[str, Any]]:
    names = {
        "TotalSystemUsage": "System",
        "System": "System",
        "Apps": "Apps",
        "Camera": "Photos",
        "PhotoLibrary": "Photos",
        "Podcasts": "Podcasts",
        "Music": "Music",
        "Audiobooks": "Audiobooks",
        "Books": "Books",
        "Documents": "Documents",
        "Data": "Other",
        "NAND": "Other",
    }
    categories: list[dict[str, Any]] = []

    for key, label in names.items():
        value = nonnegative_value(disk_usage.get(key))
        if value > 0:
            categories.append({"name": label, "bytes": numeric_value(value), "display": format_bytes(value)})

    if not categories:
        total = nonnegative_value(device_info.get("total"))
        used = nonnegative_value(device_info.get("used_bytes"))
        if used > 0:
            categories = [{"name": "Used storage", "bytes": used, "display": format_bytes(used)}]
            if total > used:
                categories.append(
                    {"name": "Available", "bytes": total - used, "display": format_bytes(total - used)}
                )
    return categories


def breakdown_from_usage(
    disk_usage: dict[str, Any],
    used: int | float,
    afc_folders: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    afc_folders = afc_folders or {}
    app_binaries = sum(
        nonnegative_value(disk_usage.get(key))
        for key in ("StaticDiskUsage",)
    )
    app_documents = sum(
        nonnegative_value(disk_usage.get(key))
        for key in ("DynamicDiskUsage",)
    )

    if app_binaries == 0:
        app_binaries = sum(
            nonnegative_value(app.get("StaticDiskUsage"))
            for app in disk_usage.get("Apps", [])
            if isinstance(app, dict)
        )
    if app_documents == 0:
        app_documents = sum(
            nonnegative_value(app.get("DynamicDiskUsage"))
            for app in disk_usage.get("Apps", [])
            if isinstance(app, dict)
        )

    photo_usage = nonnegative_value(disk_usage.get("PhotoUsage"))
    dcim = nonnegative_value(afc_folders.get("DCIM"))
    photos = max(photo_usage, dcim)

    media_usage = nonnegative_value(disk_usage.get("MediaCacheUsage"))
    media_usage += sum(
        nonnegative_value(afc_folders.get(key))
        for key in ("Downloads", "Recordings")
    )
    purgeable = max(
        nonnegative_value(disk_usage.get("TotalDataAvailable"))
        - nonnegative_value(disk_usage.get("AmountDataAvailable")),
        0,
    )
    purgeable = max(purgeable, 0)

    breakdown = [
        ("App Binaries", app_binaries),
        ("App Documents & Data / Caches", app_documents),
        ("Photos & Camera Roll", photos),
        ("Media & Downloads", media_usage),
        ("Purgeable Space", purgeable),
    ]
    used_value = nonnegative_value(used)
    accounted = sum(nonnegative_value(value) for _label, value in breakdown)
    remaining = max(used_value - accounted, 0)
    reserved = nonnegative_value(disk_usage.get("AmountDataReserved"))
    iOS_system_partition = nonnegative_value(disk_usage.get("TotalSystemCapacity"))
    total_system_data = remaining
    breakdown.append(("System Data (USB Estimate)", total_system_data))
    return [
        {
            "name": label,
            "bytes": int(nonnegative_value(value)),
            "display": format_bytes(value),
            "sealed_system_partition": (
                int(iOS_system_partition)
                if label == "System Data (USB Estimate)"
                else 0
            ),
            "sealed_system_partition_display": (
                format_bytes(iOS_system_partition)
                if label == "System Data (USB Estimate)"
                else "0 B"
            ),
            "subdetails": (
                [
                    {"name": "System & Apple Built-in Apps", "bytes": 0, "display": "0 B"},
                    {"name": "iOS Reserved Buffer & VM Swap", "bytes": int(reserved), "display": format_bytes(reserved)},
                    {"name": "Crash & Diagnostic Logs", "bytes": 0, "display": "0 B"},
                    {
                        "name": "Unattributed OS / Spotlight / Update Caches",
                        "bytes": max(0, int(total_system_data) - int(reserved)),
                        "display": format_bytes(max(0, int(total_system_data) - int(reserved))),
                    },
                ]
                if label == "System Data (USB Estimate)"
                else []
            ),
        }
        for label, value in breakdown
    ]


class StorageInspector:
    def __init__(self) -> None:
        self.window: webview.Window | None = None
        self.selected_serial: str | None = None

    def list_devices(self) -> dict[str, Any]:
        if usbmux is None:
            return {"ok": False, "error": "pymobiledevice3 is not installed.", "devices": []}
        try:
            devices = run_async(usbmux.list_devices())
            result = []
            for device in devices:
                serial = getattr(device, "serial", None) or getattr(device, "identifier", None)
                if serial:
                    result.append(
                        {
                            "serial": str(serial),
                            "name": str(getattr(device, "name", "") or "iPhone"),
                            "connection": str(getattr(device, "connection_type", "USB")),
                        }
                    )
            if not result:
                return {
                    "ok": True,
                    "devices": [],
                    "message": "No iPhone or iPad found. Connect the device, unlock it, and trust this Mac.",
                }
            return {"ok": True, "devices": result}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "devices": []}

    def inspect_storage(self, serial: str = "") -> dict[str, Any]:
        if create_using_usbmux is None:
            return {"ok": False, "error": "pymobiledevice3 is not installed."}

        serial = serial or self.selected_serial

        async def inspect_async() -> dict[str, Any]:
            client = await create_using_usbmux(serial=serial or None)
            try:
                all_values = await client.get_value()
                try:
                    disk_usage = await client.get_value(domain="com.apple.disk_usage")
                except Exception:
                    disk_usage = {}
                if not isinstance(disk_usage, dict):
                    disk_usage = {}
                if not isinstance(all_values, dict):
                    all_values = {}
                disk_usage = normalize_disk_usage(disk_usage)

                total = nonnegative_value(disk_usage.get("TotalDiskCapacity"))
                if total == 0:
                    total = nonnegative_value(disk_usage.get("TotalDataCapacity"))
                if total == 0:
                    total = nonnegative_value(all_values.get("TotalDiskCapacity"))
                if total == 0:
                    disk_usage_fallback = disk_usage.get("DiskUsage")
                    if isinstance(disk_usage_fallback, dict):
                        total = nonnegative_value(disk_usage_fallback.get("TotalDiskCapacity"))

                available = nonnegative_value(disk_usage.get("AmountDataAvailable"))
                if available == 0:
                    available = nonnegative_value(disk_usage.get("TotalDataAvailable"))
                if available == 0:
                    available = nonnegative_value(disk_usage.get("TotalSystemAvailable"))
                if available == 0:
                    available = nonnegative_value(all_values.get("AmountDataAvailable"))
                if available == 0:
                    available = nonnegative_value(all_values.get("TotalDataAvailable"))
                if available == 0:
                    available = nonnegative_value(all_values.get("TotalSystemAvailable"))

                used = max(total - available, 0)
                purgeable_bytes = max(
                    nonnegative_value(disk_usage.get("TotalDataAvailable"))
                    - nonnegative_value(disk_usage.get("AmountDataAvailable")),
                    0,
                )
                total_system_capacity = nonnegative_value(disk_usage.get("TotalSystemCapacity"))

                device_info = {
                    "name": str(safe_json_value(all_values.get("DeviceName")) or "iPhone"),
                    "model": str(safe_json_value(all_values.get("ProductType")) or "iPhone"),
                    "version": str(safe_json_value(all_values.get("ProductVersion")) or "Unknown"),
                    "serial": str(safe_json_value(all_values.get("UniqueDeviceID")) or serial or "Unknown"),
                    "capacity": format_bytes(total),
                    "available": format_bytes(available),
                    "used": format_bytes(used),
                    "total": total,
                    "total_disk_capacity": int(nonnegative_value(disk_usage.get("TotalDiskCapacity"))),
                    "amount_data_reserved": int(nonnegative_value(disk_usage.get("AmountDataReserved"))),
                    "total_system_capacity": int(total_system_capacity),
                    "purgeable_bytes": int(purgeable_bytes),
                    "used_bytes": used,
                }
                device_info["categories"] = category_from_usage(disk_usage, device_info)
                device_info["breakdown"] = breakdown_from_usage(disk_usage, used)
                return {
                    "ok": True,
                    "device": safe_json_value(device_info),
                    "usage": safe_json_value(disk_usage),
                }
            finally:
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            result = run_async(inspect_async())
            if result.get("ok"):
                self.selected_serial = serial
            return result
        except Exception as exc:
            message = str(exc)
            if "Pair" in message or "pair" in message:
                message += " Unlock the device and accept the Trust This Computer / pairing prompt."
            return {"ok": False, "error": message}

    def scan_apps(self, serial: str = "") -> dict[str, Any]:
        serial = serial or self.selected_serial

        async def scan_async() -> dict[str, Any]:
            from pymobiledevice3.services.installation_proxy import InstallationProxyService

            client = await create_using_usbmux(serial=serial or None)
            try:
                proxy = InstallationProxyService(client)
                apps = await proxy.get_apps(application_type="User", calculate_sizes=True)
                try:
                    system_apps = await proxy.get_apps(application_type="System", calculate_sizes=True)
                except Exception:
                    system_apps = {}
                rows: list[dict[str, Any]] = []
                app_binaries = 0
                app_documents = 0
                system_app_size = 0
                for bundle_id, data in system_apps.items():
                    if isinstance(data, dict):
                        system_app_size += int(nonnegative_value(data.get("StaticDiskUsage")))
                        system_app_size += int(nonnegative_value(data.get("DynamicDiskUsage")))
                for bundle_id, data in apps.items():
                    if not isinstance(data, dict):
                        continue
                    static_size = int(nonnegative_value(data.get("StaticDiskUsage")))
                    dynamic_size = int(nonnegative_value(data.get("DynamicDiskUsage")))
                    total = static_size + dynamic_size
                    app_binaries += static_size
                    app_documents += dynamic_size
                    name = (
                        data.get("CFBundleDisplayName")
                        or data.get("CFBundleName")
                        or data.get("CFBundleExecutable")
                        or str(bundle_id).split(".")[-1]
                    )
                    icon = data.get("CFBundleIconFile") or data.get("CFBundleIconName")
                    if isinstance(icon, (list, tuple)):
                        icon = icon[0] if icon else None
                    can_clear_container = False
                    if heavy_cache := dynamic_size > 500 * 1024 * 1024:
                        try:
                            from pymobiledevice3.services.house_arrest import HouseArrestService
                            container = await HouseArrestService.create(client, str(bundle_id), documents_only=False)
                            try:
                                container_size = int(nonnegative_value(
                                    (await container.get_size_of_path_contents("/")).get("st_size")
                                ))
                                can_clear_container = container_size > 0
                            finally:
                                close_container = getattr(container, "aclose", None)
                                if close_container:
                                    await close_container()
                                else:
                                    await container.close()
                        except Exception:
                            can_clear_container = False
                    rows.append(
                        {
                            "name": str(safe_json_value(name)),
                            "bundle_id": str(bundle_id),
                            "icon": str(safe_json_value(icon)) if icon is not None else None,
                            "app_size": static_size,
                            "app_size_display": format_bytes(static_size),
                            "data_size": dynamic_size,
                            "data_size_display": format_bytes(dynamic_size),
                            "total": total,
                            "total_display": format_bytes(total),
                            "heavy_cache": dynamic_size > 500 * 1024 * 1024,
                            "can_clear_container": can_clear_container,
                            "how_to_clear": (
                                "On iPhone: open Settings, tap General, tap iPhone Storage, "
                                "select this app, then tap Offload App. "
                                "For app-owned downloads or cache, open the app's settings "
                                "and use its Clear Cache or Downloaded Media option."
                            ),
                        }
                    )
                rows.sort(key=lambda row: row["data_size"], reverse=True)
                return {
                    "ok": True,
                    "apps": safe_json_value(rows),
                    "totals": {
                        "app_binaries": app_binaries,
                        "app_documents": app_documents,
                        "system_apps": system_app_size,
                    },
                }
            finally:
                close = getattr(proxy, "aclose", None) if "proxy" in locals() else None
                if close:
                    await close()
                else:
                    close = getattr(client, "close", None)
                    if close:
                        await close()

        try:
            return run_async(scan_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc), "apps": [], "totals": {}}

    def scan_folders_and_crashes(self, serial: str = "") -> dict[str, Any]:
        serial = serial or self.selected_serial

        async def scan_async() -> dict[str, Any]:
            from pymobiledevice3.services.afc import AfcService
            from pymobiledevice3.services.crash_reports import CrashReportsManager

            client = await create_using_usbmux(serial=serial or None)
            afc: Any = None
            crash: CrashReportsManager | None = None
            try:
                afc = AfcService(client)
                folder_rows: list[dict[str, Any]] = []
                folder_sizes: dict[str, int] = {}
                largest_files: list[dict[str, Any]] = []
                seen_files = 0

                for folder in (
                    "/DCIM",
                    "/Downloads",
                    "/Recordings",
                    "/iTunes_Control",
                    "/Books",
                    "/Podcasts",
                ):
                    size = 0
                    try:
                        result = await afc.get_size_of_path_contents(folder)
                        size = int(nonnegative_value(result.get("st_size")))
                    except Exception:
                        pass
                    folder_sizes[folder.lstrip("/")] = size
                    folder_rows.append(
                        {
                            "path": folder,
                            "size": size,
                            "display": format_bytes(size),
                        }
                    )

                    try:
                        async for dirpath, dirnames, filenames in afc.walk(folder):
                            dirnames[:] = dirnames[:40]
                            for filename in filenames[:100]:
                                if seen_files >= 500:
                                    break
                                seen_files += 1
                                full_path = f"{dirpath.rstrip('/')}/{filename}"
                                try:
                                    stat = await afc.stat(full_path)
                                    file_size = int(nonnegative_value(stat.get("st_size")))
                                except Exception:
                                    continue
                                largest_files.append(
                                    {
                                        "path": full_path,
                                        "size": file_size,
                                        "display": format_bytes(file_size),
                                    }
                                )
                    except Exception:
                        pass

                largest_files.sort(key=lambda item: item["size"], reverse=True)
                largest_files = largest_files[:50]

                crash_count = 0
                crash_size = 0
                crash_entries: list[str] = []
                try:
                    crash = CrashReportsManager(client)
                    entries = await crash.ls("/", depth=-1)
                    for entry in entries:
                        if entry == "/" or entry.endswith("/"):
                            continue
                        crash_entries.append(str(entry))
                        try:
                            stat = await crash.afc.stat(entry)
                            if str(stat.get("st_ifmt", "")).upper() == "S_IFDIR":
                                continue
                            crash_size += int(nonnegative_value(stat.get("st_size")))
                            crash_count += 1
                        except Exception:
                            crash_count += 1
                except Exception:
                    pass

                return {
                    "ok": True,
                    "folders": safe_json_value(folder_rows),
                    "folder_sizes": safe_json_value(folder_sizes),
                    "largest_files": safe_json_value(largest_files),
                    "crashes": {
                        "count": crash_count,
                        "size": crash_size,
                        "display": format_bytes(crash_size),
                    },
                }
            finally:
                if crash is not None:
                    await crash.aclose()
                elif afc is not None:
                    close = getattr(afc, "aclose", None)
                    if close:
                        await close()
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            return run_async(scan_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def browse_afc_folder(self, serial: str = "", path: str = "/") -> dict[str, Any]:
        serial = serial or self.selected_serial
        if not path.startswith("/"):
            path = "/" + path

        async def browse_async() -> dict[str, Any]:
            from pymobiledevice3.services.afc import AfcService

            client = await create_using_usbmux(serial=serial or None)
            afc: Any = None
            try:
                afc = AfcService(client)
                folders: list[dict[str, Any]] = []
                files: list[dict[str, Any]] = []
                for name in await afc.listdir(path):
                    if name in ("", ".", ".."):
                        continue
                    full_path = posixpath.join(path, name)
                    try:
                        stat = await afc.stat(full_path)
                        is_dir = str(stat.get("st_ifmt", "")).upper() == "S_IFDIR"
                        size = int(nonnegative_value(stat.get("st_size")))
                        modified = safe_json_value(stat.get("st_mtime"))
                    except Exception:
                        is_dir = False
                        size = 0
                        modified = None
                    if is_dir:
                        try:
                            size_result = await afc.get_size_of_path_contents(full_path)
                            size = int(nonnegative_value(size_result.get("st_size")))
                        except Exception:
                            pass
                        folders.append({
                            "name": name,
                            "path": full_path,
                            "size": size,
                            "display": format_bytes(size),
                            "modified": modified,
                        })
                    else:
                        files.append({
                            "name": name,
                            "path": full_path,
                            "size": size,
                            "display": format_bytes(size),
                            "modified": modified,
                        })
                folders.sort(key=lambda item: item["name"].lower())
                files.sort(key=lambda item: item["size"], reverse=True)
                return {
                    "ok": True,
                    "path": path,
                    "folders": safe_json_value(folders),
                    "files": safe_json_value(files),
                }
            finally:
                if afc is not None:
                    close = getattr(afc, "aclose", None)
                    if close:
                        await close()
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            return run_async(browse_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc), "path": path, "folders": [], "files": []}

    def export_afc_file(self, serial: str = "", path: str = "") -> dict[str, Any]:
        serial = serial or self.selected_serial
        if not path.startswith("/"):
            return {"ok": False, "error": "Invalid iPhone file path."}

        async def export_async() -> dict[str, Any]:
            from pymobiledevice3.services.afc import AfcService

            client = await create_using_usbmux(serial=serial or None)
            afc: Any = None
            try:
                afc = AfcService(client)
                destination = Path(tempfile.mkdtemp(prefix="iPhone-Export-")) / Path(path).name
                await afc.pull(path, str(destination), progress_bar=False)
                if not destination.is_file():
                    return {"ok": False, "error": "The file could not be exported."}
                subprocess.run(["open", "-R", str(destination)], check=False)
                return {"ok": True, "path": str(destination), "name": destination.name}
            finally:
                if afc is not None:
                    close = getattr(afc, "aclose", None)
                    if close:
                        await close()
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            return run_async(export_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_afc_file(self, serial: str = "", path: str = "") -> dict[str, Any]:
        serial = serial or self.selected_serial
        if not path.startswith("/"):
            return {"ok": False, "error": "Invalid iPhone file path."}

        async def open_async() -> dict[str, Any]:
            from pymobiledevice3.services.afc import AfcService

            client = await create_using_usbmux(serial=serial or None)
            afc: Any = None
            try:
                afc = AfcService(client)
                destination = Path(tempfile.mkdtemp(prefix="iPhone-Open-")) / Path(path).name
                await afc.pull(path, str(destination), progress_bar=False)
                if not destination.is_file():
                    return {"ok": False, "error": "The file could not be opened."}
                subprocess.run(["open", str(destination)], check=False)
                return {"ok": True, "path": str(destination), "name": destination.name}
            finally:
                if afc is not None:
                    close = getattr(afc, "aclose", None)
                    if close:
                        await close()
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            return run_async(open_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_afc_items(self, serial: str = "", paths: list[str] | None = None) -> dict[str, Any]:
        serial = serial or self.selected_serial
        paths = [path for path in (paths or []) if isinstance(path, str) and path.startswith("/")]
        if not paths:
            return {"ok": False, "error": "No items were selected."}

        async def delete_async() -> dict[str, Any]:
            from pymobiledevice3.services.afc import AfcService

            client = await create_using_usbmux(serial=serial or None)
            afc: Any = None
            deleted: list[str] = []
            try:
                afc = AfcService(client)
                for path in paths:
                    try:
                        failures = await afc.rm(path, force=True)
                        if not failures:
                            deleted.append(path)
                    except Exception:
                        continue
                return {"ok": True, "deleted": safe_json_value(deleted)}
            finally:
                if afc is not None:
                    close = getattr(afc, "aclose", None)
                    if close:
                        await close()
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            return run_async(delete_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_app_caches(self, serial: str = "", bundle_id: str = "") -> dict[str, Any]:
        serial = serial or self.selected_serial
        if not bundle_id:
            return {"ok": False, "error": "No app was selected."}

        async def delete_async() -> dict[str, Any]:
            from pymobiledevice3.services.house_arrest import HouseArrestService

            client = await create_using_usbmux(serial=serial or None)
            container: Any = None
            deleted: list[str] = []
            try:
                container = await HouseArrestService.create(client, bundle_id, documents_only=False)
                for path in ("/Library/Caches", "/tmp", "/Caches", "/Documents/Downloads"):
                    try:
                        if await container.isdir(path):
                            failures = await container.rm(path, force=True)
                            if not failures:
                                deleted.append(path)
                    except Exception:
                        continue
                return {"ok": True, "bundle_id": bundle_id, "deleted": safe_json_value(deleted)}
            finally:
                if container is not None:
                    close = getattr(container, "aclose", None)
                    if close:
                        await close()
                    else:
                        await container.close()
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            return run_async(delete_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_crash_logs(self, serial: str = "") -> dict[str, Any]:
        serial = serial or self.selected_serial

        async def delete_async() -> dict[str, Any]:
            from pymobiledevice3.services.crash_reports import CrashReportsManager

            client = await create_using_usbmux(serial=serial or None)
            crash: CrashReportsManager | None = None
            try:
                crash = CrashReportsManager(client)
                await crash.clear("/")
                return {"ok": True, "message": "Crash reports deleted."}
            finally:
                if crash is not None:
                    await crash.aclose()
                close = getattr(client, "close", None)
                if close:
                    await close()

        try:
            return run_async(delete_async())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def auto_detect_latest_backup(self) -> dict[str, Any]:
        base = Path.home() / "Library" / "Application Support" / "MobileSync" / "Backup"
        candidates: list[tuple[float, Path]] = []
        try:
            if not base.is_dir():
                return {
                    "ok": False,
                    "needs_selection": True,
                    "directory": str(base),
                    "message": "No Finder backup folder was found. Choose it in the folder picker.",
                }
            for backup_dir in base.iterdir():
                manifest = backup_dir / "Manifest.db"
                if manifest.is_file():
                    candidates.append((manifest.stat().st_mtime, backup_dir))
        except PermissionError as exc:
            if getattr(exc, "errno", None) in (errno.EPERM, errno.EACCES):
                return {
                    "ok": False,
                    "permission_required": True,
                    "needs_selection": True,
                    "directory": str(base),
                    "message": "macOS did not allow direct backup-folder access. Select the backup folder below to grant read access.",
                }
            return {"ok": False, "error": f"Could not scan Finder backups: {exc}"}
        except OSError as exc:
            if getattr(exc, "errno", None) in (errno.EPERM, errno.EACCES):
                return {
                    "ok": False,
                    "permission_required": True,
                    "needs_selection": True,
                    "directory": str(base),
                    "message": "macOS did not allow direct backup-folder access. Select the backup folder below to grant read access.",
                }
            return {"ok": False, "error": f"Could not scan Finder backups: {exc}"}
        if not candidates:
            return {"ok": False, "error": "No backup containing Manifest.db was found."}
        newest = max(candidates, key=lambda item: item[0])[1]
        return {"ok": True, "cancelled": False, "path": str(newest), "automatic": True}

    def delete_finder_backup(self, path: str) -> dict[str, Any]:
        selected = Path(path).expanduser()
        base = Path.home() / "Library" / "Application Support" / "MobileSync" / "Backup"
        try:
            selected.resolve().relative_to(base.resolve())
        except (ValueError, OSError):
            return {"ok": False, "error": "Only Finder backups inside MobileSync/Backup can be deleted."}
        if not selected.is_dir():
            return {"ok": False, "error": "The selected backup no longer exists."}
        try:
            shutil.rmtree(selected)
            return {"ok": True, "message": "Temporary Finder backup deleted."}
        except Exception as exc:
            return {"ok": False, "error": f"Could not delete the backup: {exc}"}

    def open_full_disk_access_settings(self) -> dict[str, Any]:
        try:
            subprocess.run(
                ["open", "x-apple.systempreferences:com.apple.preference.security"],
                check=False,
            )
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def choose_deep_data_path(self, directory: str = "") -> dict[str, Any]:
        if self.window is None:
            return {"ok": False, "error": "No file picker window is available."}
        try:
            dialog = getattr(self.window, "create_file_dialog", None)
            if dialog is None:
                return {"ok": False, "error": "This pywebview build does not support file dialogs."}
            start_directory = Path(directory).expanduser() if directory else Path.home()
            if not start_directory.is_dir():
                start_directory = Path.home()
            paths = dialog(
                webview.FileDialog.FOLDER,
                allow_multiple=False,
                directory=str(start_directory),
            )
            if not paths:
                return {"ok": True, "cancelled": True, "path": None}
            selected = paths[0]
            return {"ok": True, "cancelled": False, "path": str(selected)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def choose_deep_data_file(self) -> dict[str, Any]:
        if self.window is None:
            return {"ok": False, "error": "No file picker window is available."}
        try:
            dialog = getattr(self.window, "create_file_dialog", None)
            if dialog is None:
                return {"ok": False, "error": "This pywebview build does not support file dialogs."}
            paths = dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=("Tar archives (*.tar.gz)", "All files (*.*)"),
                directory=str(Path.home()),
            )
            if not paths:
                return {"ok": True, "cancelled": True, "path": None}
            return {"ok": True, "cancelled": False, "path": str(paths[0])}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def inspect_deep_data(self, path: str) -> dict[str, Any]:
        if not path:
            return {"ok": False, "error": "No path was selected."}
        selected = Path(path).expanduser()
        if not selected.exists():
            return {"ok": False, "error": "The selected path does not exist."}
        if selected.is_dir():
            return self._inspect_unencrypted_backup(selected)
        if selected.is_file() and (selected.name.endswith(".tar.gz") or tarfile.is_tarfile(selected)):
            return self._inspect_sysdiagnose_archive(selected)
        return {"ok": False, "error": "Select a Finder backup folder or a sysdiagnose .tar.gz archive."}

    def _inspect_unencrypted_backup(self, backup_dir: Path) -> dict[str, Any]:
        manifest = backup_dir / "Manifest.db"
        if not manifest.is_file():
            return {"ok": False, "error": "Manifest.db was not found in the selected Finder backup folder."}
        try:
            connection = sqlite3.connect(f"file:{manifest}?mode=ro", uri=True)
            connection.row_factory = sqlite3.Row
            table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND lower(name)='files'"
            ).fetchone()
            if table is None:
                connection.close()
                return {"ok": False, "error": "The backup database does not contain a Files table."}
            rows = connection.execute(
                "SELECT fileID, relativePath FROM Files "
                "WHERE relativePath IS NOT NULL "
                "AND (relativePath LIKE 'Library/Caches/%' "
                "OR relativePath LIKE 'Library/Application Support/%' "
                "OR relativePath LIKE 'tmp/%')"
            ).fetchall()
            connection.close()

            aggregates: dict[str, int] = {}
            prefixes = (
                ("Library/Caches", "Library/Caches"),
                ("Library/Application Support", "Application Support"),
                ("tmp", "tmp"),
            )
            for row in rows:
                relative_path = str(row["relativePath"] or "")
                prefix_match = next(
                    ((needle, display) for needle, display in prefixes if relative_path.startswith(needle + "/")),
                    None,
                )
                if prefix_match is None:
                    continue
                needle, matched_prefix = prefix_match
                remainder = relative_path[len(needle):].strip("/")
                folder_name = remainder.split("/", 1)[0] if remainder else matched_prefix
                folder_key = f"{matched_prefix}/{folder_name}" if remainder else matched_prefix

                file_id = str(row["fileID"] or "")
                size = 0
                candidates = [
                    backup_dir / file_id,
                    backup_dir / file_id[:2] / file_id,
                ]
                for candidate in candidates:
                    if candidate.is_file():
                        try:
                            size = candidate.stat().st_size
                        except OSError:
                            size = 0
                        break
                aggregates[folder_key] = aggregates.get(folder_key, 0) + size

            result = [
                {
                    "path": path,
                    "size": int(size),
                    "display": format_bytes(size),
                }
                for path, size in aggregates.items()
            ]
            result.sort(key=lambda item: item["size"], reverse=True)
            return {"ok": True, "kind": "backup", "folders": safe_json_value(result[:50])}
        except Exception as exc:
            return {"ok": False, "error": f"Could not inspect the Finder backup: {exc}"}

    def _inspect_sysdiagnose_archive(self, archive: Path) -> dict[str, Any]:
        directories: dict[str, int] = {}
        line_count = 0
        try:
            with tarfile.open(archive, "r:*") as tar:
                members = [
                    member for member in tar.getmembers()
                    if member.isfile()
                    and member.size <= 20 * 1024 * 1024
                    and any(token in member.name.lower()
                            for token in ("disk", "storage", "df-", "df_", "filesystem"))
                ]
                for member in members[:200]:
                    stream = tar.extractfile(member)
                    if stream is None:
                        continue
                    try:
                        text = stream.read().decode("utf-8", errors="replace")
                    finally:
                        stream.close()
                    line_count += len(text.splitlines())
                    for line in text.splitlines():
                        parts = line.split()
                        mount = next(
                            (part for part in reversed(parts)
                             if part.startswith("/")),
                            None,
                        )
                        if mount is None:
                            continue
                        numeric_match = re.search(r"(\d+(?:\.\d+)?)\s*([KMGT]?)B?\b", line, re.I)
                        if numeric_match:
                            numeric = float(numeric_match.group(1))
                            unit = numeric_match.group(2).upper()
                            multiplier = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}.get(unit, 1)
                            numeric = int(numeric * multiplier)
                            if numeric > 0:
                                directories[mount] = max(directories.get(mount, 0), numeric)

            result = [
                {
                    "path": path,
                    "size": int(size),
                    "display": format_bytes(size),
                }
                for path, size in directories.items()
            ]
            result.sort(key=lambda item: item["size"], reverse=True)
            return {
                "ok": True,
                "kind": "sysdiagnose",
                "folders": safe_json_value(result[:50]),
                "log_lines": line_count,
            }
        except Exception as exc:
            return {"ok": False, "error": f"Could not inspect sysdiagnose archive: {exc}"}

    def get_environment(self) -> dict[str, Any]:
        return {"platform": platform.platform(), "python": sys.version.split()[0]}


HTML = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Abdita</title>
  <style>
    :root { color-scheme: dark; --blue:#0A84FF; --card:rgba(44,44,46,.55); --text:#f5f5f7; --muted:rgba(245,245,247,.62); }
    * { box-sizing:border-box; }
    body {
      margin:0;
      min-width:960px;
      min-height:640px;
      font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","SF Pro Display",sans-serif;
      font-variant-numeric:tabular-nums;
      color:var(--text);
      background:rgba(22,22,24,.78);
      background-attachment:fixed;
    }
    body:before {
      content:"";
      position:fixed;
      inset:0;
      pointer-events:none;
      background:linear-gradient(180deg,rgba(255,255,255,.018),transparent 38%);
    }
    .shell { max-width:1160px; margin:auto; padding:28px; position:relative; }
    header { display:flex; align-items:center; justify-content:space-between; margin-bottom:24px; }
    h1 { margin:0; font-size:24px; }
    .controls { display:flex; gap:8px; align-items:center; flex-shrink:0; }
    select,button {
      height:38px;
      border-radius:999px;
      border:1px solid rgba(255,255,255,.11);
      padding:0 14px;
      background:rgba(255,255,255,.075);
      color:var(--text);
      white-space:nowrap;
      flex-shrink:0;
      box-shadow:inset 0 1px 0 rgba(255,255,255,.16),0 8px 22px rgba(0,0,0,.18);
      backdrop-filter:blur(18px) saturate(160%);
      -webkit-backdrop-filter:blur(18px) saturate(160%);
      transition:transform .18s cubic-bezier(0.22,1,0.36,1),background .18s ease,box-shadow .18s ease;
    }
    select option { background:#242426;color:white; }
    button { cursor:pointer; font-weight:600; }
    button:hover,select:hover { transform:translateY(-1px); background:rgba(255,255,255,.12); }
    button:active, .folder-button:active, tr:active { transform:scale(.97); }
    button.primary {
      background:#0A84FF;
      border:1px solid rgba(255,255,255,.20);
      box-shadow:inset 0 1px 0 rgba(255,255,255,.24),0 8px 24px rgba(10,132,255,.20);
    }
    .grid { display:grid; grid-template-columns:340px 1fr; gap:20px; }
    .card {
      border-radius:20px;
      background:rgba(44,44,46,.55);
      position:relative;
      border:1px solid rgba(255,255,255,.11);
      padding:22px;
      backdrop-filter:blur(32px) saturate(190%);
      -webkit-backdrop-filter:blur(32px) saturate(190%);
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.16),
        0 18px 44px rgba(0,0,0,.24),
        0 2px 12px rgba(76,98,180,.10);
      transition:all .25s cubic-bezier(0.22,1,0.36,1);
    }
    .device-name { font-size:20px; font-weight:700; margin-bottom:4px; }
    .muted { color:var(--muted); font-size:13px; }
    .ring { width:220px;height:220px;position:relative;margin:28px auto;display:grid;place-items:center; }
    .storage-donut { position:absolute;inset:0;width:220px;height:220px;overflow:visible; }
    .ring-track { fill:none;stroke:rgba(118,118,128,.22);stroke-width:22; }
    .ring-segment { fill:none;stroke-width:22;stroke-linecap:butt;transition:stroke-dasharray .6s cubic-bezier(0.22,1,0.36,1),stroke-dashoffset .6s cubic-bezier(0.22,1,0.36,1); }
    .ring-inner { width:168px;height:168px;border-radius:50%;position:relative;display:grid;place-items:center;text-align:center;background:#f8f9fc; }
    @media(prefers-color-scheme:dark){.ring-inner{background:#202329}}
    .ring-inner strong { display:block;font-size:28px; }
    .ring-inner { background:rgba(22,22,24,.92)!important; }
    .stats { display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:16px; }
    .stat { background:rgba(128,128,128,.08); border-radius:12px;padding:12px; }
    .stat strong { display:block;font-size:17px;margin-top:4px; }
    .category { display:flex;justify-content:space-between;align-items:center;padding:13px 4px;border-bottom:1px solid rgba(128,128,128,.13); }
    .dot { width:10px;height:10px;border-radius:50%;background:var(--blue);display:inline-block;margin-right:9px; }
    #message { margin:12px 0 0;font-size:14px;color:#777; }
    .error { color:#ff453a!important; }
    .tabs {
      position:relative;
      display:flex;
      width:max-content;
      max-width:100%;
      gap:2px;
      margin:18px 0 12px;
      padding:3px;
      border-radius:999px;
      background:rgba(118,118,128,.24);
      border:1px solid rgba(255,255,255,.09);
      box-shadow:inset 0 1px 0 rgba(255,255,255,.10),0 8px 22px rgba(0,0,0,.16);
    }
    .segmented-thumb {
      position:absolute;
      top:3px;
      bottom:3px;
      left:3px;
      width:0;
      border-radius:999px;
      background:rgba(255,255,255,.14);
      border:1px solid rgba(255,255,255,.14);
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.35),
        inset 0 -1px 0 rgba(255,255,255,.08),
        0 4px 14px rgba(0,0,0,.28);
      backdrop-filter:blur(24px) saturate(200%);
      -webkit-backdrop-filter:blur(24px) saturate(200%);
      transition:left .36s cubic-bezier(0.22,1.2,0.36,1),width .36s cubic-bezier(0.22,1.2,0.36,1),box-shadow .18s ease;
      pointer-events:none;
      transform-origin:center;
    }
    .tab {
      position:relative;
      z-index:1;
      height:36px;
      padding:0 18px;
      border:0;
      background:transparent;
      box-shadow:none;
    }
    .tab.active { color:white; }
    .tab-panel { display:none; opacity:0; transform:translateY(8px); }
    .tab-panel.active {
      display:block;
      animation:panelEnter .30s cubic-bezier(0.22,1,0.36,1) forwards;
    }
    @keyframes panelEnter {
      to { opacity:1; transform:translateY(0); }
    }
    .breakdown-bar { display:flex; height:22px; overflow:hidden; border-radius:8px; background:rgba(128,128,128,.16); margin:12px 0; }
    .segment { min-width:0; transition:all .25s cubic-bezier(0.22,1,0.36,1); }
    .segment:nth-child(1){background:#007aff}.segment:nth-child(2){background:#34c759}.segment:nth-child(3){background:#ff9f0a}.segment:nth-child(4){background:#af52de}.segment:nth-child(5){background:#ff453a}.segment:nth-child(6){background:#8e8e93}
    .breakdown-cards { display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px; }
    .breakdown-card { border-radius:14px;background:rgba(255,255,255,.055);border:1px solid rgba(255,255,255,.08);padding:10px;font-size:12px; }
    .breakdown-card strong { display:block;font-size:14px;margin-top:4px; }
    .breakdown-card-title { display:flex;align-items:center;gap:8px; }
    .breakdown-dot { width:8px;height:8px;border-radius:50%;flex:0 0 8px; }
    .toolbar { display:flex;gap:8px;margin-bottom:10px; }
    .toolbar input {
      height:40px;
      flex:1;
      min-width:220px;
      border-radius:999px;
      border:1px solid rgba(255,255,255,.14);
      padding:0 16px;
      background:rgba(255,255,255,.07);
      color:var(--text);
      box-shadow:inset 0 1px 0 rgba(255,255,255,.12);
    }
    .table-scroll { overflow-x:auto; }
    table { width:100%;min-width:860px;border-collapse:collapse;font-size:13px; }
    th,td { text-align:left;padding:14px 16px;border-bottom:1px solid rgba(255,255,255,.08); vertical-align:middle; }
    th { cursor:pointer;position:sticky;top:0;background:rgba(44,44,46,.92);z-index:2; }
    td { white-space:nowrap; }
    td:first-child { white-space:normal; }
    .app-icon { width:34px;height:34px;border-radius:8px;background:linear-gradient(135deg,#007aff,#5856d6);display:inline-grid;place-items:center;color:white;font-weight:700;margin-right:8px;vertical-align:middle; }
    .badge { border-radius:999px;background:#ff453a;color:white;font-size:10px;font-weight:700;padding:3px 7px;margin-left:6px; white-space:nowrap; flex-shrink:0; display:inline-flex; }
    .folder-row,.file-row { display:flex;justify-content:space-between;padding:9px 4px;border-bottom:1px solid rgba(128,128,128,.13);gap:16px; }
    .folder-row span:last-child,.file-row span:last-child { white-space:nowrap;font-weight:700; }
    .file-row span:first-child { overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
    .subgrid { display:grid;grid-template-columns:1fr 1fr;gap:16px; }
    .size-badge,.breakdown-card strong,.subdetail strong,.folder-row span:last-child,.file-row span:last-child { white-space:nowrap; }
    .system-data-card { margin-top:20px; }
    .system-data-header { display:flex;align-items:flex-start;justify-content:space-between;gap:16px; }
    .sealed-pill { border-radius:999px;padding:7px 11px;background:rgba(128,128,128,.14);font-size:12px;white-space:nowrap; }
    .system-subrows { display:grid;gap:10px;margin-top:14px; }
    .system-subrow { display:grid;grid-template-columns:minmax(260px,1fr) 140px minmax(120px,max-content);align-items:center;gap:12px; }
    .system-subrow-label { white-space:nowrap; }
    .mini-bar { height:8px;border-radius:999px;background:rgba(128,128,128,.16);overflow:hidden; }
    .mini-bar > span { display:block;height:100%;border-radius:999px;background:var(--blue); transition:all .25s cubic-bezier(0.22,1,0.36,1); }
    .permission-banner { display:flex;align-items:center;justify-content:space-between;gap:12px;margin:10px 0;padding:10px 12px;border-radius:12px;background:rgba(118,118,128,.14);border:1px solid rgba(255,255,255,.08);font-size:13px; }
    .permission-banner button { height:32px; }
    .subdetails { margin-top:8px;padding-left:8px;border-left:3px solid rgba(128,128,128,.18); }
    .subdetail { display:flex;justify-content:space-between;padding:4px 0;font-size:12px; }
    .tooltip { position:relative;display:inline-block;margin-left:6px;cursor:help;color:var(--blue); }
    .tooltip-text { display:none;position:absolute;z-index:20;left:-100px;top:22px;width:300px;border-radius:10px;padding:10px;background:#1d1d1f;color:white;box-shadow:0 8px 24px rgba(0,0,0,.25); }
    .tooltip:hover .tooltip-text { display:block; }
    .breadcrumb { display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin:10px 0;padding:8px;background:rgba(128,128,128,.08);border-radius:8px; }
    .crumb { border:0;background:transparent;color:var(--blue);padding:2px;height:auto; }
    .folder-button { width:100%;height:auto;text-align:left;display:flex;justify-content:space-between;padding:9px 4px;border:0;border-bottom:1px solid rgba(128,128,128,.13);background:transparent;border-radius:0; }
    .export-button,.clear-button { height:32px;font-size:12px;padding:0 10px;margin-left:8px; white-space:nowrap; flex-shrink:0; border-radius:999px; }
    .guide { display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin:14px 0 18px;width:100%; }
    .guide-step {
      height:auto;
      display:flex;
      flex-direction:column;
      justify-content:flex-start;
      gap:14px;
      border-radius:16px;
      padding:20px;
      background:rgba(44,44,46,.46);
      border:1px solid rgba(255,255,255,.10);
      box-shadow:inset 0 1px 0 rgba(255,255,255,.14);
      font-size:13px;
    }
    .guide-header { display:flex;align-items:center;gap:10px;font-weight:700;font-size:14px; }
    .guide-content { line-height:1.55; }
    .guide-number { width:28px;height:28px;border-radius:50%;background:var(--blue);color:white;display:inline-grid;place-items:center;font-weight:700; }
    .guide-step button { width:100%; }
    .guide-step .muted { text-align:center;display:block;font-size:12px; }
    .guide-sections { display:grid;grid-template-columns:1fr;gap:20px; }
    .modal-backdrop { display:none;position:fixed;z-index:100;inset:0;background:rgba(0,0,0,.55);align-items:center;justify-content:center;opacity:0;transition:opacity .22s ease; }
    .modal-backdrop.open { display:flex;animation:sheetBackdrop .22s ease forwards; }
    .warning-modal { width:min(560px,calc(100vw - 40px));border:1px solid rgba(255,69,58,.82);border-radius:16px;padding:20px;background:rgba(44,44,46,.92);color:#f5f5f7;backdrop-filter:blur(32px) saturate(190%);-webkit-backdrop-filter:blur(32px) saturate(190%);box-shadow:inset 0 1px 0 rgba(255,255,255,.16),0 24px 64px rgba(0,0,0,.44);transform:scale(.94) translateY(10px);opacity:0; }
    .modal-backdrop.open .warning-modal { animation:sheetEnter .32s cubic-bezier(0.22,1,0.36,1) forwards; }
    @keyframes sheetBackdrop { to { opacity:1; } }
    @keyframes sheetEnter { to { transform:scale(1) translateY(0);opacity:1; } }
    .warning-modal h2 { color:#ff453a;margin-top:0; }
    .modal-items { max-height:180px;overflow:auto;margin:12px 0;padding:10px;border-radius:8px;background:rgba(128,128,128,.12); }
    .app-main { display:flex;align-items:center;min-width:220px; }
    .app-bundle-under { display:none;color:var(--muted);font-size:11px;margin-top:4px;white-space:nowrap; }
    @media (max-width:1050px) {
      .grid { grid-template-columns:300px 1fr; }
      table { min-width:760px; }
      th[data-sort="bundle_id"],td.bundle-id-column { display:none; }
      .app-bundle-under { display:block; }
      .system-subrow { grid-template-columns:minmax(220px,1fr) 120px minmax(120px,max-content); }
    }
  </style>
</head>
<body>
  <div class="shell">
    <header>
      <h1>Abdita</h1>
      <div class="controls">
        <select id="devices"><option>Looking for devices...</option></select>
        <button id="unitToggle" title="Switch storage units">GB (iOS)</button>
        <button class="primary" id="refresh">Refresh</button>
      </div>
      <div id="deleteModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="deleteModalTitle">
        <div class="warning-modal">
          <h2 id="deleteModalTitle">Confirm Permanent Deletion</h2>
          <div class="muted">The following items will be deleted:</div>
          <div id="deleteModalItems" class="modal-items"></div>
          <div><strong>Estimated space freed:</strong> <span id="deleteModalSize">0 B</span></div>
          <p style="color:#ff453a;font-weight:700">Warning: Deleted files and caches cannot be recovered. Signed-in sessions or offline downloads inside that app may be reset.</p>
          <div style="display:flex;justify-content:flex-end;gap:8px">
            <button id="cancelDelete">Cancel</button>
            <button id="confirmDelete" class="primary" style="background:#ff453a">Yes, Delete Permanently</button>
          </div>
        </div>
      </div>
    </header>
    <div id="message"></div>
    <div class="grid">
      <section class="card">
        <div class="device-name" id="deviceName">No device selected</div>
        <div class="muted" id="deviceMeta">Connect and unlock an iPhone</div>
        <div class="ring" id="ring">
          <svg class="storage-donut" viewBox="0 0 220 220" role="img" aria-label="Used storage by category">
            <circle class="ring-track" cx="110" cy="110" r="99"></circle>
            <g id="storageSegments" transform="rotate(-90 110 110)"></g>
          </svg>
          <div class="ring-inner"><div><strong id="used">—</strong><span class="muted">used</span></div></div>
        </div>
        <div class="stats">
          <div class="stat"><span class="muted">Total</span><strong id="total">—</strong></div>
          <div class="stat"><span class="muted">Used</span><strong id="usedStat">—</strong></div>
          <div class="stat"><span class="muted">Available</span><strong id="available">—</strong></div>
        </div>
      </section>
      <section class="card">
        <h2 style="margin-top:0;font-size:18px">Storage breakdown</h2>
        <div id="breakdownBar" class="breakdown-bar"></div>
        <div id="breakdownCards" class="breakdown-cards"><div class="muted">Select an iPhone to begin.</div></div>
      </section>
    </div>
    <section class="card system-data-card" id="systemDataCard">
      <div class="system-data-header">
        <div>
          <h2 style="margin:0;font-size:18px">System Data (USB Estimate)
            <span class="tooltip">ⓘ
              <span id="systemDataTooltipText" class="tooltip-text">Where is my System Data?</span>
            </span>
          </h2>
          <div id="remainingSystemMeta" class="muted">Reading system data...</div>
        </div>
        <div id="sealedSystemPill" class="sealed-pill">Sealed iOS OS Partition: —</div>
      </div>
      <div id="systemSubrows" class="system-subrows"></div>
      <div class="permission-banner" style="margin-top:14px">
        <span>Why is this slightly lower than Settings &gt; General &gt; iPhone Storage? Over USB, Apple counts active purgeable caches and shared app-group containers differently than on-device iOS Settings, so a 5–15% difference is normal.</span>
      </div>
    </section>
    <nav class="tabs" id="tabControl">
      <span class="segmented-thumb" id="segmentedThumb"></span>
      <button class="tab active" data-tab="apps">Installed Apps</button>
      <button class="tab" data-tab="folders">Folders & Crash Logs</button>
      <button class="tab" data-tab="deep">Deep System Data</button>
    </nav>
    <section class="card tab-panel active" id="panel-apps">
      <div class="toolbar">
        <input id="appSearch" type="search" placeholder="Search app name or bundle ID">
        <button id="appSortData" data-sort="data_size">Sort by Cache</button>
      </div>
      <div id="appsStatus" class="muted">App sizes will load in the background.</div>
      <div class="table-scroll">
        <table>
          <thead><tr>
            <th data-sort="name">App</th>
            <th data-sort="bundle_id">Bundle ID</th>
            <th data-sort="app_size">App Size</th>
            <th data-sort="data_size">Documents & Data (Cache)</th>
            <th data-sort="total">Total</th>
            <th>Cleanup</th>
          </tr></thead>
          <tbody id="appRows"></tbody>
        </table>
      </div>
    </section>
    <section class="card tab-panel" id="panel-folders">
      <div class="subgrid">
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center">
            <h2 style="margin-top:0;font-size:18px">AFC Folders</h2>
            <button id="refreshFolders">Refresh</button>
          </div>
          <div id="folderRows" class="muted">Folder sizes will load in the background.</div>
          <div id="afcExplorer" style="margin-top:12px">
            <div id="afcBreadcrumb" class="breadcrumb"></div>
            <div id="afcFolders"></div>
            <div id="afcFiles"></div>
          </div>
        </div>
        <div>
          <div style="display:flex;justify-content:space-between;align-items:center">
            <h2 style="margin-top:0;font-size:18px">Crash Logs</h2>
            <button id="deleteCrashes" class="primary">Delete Crash Logs</button>
          </div>
          <div id="crashStatus" class="muted">Loading crash log information...</div>
        </div>
      </div>
      <h3>Largest Individual Files</h3>
      <div id="largestFiles" class="muted">Scanning files...</div>
    </section>
    <section class="card tab-panel" id="panel-deep">
      <h2 style="margin-top:0;font-size:18px">Deep System Data</h2>
      <div id="permissionBanner" class="permission-banner" style="display:none">
        <span id="permissionBannerText">macOS needs permission to scan backups automatically.</span>
        <button id="openPrivacySettings">Open Privacy & Security Settings</button>
      </div>
      <div class="guide-sections">
        <div>
          <h3>Unencrypted Finder Backup</h3>
          <div class="guide">
            <div class="guide-step">
              <div class="guide-header"><span class="guide-number">1</span><span>Create an unencrypted backup</span></div>
              <div class="guide-content">Open Finder, select your iPhone in the sidebar, and click <strong>Back Up Now</strong>. Make sure <strong>Encrypt local backup</strong> is unchecked.</div>
            </div>
            <div class="guide-step">
              <div class="guide-header"><span class="guide-number">2</span><span>Locate the backup</span></div>
              <button id="autoBackup" class="primary">Auto-Detect Latest Mac Backup</button>
              <span class="muted">or</span>
              <button id="pickBackup">Choose Backup Manually</button>
            </div>
            <div class="guide-step">
              <div class="guide-header"><span class="guide-number">3</span><span>Inspect &amp; clean up</span></div>
              <div class="guide-content">Review the largest hidden app caches and support folders. You can remove the temporary backup afterward.</div>
            </div>
          </div>
        </div>
        <div>
          <h3>Sysdiagnose Archive</h3>
          <div class="guide">
            <div class="guide-step">
              <div class="guide-header"><span class="guide-number">1</span><span>Trigger sysdiagnose on iPhone</span></div>
              <div class="guide-content">Press <strong>Volume Up</strong>, then <strong>Volume Down</strong>, then hold the <strong>Side Button</strong> for about 1.5 seconds.</div>
            </div>
            <div class="guide-step">
              <div class="guide-header"><span class="guide-number">2</span><span>Transfer to your Mac</span></div>
              <div class="guide-content">AirDrop the resulting <strong>.tar.gz</strong> sysdiagnose file to this Mac.</div>
            </div>
            <div class="guide-step">
              <div class="guide-header"><span class="guide-number">3</span><span>Open archive in Abdita</span></div>
              <button id="pickArchive" class="primary">Select sysdiagnose .tar.gz</button>
            </div>
          </div>
        </div>
      </div>
      <div id="deepStatus" class="muted">No source selected.</div>
      <div id="deepFolders"></div>
      <button id="deleteFinderBackup" style="display:none;margin-top:12px">Delete This Temporary Finder Backup</button>
    </section>
  </div>
  <script>
    const $ = id => document.getElementById(id);
    let appRows = [];
    let appSort = "data_size";
    let appSortDirection = "desc";
    let currentSerial = "";
    let deleteAction = null;
    let selectedBackupPath = null;
    let unitMode = "decimal";

    function escapeHtml(value) {
      return String(value ?? "").replace(/[&<>"']/g, char => ({
        "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
      })[char]);
    }
    function formatBytes(bytes) {
      let size = Number(bytes);
      if (!Number.isFinite(size) || size <= 0) return "0 B";
      const units = ["B","KB","MB","GB","TB"];
      let unit = 0;
      const base = unitMode === "decimal" ? 1000 : 1024;
      while (size >= base && unit < units.length - 1) { size /= base; unit++; }
      if (unitMode === "binary" && unit > 0) units[unit] = ["","KiB","MiB","GiB","TiB"][unit];
      return unit === 0 ? `${Math.round(size)} B` : `${size.toFixed(1)} ${units[unit]}`;
    }
    function openDeleteModal(items, sizeBytes, action) {
      deleteAction = action;
      $("deleteModalItems").innerHTML = items.map(item => `<div>${escapeHtml(item)}</div>`).join("");
      $("deleteModalSize").textContent = formatBytes(sizeBytes);
      $("deleteModal").classList.add("open");
    }
    $("cancelDelete").addEventListener("click", () => {
      deleteAction = null;
      $("deleteModal").classList.remove("open");
    });
    $("confirmDelete").addEventListener("click", async () => {
      if (!deleteAction) return;
      $("confirmDelete").disabled = true;
      try {
        await deleteAction();
      } finally {
        $("confirmDelete").disabled = false;
        deleteAction = null;
        $("deleteModal").classList.remove("open");
      }
    });
    function switchTab(name) {
      const activeTab = [...document.querySelectorAll(".tab")].find(tab => tab.dataset.tab === name);
      document.querySelectorAll(".tab").forEach(tab => tab.classList.toggle("active", tab === activeTab));
      document.querySelectorAll(".tab-panel").forEach(panel => {
        const active = panel.id === "panel-" + name;
        panel.classList.toggle("active", active);
        if (active) {
          panel.style.animation = "none";
          void panel.offsetHeight;
          panel.style.animation = "";
        }
      });
      if (activeTab) {
        const thumb = $("segmentedThumb");
        thumb.style.width = activeTab.offsetWidth + "px";
        thumb.style.left = activeTab.offsetLeft + "px";
      }
    }
    document.querySelectorAll(".tab").forEach(tab => tab.addEventListener("click", () => switchTab(tab.dataset.tab)));
    window.addEventListener("resize", () => {
      const activeTab = document.querySelector(".tab.active");
      if (activeTab) switchTab(activeTab.dataset.tab);
    });
    requestAnimationFrame(() => switchTab("apps"));

    function renderApps() {
      const query = ($("appSearch").value || "").toLowerCase();
      const filtered = appRows.filter(row =>
        String(row.name).toLowerCase().includes(query) ||
        String(row.bundle_id).toLowerCase().includes(query)
      );
      filtered.sort((a,b) => {
        const av = typeof a[appSort] === "number" ? a[appSort] : String(a[appSort] || "").toLowerCase();
        const bv = typeof b[appSort] === "number" ? b[appSort] : String(b[appSort] || "").toLowerCase();
        const result = av < bv ? -1 : av > bv ? 1 : 0;
        return appSortDirection === "asc" ? result : -result;
      });
      $("appRows").innerHTML = filtered.map(row => {
        const initial = escapeHtml((row.name || "?").charAt(0).toUpperCase());
        return `<tr>
          <td><div class="app-main"><span class="app-icon">${initial}</span><div><span>${escapeHtml(row.name)}</span>${row.heavy_cache ? '<span class="badge">Heavy Cache</span>' : ""}<div class="app-bundle-under">${escapeHtml(row.bundle_id)}</div></div></div></td>
          <td class="bundle-id-column">${escapeHtml(row.bundle_id)}</td>
          <td>${escapeHtml(formatBytes(row.app_size))}</td>
          <td>${escapeHtml(formatBytes(row.data_size))}</td>
          <td>${escapeHtml(formatBytes(row.total))}</td>
          <td>${row.can_clear_container
            ? `<button class="clear-button" data-clear-app="${escapeHtml(row.bundle_id)}" data-app-name="${escapeHtml(row.name)}" data-app-size="${Number(row.data_size || 0)}">Clear Cache & Logs</button>`
            : `<button class="clear-button" data-how-app="${escapeHtml(row.name)}">How to Clear</button>`}</td>
        </tr>`;
      }).join("") || '<tr><td colspan="6" class="muted">No matching apps.</td></tr>';
      document.querySelectorAll("[data-clear-app]").forEach(button => button.addEventListener("click", () => {
        const bundleId = button.dataset.clearApp;
        const name = button.dataset.appName;
        const size = Number(button.dataset.appSize || 0);
        openDeleteModal(
          [`${name} (${bundleId}) cache/temp folders`, "/Library/Caches", "/tmp", "/Caches", "/Documents/Downloads"],
          size,
          async () => {
            const result = await window.pywebview.api.delete_app_caches(currentSerial, bundleId);
            if (!result.ok) alert(result.error || "Could not clear app cache.");
            else { await loadAppsAndFolders(currentSerial); }
          }
        );
      }));
      document.querySelectorAll("[data-how-app]").forEach(button => button.addEventListener("click", () => {
        const name = button.dataset.howApp;
        alert(`How to clear ${name}:\n\nOn iPhone: open Settings → General → iPhone Storage → ${name}.\nTap Offload App or delete and reinstall the app. You can also open the app and use its own Cache, Storage, or Downloaded Media settings.`);
      }));
    }
    function setAppSort(sort) {
      if (appSort === sort) appSortDirection = appSortDirection === "asc" ? "desc" : "asc";
      else { appSort = sort; appSortDirection = "desc"; }
      renderApps();
    }
    $("appSearch").addEventListener("input", renderApps);
    document.querySelectorAll("th[data-sort]").forEach(th => th.addEventListener("click", () => setAppSort(th.dataset.sort)));
    $("appSortData").addEventListener("click", () => setAppSort("data_size"));
    $("unitToggle").addEventListener("click", async () => {
      unitMode = unitMode === "decimal" ? "binary" : "decimal";
      $("unitToggle").textContent = unitMode === "decimal" ? "GB (iOS)" : "GiB";
      renderApps();
      renderBreakdown(window.currentBreakdown || []);
      if (currentSerial) {
        await loadFolders(currentSerial);
        await inspect(currentSerial);
      }
    });

    async function loadDevices() {
      const result = await window.pywebview.api.list_devices();
      const select = $("devices");
      select.innerHTML = "";
      $("message").textContent = result.message || "";
      $("message").className = result.ok ? "" : "error";
      if (!result.ok) { $("message").textContent = result.error || "Could not list devices."; return; }
      if (!result.devices.length) return;
      result.devices.forEach((device, index) => {
        const option = document.createElement("option");
        option.value = device.serial;
        option.textContent = `${device.name} (${device.connection})`;
        select.appendChild(option);
      });
      inspect(select.value);
    }
    async function browseAfcFolder(path) {
      if (!path) path = "/";
      $("afcFolders").textContent = "Loading...";
      $("afcFiles").textContent = "";
      const result = await window.pywebview.api.browse_afc_folder(currentSerial, path);
      if (!result.ok) {
        $("afcFolders").textContent = result.error || "Could not browse folder.";
        return;
      }
      const parts = path.split("/").filter(Boolean);
      let crumbPath = "";
      const crumbs = [{name:"iPhone",path:"/"}].concat(parts.map(part => {
        crumbPath += "/" + part;
        return {name:part,path:crumbPath};
      }));
      $("afcBreadcrumb").innerHTML = crumbs.map((crumb,index) =>
        `<button class="crumb" data-crumb="${escapeHtml(crumb.path)}">${escapeHtml(crumb.name)}${index < crumbs.length-1 ? " ›" : ""}</button>`
      ).join("");
      document.querySelectorAll("[data-crumb]").forEach(button =>
        button.addEventListener("click", () => browseAfcFolder(button.dataset.crumb)));
      $("afcFolders").innerHTML = (result.folders || []).map(folder =>
        `<div class="folder-row">
          <button class="folder-button" data-browse-path="${escapeHtml(folder.path)}">
            <span>📁 ${escapeHtml(folder.name)} ›</span><span>${escapeHtml(folder.display)}</span>
          </button>
        </div>`
      ).join("");
      document.querySelectorAll("[data-browse-path]").forEach(button =>
        button.addEventListener("click", () => browseAfcFolder(button.dataset.browsePath)));
      $("afcFiles").innerHTML = (result.files || []).map(file =>
        `<div class="file-row">
          <span title="${escapeHtml(file.path)}">📄 ${escapeHtml(file.name)} · ${escapeHtml(file.modified || "Date unavailable")}</span>
          <span>${escapeHtml(file.display)}
            <button class="export-button" data-open-path="${escapeHtml(file.path)}">Open</button>
            <button class="export-button" data-export-path="${escapeHtml(file.path)}">Export</button>
            <button class="clear-button" data-delete-file="${escapeHtml(file.path)}" data-file-size="${Number(file.size || 0)}">Delete</button>
          </span>
        </div>`
      ).join("");
      document.querySelectorAll("[data-open-path]").forEach(button =>
        button.addEventListener("click", async () => {
          const opened = await window.pywebview.api.open_afc_file(currentSerial, button.dataset.openPath);
          if (!opened.ok) alert(opened.error || "Could not open file.");
        }));
      document.querySelectorAll("[data-export-path]").forEach(button =>
        button.addEventListener("click", async () => {
          const exported = await window.pywebview.api.export_afc_file(currentSerial, button.dataset.exportPath);
          if (!exported.ok) alert(exported.error || "Could not export file.");
          else alert(`Exported and revealed in Finder:\n${exported.path}`);
        }));
      document.querySelectorAll("[data-delete-file]").forEach(button =>
        button.addEventListener("click", () => {
          const path = button.dataset.deleteFile;
          const size = Number(button.dataset.fileSize || 0);
          openDeleteModal([path], size, async () => {
            const result = await window.pywebview.api.delete_afc_items(currentSerial, [path]);
            if (!result.ok) alert(result.error || "Could not delete file.");
            else await browseAfcFolder(path.substring(0, path.lastIndexOf("/")) || "/");
          });
        }));
    }

    async function loadAppsAndFolders(serial) {
      currentSerial = serial;
      $("appsStatus").textContent = "Loading installed app sizes...";
      const appResult = await window.pywebview.api.scan_apps(serial);
      if (appResult.ok) {
        appRows = appResult.apps || [];
        $("appsStatus").textContent = `${appRows.length} user apps loaded`;
        renderApps();
        if (appResult.totals) {
          const breakdown = window.currentBreakdown || [];
          const updated = breakdown.map(item => {
            if (item.name === "App Binaries") return {...item, bytes:Number(appResult.totals.app_binaries), display:null};
            if (item.name === "App Documents & Data / Caches") return {...item, bytes:Number(appResult.totals.app_documents), display:null};
            if (item.name === "System Data (USB Estimate)" && item.subdetails) {
              item.subdetails = item.subdetails.map(detail => detail.name === "System & Apple Built-in Apps"
                ? {...detail, bytes:Number(appResult.totals.system_apps || 0), display:formatBytes(appResult.totals.system_apps || 0)}
                : detail);
            }
            return item;
          });
          renderBreakdown(updated);
        }
      } else {
        $("appsStatus").textContent = appResult.error || "Could not load apps.";
        $("appsStatus").className = "error";
      }

      await loadFolders(serial);
    }
    async function loadFolders(serial) {
      $("folderRows").textContent = "Scanning AFC folders...";
      const result = await window.pywebview.api.scan_folders_and_crashes(serial);
      if (!result.ok) {
        $("folderRows").textContent = result.error || "Could not scan folders.";
        $("folderRows").className = "error";
        return;
      }
      $("folderRows").innerHTML = (result.folders || []).map(folder =>
        `<div class="folder-row">
          <button class="folder-button" data-afc-folder="${escapeHtml(folder.path)}" data-afc-size="${Number(folder.size || 0)}">
            <span>${escapeHtml(folder.path)} ›</span><span>${escapeHtml(folder.display)}</span>
          </button>
          ${["/Downloads","/Recordings"].includes(folder.path) ? `<button class="clear-button" data-clear-folder="${escapeHtml(folder.path)}" data-folder-size="${Number(folder.size || 0)}">Clear</button>` : ""}
        </div>`
      ).join("");
      document.querySelectorAll("[data-afc-folder]").forEach(button =>
        button.addEventListener("click", () => browseAfcFolder(button.dataset.afcFolder)));
      document.querySelectorAll("[data-clear-folder]").forEach(button =>
        button.addEventListener("click", () => {
          const path = button.dataset.clearFolder;
          const size = Number(button.dataset.folderSize || 0);
          openDeleteModal([path], size, async () => {
            const deleted = await window.pywebview.api.delete_afc_items(currentSerial, [path]);
            if (!deleted.ok) alert(deleted.error || "Could not clear folder.");
            else await loadFolders(currentSerial);
          });
        }));
      $("largestFiles").innerHTML = (result.largest_files || []).map(file =>
        `<div class="file-row">
          <span>${escapeHtml(file.path)}</span>
          <span>${escapeHtml(file.display)}
            <button class="export-button" data-open-path="${escapeHtml(file.path)}">Open</button>
            <button class="export-button" data-export-path="${escapeHtml(file.path)}">Export</button>
          </span>
        </div>`
      ).join("") || '<span class="muted">No readable files found.</span>';
      document.querySelectorAll("#largestFiles [data-open-path]").forEach(button =>
        button.addEventListener("click", async () => {
          const opened = await window.pywebview.api.open_afc_file(currentSerial, button.dataset.openPath);
          if (!opened.ok) alert(opened.error || "Could not open file.");
        }));
      document.querySelectorAll("#largestFiles [data-export-path]").forEach(button =>
        button.addEventListener("click", async () => {
          const exported = await window.pywebview.api.export_afc_file(currentSerial, button.dataset.exportPath);
          if (!exported.ok) alert(exported.error || "Could not export file.");
          else alert(`Exported and revealed in Finder:\n${exported.path}`);
        }));
      $("crashStatus").innerHTML = `<strong>${Number(result.crashes?.count || 0)}</strong> crash logs · ${escapeHtml(result.crashes?.display || "0 B")}`;
      window.currentCrashSize = Number(result.crashes?.size || 0);
      const crashBreakdown = window.currentBreakdown || [];
      const crashUpdated = crashBreakdown.map(item => {
        if (item.name === "System Data (USB Estimate)" && item.subdetails) {
          item.subdetails = item.subdetails.map(detail => detail.name === "Crash & Diagnostic Logs"
            ? {...detail, bytes:Number(result.crashes?.size || 0), display:formatBytes(result.crashes?.size || 0)}
            : detail);
        }
        return item;
      });
      renderBreakdown(crashUpdated);

      if (result.folder_sizes) {
        const breakdown = window.currentBreakdown || [];
        const updated = breakdown.map(item => {
          if (item.name === "Photos & Camera Roll") {
            const size = Math.max(Number(result.folder_sizes.DCIM || 0), Number(item.bytes || 0));
            return {...item, bytes:size, display:null};
          }
          if (item.name === "Media & Downloads") {
            const size = Number(result.folder_sizes.Downloads || 0) + Number(result.folder_sizes.Recordings || 0) + Number(item.bytes || 0);
            return {...item, bytes:size, display:null};
          }
          return item;
        });
        renderBreakdown(updated);
      }
      await browseAfcFolder("/");
    }
    function renderBreakdown(items) {
      window.currentBreakdown = items || [];
      const breakdown = window.currentBreakdown;
      breakdown.forEach(item => {
        if (item.name === "Purgeable Space" && Number.isFinite(Number(window.purgeableBytes))) {
          item.bytes = Math.max(0, Number(window.purgeableBytes));
        }
      });
      const accountNames = new Set([
        "App Binaries","App Documents & Data / Caches","Photos & Camera Roll","Media & Downloads","Purgeable Space"
      ]);
      const accounted = breakdown
        .filter(item => accountNames.has(item.name))
        .reduce((sum,item) => sum + Number(item.bytes || 0), 0);
      const usedBytes = Number(window.usedBytes || 0);
      breakdown.forEach(item => {
        if (item.name === "System Data (USB Estimate)") {
          const baseRemaining = Math.max(0, usedBytes - accounted);
          item.bytes = baseRemaining;
        }
        item.display = formatBytes(item.bytes);
      });
      const remainingItem = breakdown.find(item => item.name === "System Data (USB Estimate)");
      if (remainingItem) {
        const remaining = Number(remainingItem.bytes || 0);
        let systemApps = 0;
        let crashLogs = 0;
        let reserved = 0;
        remainingItem.subdetails = (remainingItem.subdetails || []).map(detail => {
          if (detail.name === "System & Apple Built-in Apps") systemApps = Number(detail.bytes || 0);
          if (detail.name === "Crash & Diagnostic Logs") crashLogs = Number(detail.bytes || 0);
          if (detail.name === "iOS Reserved Buffer & VM Swap") reserved = Number(detail.bytes || 0);
          return detail;
        });
        reserved = Math.min(reserved, remaining);
        const availableAfterReserved = Math.max(0, remaining - reserved);
        systemApps = Math.min(systemApps, availableAfterReserved);
        crashLogs = Math.min(crashLogs, Math.max(0, availableAfterReserved - systemApps));
        const unattributed = Math.max(0, remaining - reserved - systemApps - crashLogs);
        remainingItem.subdetails = [
          {name:"System & Apple Built-in Apps", bytes:systemApps, display:formatBytes(systemApps)},
          {name:"iOS Reserved Buffer & VM Swap", bytes:reserved, display:formatBytes(reserved)},
          {name:"Crash & Diagnostic Logs", bytes:crashLogs, display:formatBytes(crashLogs)},
          {name:"Unattributed OS, Spotlight & Update Caches", bytes:unattributed, display:formatBytes(unattributed)}
        ];
        $("remainingSystemMeta").textContent = `USB estimate: ${formatBytes(remaining)} total`;
        $("systemDataTooltipText").textContent = `Where is my ${formatBytes(remaining)} System Data? iOS combines Apple apps, crash logs, Spotlight indexes, update files, caches, and the reserved buffer.`;
        $("sealedSystemPill").textContent = `Sealed iOS OS Partition: ${formatBytes(remainingItem.sealed_system_partition || 0)} — separate from user storage`;
        $("systemSubrows").innerHTML = remainingItem.subdetails.map(detail => {
          const share = remaining > 0 ? Math.round(Number(detail.bytes || 0) / remaining * 100) : 0;
          return `<div class="system-subrow">
            <span class="system-subrow-label">${escapeHtml(detail.name)}</span>
            <span class="mini-bar"><span style="width:${share}%"></span></span>
            <strong class="size-badge">${escapeHtml(detail.display)} · ${share}%</strong>
          </div>`;
        }).join("");
      } else {
        $("remainingSystemMeta").textContent = "Used space estimate unavailable";
        $("sealedSystemPill").textContent = "Sealed iOS OS Partition: —";
        $("systemSubrows").innerHTML = "";
      }
      const total = breakdown.reduce((sum,item) => sum + Number(item.bytes || 0), 0);
      const colors = ["#007aff","#34c759","#ff9f0a","#af52de","#ff453a","#8e8e93"];
      const colorByName = {
        "App Binaries": colors[0],
        "App Documents & Data / Caches": colors[1],
        "Photos & Camera Roll": colors[2],
        "Media & Downloads": colors[3],
        "Purgeable Space": colors[4],
        "System Data (USB Estimate)": colors[5]
      };
      $("breakdownBar").innerHTML = breakdown.map(item =>
        `<span class="segment" title="${escapeHtml(item.name)}" style="width:${total ? Math.max(0,Number(item.bytes)/total*100).toFixed(2) : 0}%;background:${colorByName[item.name] || "#8e8e93"}"></span>`
      ).join("");
      $("breakdownCards").innerHTML = breakdown.map(item => {
        const index = [
          "App Binaries",
          "App Documents & Data / Caches",
          "Photos & Camera Roll",
          "Media & Downloads",
          "Purgeable Space",
          "System Data (USB Estimate)"
        ].indexOf(item.name);
        const color = colors[index >= 0 ? index : 5];
        return `<div class="breakdown-card">
          <div class="breakdown-card-title"><span class="breakdown-dot" style="background:${color}"></span><span>${escapeHtml(item.name)}</span></div>
          <strong>${escapeHtml(item.display || "")} · ${total ? (Number(item.bytes)/total*100).toFixed(1) : "0.0"}%</strong>
        </div>`;
      }).join("");
      renderStorageRing(breakdown);
    }
    function renderStorageRing(items) {
      const segmentGroup = $("storageSegments");
      segmentGroup.innerHTML = "";
      const circumference = 2 * Math.PI * 99;
      const total = Math.max(0, Number(window.totalBytes || 0));
      const colors = ["#007aff","#34c759","#ff9f0a","#af52de","#ff453a","#8e8e93"];
      const colorByName = {
        "App Binaries": colors[0],
        "App Documents & Data / Caches": colors[1],
        "Photos & Camera Roll": colors[2],
        "Media & Downloads": colors[3],
        "Purgeable Space": colors[4],
        "System Data (USB Estimate)": colors[5]
      };
      const categories = (items || []).filter(item =>
        item && item.name !== "Available" && Number(item.bytes || 0) > 0
      );
      let cumulative = 0;
      categories.forEach((item, index) => {
        const bytes = Math.max(0, Number(item.bytes || 0));
        const length = total > 0 ? Math.min(circumference, bytes / total * circumference) : 0;
        if (length <= 0) return;
        const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        circle.setAttribute("class", "ring-segment");
        circle.setAttribute("cx", "110");
        circle.setAttribute("cy", "110");
        circle.setAttribute("r", "99");
        circle.setAttribute("stroke", colorByName[item.name] || colors[index] || "#8e8e93");
        circle.setAttribute("stroke-dasharray", `${length} ${Math.max(0, circumference - length)}`);
        circle.setAttribute("stroke-dashoffset", `${-cumulative}`);
        circle.setAttribute("title", item.name || "");
        segmentGroup.appendChild(circle);
        cumulative = Math.min(circumference, cumulative + length);
      });
    }
    async function inspect(serial) {
      $("message").textContent = "Reading storage...";
      const result = await window.pywebview.api.inspect_storage(serial || $("devices").value);
      if (!result.ok) {
        $("message").textContent = result.error || "Could not read storage.";
        $("message").className = "error";
        return;
      }
      $("message").textContent = "";
      $("message").className = "";
      const d = result.device;
      $("deviceName").textContent = d.name || d.model;
      $("deviceMeta").textContent = `${d.model} · iOS ${d.version} · ${d.serial}`;
      $("used").textContent = d.used;
      $("usedStat").textContent = d.used;
      $("total").textContent = d.capacity;
      $("available").textContent = d.available;
      const total = Number(d.total);
      const usedBytes = Number(d.used_bytes);
      window.totalBytes = total;
      window.usedBytes = usedBytes;
      window.totalSystemCapacity = Number(d.total_system_capacity || 0);
      window.purgeableBytes = Number(d.purgeable_bytes || 0);
      renderBreakdown(d.breakdown || []);
      window.setTimeout(() => loadAppsAndFolders(serial || $("devices").value), 100);
    }
    $("refresh").addEventListener("click", loadDevices);
    $("devices").addEventListener("change", event => inspect(event.target.value));
    $("refreshFolders").addEventListener("click", () => loadFolders(currentSerial));
    $("deleteCrashes").addEventListener("click", async () => {
      const sizeText = window.currentCrashSize || 0;
      openDeleteModal(
        ["All accessible crash reports and diagnostic logs on this iPhone"],
        Number(sizeText),
        async () => {
          $("crashStatus").textContent = "Deleting crash reports...";
          const result = await window.pywebview.api.delete_crash_logs(currentSerial);
          if (result.ok) {
            $("crashStatus").textContent = "Crash reports deleted.";
            await loadFolders(currentSerial);
          } else {
            $("crashStatus").textContent = result.error || "Could not delete crash reports.";
            $("crashStatus").className = "error";
          }
        }
      );
    });
    async function inspectDeepSelection(choice) {
      $("deepStatus").textContent = "Opening macOS file picker...";
      const selected = await choice();
      if (!selected.ok) {
        $("deepStatus").textContent = selected.error || "Could not open the picker.";
        $("deepStatus").className = "error";
        return;
      }
      if (selected.cancelled) {
        $("deepStatus").textContent = "Selection cancelled.";
        return;
      }
      $("deepStatus").textContent = "Inspecting selected source...";
      const result = await window.pywebview.api.inspect_deep_data(selected.path);
      if (!result.ok) {
        $("deepStatus").textContent = result.error || "Could not inspect the source.";
        $("deepStatus").className = "error";
        return;
      }
      if (result.kind === "backup") selectedBackupPath = selected.path;
      $("deepStatus").textContent = result.kind === "backup"
        ? "Unencrypted Finder backup folders"
        : `Sysdiagnose archive · ${Number(result.log_lines || 0)} disk-log lines`;
      $("deepFolders").innerHTML = (result.folders || []).map(folder =>
        `<div class="folder-row"><span>${escapeHtml(folder.path)}</span><span>${escapeHtml(folder.display)}</span></div>`
      ).join("") || '<div class="muted">No matching folders found.</div>';
      $("deleteFinderBackup").style.display = result.kind === "backup" ? "inline-block" : "none";
    }
    $("pickBackup").addEventListener("click", () =>
      inspectDeepSelection(() => window.pywebview.api.choose_deep_data_path()));
    $("pickArchive").addEventListener("click", () =>
      inspectDeepSelection(() => window.pywebview.api.choose_deep_data_file()));
    $("autoBackup").addEventListener("click", async () => {
      const result = await window.pywebview.api.auto_detect_latest_backup();
      if (result.permission_required || result.needs_selection) {
        $("permissionBannerText").textContent = result.message || "Select the backup folder to grant macOS read access.";
        $("permissionBanner").style.display = "flex";
        $("deepStatus").textContent = "Choose the MobileSync/Backup folder in the macOS folder picker.";
        const selected = await window.pywebview.api.choose_deep_data_path(result.directory || "");
        if (selected.ok && !selected.cancelled) {
          $("permissionBanner").style.display = "none";
          await inspectDeepSelection(async () => selected);
        }
        return;
      }
      await inspectDeepSelection(async () => result);
    });
    $("openPrivacySettings").addEventListener("click", async () => {
      await window.pywebview.api.open_full_disk_access_settings();
    });
    $("deleteFinderBackup").addEventListener("click", () => {
      if (!selectedBackupPath) return;
      openDeleteModal(
        [`Temporary Finder backup folder: ${selectedBackupPath}`],
        0,
        async () => {
          const result = await window.pywebview.api.delete_finder_backup(selectedBackupPath);
          if (!result.ok) alert(result.error || "Could not delete the backup.");
          else {
            $("deepStatus").textContent = "Temporary Finder backup deleted.";
            $("deepFolders").innerHTML = "";
            $("deleteFinderBackup").style.display = "none";
            selectedBackupPath = null;
          }
        }
      );
    });
    window.addEventListener("pywebviewready", loadDevices);
  </script>
</body>
</html>"""


def main() -> None:
    inspector = StorageInspector()
    window = webview.create_window(
        "Abdita",
        html=HTML,
        width=1160,
        height=780,
        min_size=(960, 640),
        js_api=inspector,
        transparent=True,
        vibrancy=True,
        background_color='#161618',
    )
    inspector.window = window
    webview.start(debug=platform.system() == "Darwin" and "--debug" in sys.argv)


if __name__ == "__main__":
    main()
