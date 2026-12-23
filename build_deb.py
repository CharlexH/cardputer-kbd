#!/usr/bin/env python3
"""Build an official CardputerZero AppStore-compliant arm64 .deb package for cardputer-kbd.

Complies strictly with:
  - CardputerZero/packages install_path_policy.py
  - CardputerZero/packages store_meta_policy.py
  - CardputerZero/AppBuilder non-root systemd service requirement (User=pi)
"""

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Optional

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from generate_icon import build_icon  # noqa: E402

RUNTIME_PY_FILES = [
    'app.py',
    'ble_hid.py',
    'daemon.py',
    'hid_descriptors.py',
    'hid_typer.py',
    'keymap.py',
    'pinyin.py',
    'pinyin_data.py',
    'qr_gen.py',
    'screen_lock.py',
    'ui.py',
    'usb_gadget.py',
    'voice.py',
    'web_setup.py',
]

MAINTAINER = 'CharlexH <zghzhhc@gmail.com>'

WRAPPER_SCRIPT = """#!/bin/sh
export OPENBLAS_NUM_THREADS=1
export OMP_NUM_THREADS=1
exec /usr/bin/python3 /usr/share/cardputer-kbd/app.py "$@"
"""

DESKTOP_ENTRY = """[Desktop Entry]
Type=Application
Name=Pocket Keyboard
Comment=USB & Bluetooth Keyboard with Voice Input
Exec=/usr/bin/cardputer-kbd
Icon=share/images/cardputer-kbd.png
Terminal=false
Categories=Utility;HardwareSettings;
StartupNotify=false
"""

SYSTEMD_SERVICE = """[Unit]
Description=CardputerZero USB + BLE HID Keyboard Daemon
After=bluetooth.service sys-kernel-config.mount
Wants=bluetooth.service

[Service]
Type=simple
User=pi
Group=input
SupplementaryGroups=video bluetooth
RuntimeDirectory=cardputer-kbd
RuntimeDirectoryMode=0770
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_RAW CAP_DAC_OVERRIDE
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_RAW CAP_DAC_OVERRIDE
ExecStart=/usr/bin/python3 /usr/share/cardputer-kbd/daemon.py
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
"""

UDEV_RULE = """# Allow input group access to CardputerZero USB HID gadget nodes
SUBSYSTEM=="hidg", GROUP="input", MODE="0660"
"""

POSTINST_SCRIPT = """#!/bin/sh
set -e
for grp in input video bluetooth; do
    if getent group "$grp" >/dev/null && id -u pi >/dev/null 2>&1; then
        usermod -aG "$grp" pi || true
    fi
done
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
fi
if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload || true
    systemctl enable --now cardputer-kbd-daemon.service || true
fi
exit 0
"""

PRERM_SCRIPT = """#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    if command -v systemctl >/dev/null 2>&1; then
        systemctl disable --now cardputer-kbd-daemon.service || true
    fi
fi
exit 0
"""


def write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    os.chmod(path, mode)


