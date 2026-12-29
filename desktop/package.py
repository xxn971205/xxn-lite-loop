"""Build local trial packages from pinned Electron archives. Run from desktop/."""
import argparse
import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

BUILD = Path("build").resolve()
ASSETS = Path("assets").resolve()
VERSION = "45.0.0"
SHA256 = {
    "darwin-arm64": "896c3a50b148e89a158dca08a6996a022ddf39b23aac871e107f5b4087f8caa9",
    "win32-x64": "ae53887a23bb640369c93dbd38c408a2af5c0deb86f2fa76c6c244cb444b7f47",
}


def run(*args):
    subprocess.run(args, check=True)


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def unpack(target, *, runner=False):
    archive = BUILD / f"electron-v{VERSION}-{target}.zip"
    if not archive.exists():
        url = f"https://github.com/electron/electron/releases/download/v{VERSION}/{archive.name}"
        run("curl", "--fail", "--location", "--output", archive, url)
    if digest(archive) != SHA256[target]:
        raise ValueError(f"Check SHA-256 or remove incomplete download: {archive.name}")
    root = BUILD / ("runner" if runner else target)
    if root.exists():
        shutil.rmtree(root)
    root.mkdir()
    if target.startswith("darwin"):
        run("ditto", "-xk", archive, root)
    else:
        with zipfile.ZipFile(archive) as source:
            source.extractall(root)
    return root


def configure(binary, resources):
    # Pinned Electron v1 wire: disable RunAsNode, NODE_OPTIONS and CLI inspector.
    marker = b"dL7pKGdnNz796PbbjQWNKmHXBZaB9tsX\x01\x09"
    data = binary.read_bytes()
    before = marker + b"101100011"
    if data.count(before) != 1:
        raise ValueError("Unexpected Electron fuse layout")
    binary.write_bytes(data.replace(before, marker + b"000000011"))
    (resources / "default_app.asar").unlink()
    shutil.copytree(BUILD / "app", resources / "app")


def mac():
    root = unpack("darwin-arm64")
    folder = root / "image"
    folder.mkdir()
    bundle = (root / "Electron.app").rename(folder / "Lite Loop.app")
    contents = bundle / "Contents"
    frameworks = contents / "Frameworks"
    configure(frameworks / "Electron Framework.framework/Versions/A/Electron Framework", contents / "Resources")
    icon_icns = ASSETS / "icon.icns"
    if icon_icns.is_file():
        shutil.copy2(icon_icns, contents / "Resources/icon.icns")
        (contents / "Resources/electron.icns").unlink(missing_ok=True)
    plist = contents / "Info.plist"
    info = plistlib.loads(plist.read_bytes())
    info.update(CFBundleName="Lite Loop", CFBundleDisplayName="Lite Loop",
                CFBundleIdentifier="com.xxn971205.lite-loop", CFBundleShortVersionString="2.0.0")
    if icon_icns.is_file():
        info["CFBundleIconFile"] = "icon.icns"
    plist.write_bytes(plistlib.dumps(info))
    for license_file in root.glob("LICENSE*"):
        shutil.copy2(license_file, contents / "Resources")
    run("codesign", "--force", "--deep", "--sign", "-", bundle)
    run("codesign", "--verify", "--deep", "--strict", bundle)
    archive = BUILD / "Lite-Loop-arm64.zip"
    archive.unlink(missing_ok=True)
    run("ditto", "-ck", "--keepParent", bundle, archive)
    (folder / "Applications").symlink_to("/Applications")
    image = BUILD / "Lite-Loop-arm64.dmg"
    run("hdiutil", "create", "-ov", "-volname", "Lite Loop", "-srcfolder", folder, "-format", "UDZO", image)
    return [archive, image]


def windows():
    root = unpack("win32-x64")
    binary = (root / "electron.exe").rename(root / "Lite Loop.exe")
    configure(binary, root / "resources")
    for src_name, dst_rel in (("icon.ico", "icon.ico"), ("icon.png", "resources/icon.png")):
        asset = ASSETS / src_name
        if asset.is_file():
            shutil.copy2(asset, root / dst_rel)
    with (BUILD / "remove.nsh").open("w", encoding="utf-8") as script:
        for path in sorted(root.rglob("*"), reverse=True):
            rel = path.relative_to(root).as_posix().replace("/", "\\")
            command = "RMDir" if path.is_dir() else "Delete"
            print(f'{command} "$INSTDIR\\{rel}"', file=script)
    run(os.environ.get("MAKENSIS", "makensis"), "-V2", "installer.nsi")
    return [BUILD / "Lite-Loop-x64.exe"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=["mac", "win", "both", "runner"])
    target = parser.parse_args().platform
    if target == "runner":
        if sys.platform not in {"darwin", "win32"}:
            parser.error("Replay requires macOS arm64 or Windows x64")
        unpack("darwin-arm64" if sys.platform == "darwin" else "win32-x64", runner=True)
        sys.exit(0)
    if target != "win" and sys.platform != "darwin":
        parser.error("macOS packaging requires a Mac")
    for build in {"mac": [mac], "win": [windows], "both": [mac, windows]}[target]:
        for file in build():
            size = file.stat().st_size
            print(file.name, size, digest(file))
            if size > 160 * 1024**2:
                raise ValueError("Package exceeds 160 MiB")