def build_deb(output_dir: Optional[Path] = None) -> Path:
    manifest = json.loads((ROOT / 'app-builder.json').read_text(encoding='utf-8'))
    pkg = manifest['package_name']
    version = manifest['version']
    arch = 'arm64'

    out_dir = output_dir or (ROOT / 'build')
    out_dir.mkdir(parents=True, exist_ok=True)
    stage = out_dir / f'_stage_{pkg}_{version}'
    if stage.exists():
        shutil.rmtree(stage)

    # 1. Runtime Python modules under /usr/share/cardputer-kbd/
    app_share = stage / 'usr' / 'share' / pkg
    app_share.mkdir(parents=True, exist_ok=True)
    for fname in RUNTIME_PY_FILES:
        src = ROOT / fname
        if not src.is_file():
            raise FileNotFoundError(f'Missing runtime file: {src}')
        dst = app_share / fname
        shutil.copy2(src, dst)
        os.chmod(dst, 0o755 if fname in ('app.py', 'daemon.py') else 0o644)

    # 2. Executable launcher under /usr/bin/cardputer-kbd
    write_text(stage / 'usr' / 'bin' / pkg, WRAPPER_SCRIPT, mode=0o755)

    # 3. APPLaunch .desktop & 100x100 launcher icon
    write_text(
        stage / 'usr' / 'share' / 'APPLaunch' / 'applications' / f'{pkg}.desktop',
        DESKTOP_ENTRY,
        mode=0o644,
    )
    launcher_icon_path = stage / 'usr' / 'share' / 'APPLaunch' / 'share' / 'images' / f'{pkg}.png'
    launcher_icon_path.parent.mkdir(parents=True, exist_ok=True)
    build_icon(100).save(launcher_icon_path)
    os.chmod(launcher_icon_path, 0o644)

    # Also refresh 256x256 AppStore icon in packaging/icon.png
    store_icon_path = ROOT / 'packaging' / 'icon.png'
    store_icon_path.parent.mkdir(parents=True, exist_ok=True)
    build_icon(256).save(store_icon_path)

    # 4. Non-root systemd service under /usr/lib/systemd/system/
    write_text(
        stage / 'usr' / 'lib' / 'systemd' / 'system' / f'{pkg}-daemon.service',
        SYSTEMD_SERVICE,
        mode=0o644,
    )

    # 5. Compliant udev rule (no RUN/PROGRAM) under /usr/lib/udev/rules.d/
    write_text(
        stage / 'usr' / 'lib' / 'udev' / 'rules.d' / f'99-{pkg}.rules',
        UDEV_RULE,
        mode=0o644,
    )

    # 6. Documentation under /usr/share/doc/cardputer-kbd/
    doc_dir = stage / 'usr' / 'share' / 'doc' / pkg
    doc_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / 'README.md', doc_dir / 'README.md')
    shutil.copy2(ROOT / 'LICENSE', doc_dir / 'copyright')
    shutil.copy2(ROOT / 'NOTICE', doc_dir / 'NOTICE')
    os.chmod(doc_dir / 'README.md', 0o644)
    os.chmod(doc_dir / 'copyright', 0o644)
    os.chmod(doc_dir / 'NOTICE', 0o644)

    # 7. DEBIAN/control, postinst, prerm
    installed_kb = sum(
        p.stat().st_size for p in stage.rglob('*') if p.is_file()
    ) // 1024 + 1

    control = (
        f'Package: {pkg}\n'
        f'Version: {version}\n'
        f'Architecture: {arch}\n'
        f'Maintainer: {MAINTAINER}\n'
        f'Installed-Size: {installed_kb}\n'
        f'Depends: python3, python3-pil, python3-numpy, python3-dbus, python3-gi, pipewire-bin, bluez\n'
        f'Section: APPLaunch\n'
        f'Priority: optional\n'
        f'Homepage: https://github.com/CharlexH/cardputer-kbd\n'
        f'Packaged-Date: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}\n'
        f'Description: Pocket Keyboard - USB & Bluetooth keyboard with voice input\n'
        f' Turn CardputerZero into a plug-and-play USB HID + Bluetooth LE (HOGP)\n'
        f' keyboard and voice input terminal with zero client-side software.\n'
    )
    write_text(stage / 'DEBIAN' / 'control', control, mode=0o644)
    write_text(stage / 'DEBIAN' / 'postinst', POSTINST_SCRIPT, mode=0o755)
    write_text(stage / 'DEBIAN' / 'prerm', PRERM_SCRIPT, mode=0o755)

    os.chmod(stage, 0o755)
    for d in stage.rglob('*'):
        if d.is_dir():
            os.chmod(d, 0o755)

    deb_path = out_dir / f'{pkg}_{version}_{arch}.deb'
    if deb_path.exists():
        deb_path.unlink()

    subprocess.run(['dpkg-deb', '--root-owner-group', '-b', str(stage), str(deb_path)], check=True)
    shutil.rmtree(stage)
    print(f'Built: {deb_path} ({deb_path.stat().st_size} bytes)')
    return deb_path


if __name__ == '__main__':
    build_deb()
