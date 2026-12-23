"""USB Composite HID Gadget manager for CardputerZero (Boot Keyboard + Consumer Control).

Safely coordinates with CardputerZero's stock ADB gadget (adbd.service +
cardputer-adb-hotplug.service) so USB HID works plug-and-play while the Keyboard
app is active and restores ADB cleanly on exit.
"""

import errno
import hashlib
import logging
import os
from pathlib import Path
import select
import subprocess
import time
from typing import Callable, Optional

from hid_descriptors import (
    EMPTY_CONSUMER_REPORT,
    EMPTY_KEYBOARD_REPORT,
    USB_CONSUMER_REPORT_DESC,
    USB_KEYBOARD_REPORT_DESC,
)

LOG = logging.getLogger('cardputer-kbd.usb')

CONFIGFS_ROOT = Path('/sys/kernel/config/usb_gadget')
GADGET_DIR = CONFIGFS_ROOT / 'cardputer_kbd'
UDC_DIR = Path('/sys/class/udc')

# Standard Linux Foundation Multifunction Composite Gadget VID/PID
VID = '0x1d6b'
PID = '0x0104'
MANUFACTURER = 'M5Stack'
PRODUCT = 'CardputerZero Keyboard'


def _device_serial() -> str:
    try:
        mid = Path('/etc/machine-id').read_text().strip()
        suffix = hashlib.sha256(mid.encode()).hexdigest()[:8]
        return f'CardputerZero-KB-{suffix}'
    except OSError:
        return 'CardputerZero-KB-0000'


def _find_udc() -> Optional[str]:
    if not UDC_DIR.exists():
        return None
    entries = sorted(p.name for p in UDC_DIR.iterdir())
    return entries[0] if entries else None


def _run(cmd, check=False, timeout: float = 8.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=check,
        timeout=timeout,
    )


def _service_active(name: str) -> bool:
    res = _run(['systemctl', 'is-active', name])
    return res.returncode == 0 and res.stdout.strip() == 'active'


def _write_text(path: Path, text: str) -> None:
    path.write_text(text)


def _write_bytes(path: Path, data: bytes) -> None:
    path.write_bytes(data)


class UsbHidGadget:
    """Manages /sys/kernel/config/usb_gadget/cardputer_kbd and /dev/hidg0 + /dev/hidg1."""

    def __init__(self, on_led_change: Optional[Callable[[int], None]] = None):
        self.on_led_change = on_led_change
        self.enabled = False
        self.udc_name: Optional[str] = None
        self.kbd_fd: Optional[int] = None
        self.cons_fd: Optional[int] = None
        self.led_mask: int = 0
        self.last_error: str = ''
        self._restore_adb = False
        self._restore_adb_hotplug = False
        self._paused_udc_gadgets: list = []

    def udc_state(self) -> str:
        udc = self.udc_name or _find_udc()
        if not udc:
            return 'no-udc'
        try:
            return (UDC_DIR / udc / 'state').read_text().strip()
        except OSError:
            return 'unknown'

    def usb_sw_is_host(self) -> bool:
        """Detect if CardputerZero's physical USB-SW is in Host position.

        In Host mode, the CM0 is wired to the internal GL852G USB 2.0 Hub (05e3:0610),
        which enumerates under /sys/bus/usb/devices/. In Slave mode, that hub is
        physically disconnected.
        """
        usb_devs = Path('/sys/bus/usb/devices')
        if not usb_devs.exists():
            return False
        for d in usb_devs.iterdir():
            vid_f = d / 'idVendor'
            try:
                if vid_f.exists() and vid_f.read_text().strip().lower() == '05e3':
                    return True
            except OSError:
                continue
        return False

    def is_connected(self) -> bool:
        return self.enabled and self.udc_state() == 'configured'

    def enable(self) -> bool:
        if self.enabled:
            self._ensure_fds()
            return True

        self.last_error = ''
        self.udc_name = _find_udc()
        if not self.udc_name:
            self.last_error = 'No USB Device Controller found'
            LOG.error(self.last_error)
            return False

        # Coordinate with CardputerZero's optional ADB Debug mode (off by default).
        # If running as root, pause/restore ADB systemd units cleanly; under non-root
        # (CardputerZero AppStore policy), unbind idle gadgets or advise turning off ADB.
        self._restore_adb_hotplug = _service_active('cardputer-adb-hotplug.service')
        self._restore_adb = _service_active('adbd.service')
        if os.geteuid() == 0:
            if self._restore_adb_hotplug:
                LOG.info('Pausing cardputer-adb-hotplug.service')
                _run(['systemctl', 'stop', 'cardputer-adb-hotplug.service'])
            if self._restore_adb:
                LOG.info('Pausing adbd.service')
                _run(['systemctl', 'stop', 'adbd.service'])
        else:
            if self._restore_adb and self._restore_adb_hotplug:
                self.last_error = 'Turn off Settings->ADB for USB'
                LOG.warning('ADB debug mode is active; cannot claim UDC as non-root (%s)', self.last_error)
                self._restore_adb = False
                self._restore_adb_hotplug = False
                return False
            self._restore_adb = False
            self._restore_adb_hotplug = False

        # Load kernel modules only if configfs isn't already mounted (stock OS autoloads libcomposite)
        if not CONFIGFS_ROOT.exists() and os.geteuid() == 0:
            _run(['/sbin/modprobe', 'libcomposite'])
            _run(['/sbin/modprobe', 'usb_f_hid'])

        # Unbind any other gadget currently holding our UDC (remembering it to restore on exit)
        self._paused_udc_gadgets = []
        if CONFIGFS_ROOT.exists():
            for g in CONFIGFS_ROOT.iterdir():
                if g.name == 'cardputer_kbd':
                    continue
                udc_file = g / 'UDC'
                try:
                    cur_udc = udc_file.read_text().strip() if udc_file.exists() else ''
                    if cur_udc:
                        LOG.info('Unbinding existing gadget %s (was %s)', g.name, cur_udc)
                        udc_file.write_text('\n')
                        self._paused_udc_gadgets.append((udc_file, cur_udc))
                except OSError as exc:
                    LOG.warning('Could not unbind %s: %s', g.name, exc)

        # Clean up any leftover cardputer_kbd from a prior crash
        if GADGET_DIR.exists():
            self._teardown_configfs()

        try:
            self._setup_configfs()
            _write_text(GADGET_DIR / 'UDC', self.udc_name + '\n')
            self.enabled = True
            self._wait_for_hidg_nodes()
            self._ensure_fds()
            LOG.info('USB HID gadget bound to %s (state=%s)', self.udc_name, self.udc_state())
            return True
        except Exception as exc:
            self.last_error = f'USB gadget setup failed: {exc}'
            LOG.exception(self.last_error)
            self._teardown_configfs()
            self.enabled = False
            self._restore_adb_services()
            return False

    def _setup_configfs(self) -> None:
        GADGET_DIR.mkdir(parents=True, exist_ok=True)
        _write_text(GADGET_DIR / 'idVendor', VID)
        _write_text(GADGET_DIR / 'idProduct', PID)
        _write_text(GADGET_DIR / 'bcdDevice', '0x0100')
        _write_text(GADGET_DIR / 'bcdUSB', '0x0200')
        _write_text(GADGET_DIR / 'bDeviceClass', '0x00')
        _write_text(GADGET_DIR / 'bDeviceSubClass', '0x00')
        _write_text(GADGET_DIR / 'bDeviceProtocol', '0x00')

        strings_dir = GADGET_DIR / 'strings' / '0x409'
        strings_dir.mkdir(parents=True, exist_ok=True)
        _write_text(strings_dir / 'serialnumber', _device_serial())
        _write_text(strings_dir / 'manufacturer', MANUFACTURER)
        _write_text(strings_dir / 'product', PRODUCT)

        cfg_dir = GADGET_DIR / 'configs' / 'c.1'
        cfg_strings = cfg_dir / 'strings' / '0x409'
        cfg_strings.mkdir(parents=True, exist_ok=True)
        _write_text(cfg_strings / 'configuration', 'USB HID Keyboard')
        _write_text(cfg_dir / 'MaxPower', '120')
        _write_text(cfg_dir / 'bmAttributes', '0x80')

        # Interface 0: Standard 8-byte Boot Protocol Keyboard
        fn_kbd = GADGET_DIR / 'functions' / 'hid.usb0'
        fn_kbd.mkdir(parents=True, exist_ok=True)
        _write_text(fn_kbd / 'protocol', '1')
        _write_text(fn_kbd / 'subclass', '1')
        _write_text(fn_kbd / 'report_length', '8')
        _write_bytes(fn_kbd / 'report_desc', USB_KEYBOARD_REPORT_DESC)

        # Interface 1: 2-byte Consumer Control (Volume / Media / Brightness)
        fn_cons = GADGET_DIR / 'functions' / 'hid.usb1'
        fn_cons.mkdir(parents=True, exist_ok=True)
        _write_text(fn_cons / 'protocol', '0')
        _write_text(fn_cons / 'subclass', '0')
        _write_text(fn_cons / 'report_length', '2')
        _write_bytes(fn_cons / 'report_desc', USB_CONSUMER_REPORT_DESC)

        for name in ('hid.usb0', 'hid.usb1'):
            link = cfg_dir / name
            if not link.exists():
                os.symlink(GADGET_DIR / 'functions' / name, link)

    def _wait_for_hidg_nodes(self, timeout: float = 1.5) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if Path('/dev/hidg0').exists() and Path('/dev/hidg1').exists():
                return
            time.sleep(0.05)

    def _ensure_fds(self) -> None:
        if self.kbd_fd is None and Path('/dev/hidg0').exists():
            try:
                self.kbd_fd = os.open('/dev/hidg0', os.O_RDWR | os.O_NONBLOCK)
            except OSError as exc:
                LOG.warning('Failed to open /dev/hidg0: %s', exc)
        if self.cons_fd is None and Path('/dev/hidg1').exists():
            try:
                self.cons_fd = os.open('/dev/hidg1', os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                LOG.warning('Failed to open /dev/hidg1: %s', exc)

    def _close_fds(self) -> None:
        for attr in ('kbd_fd', 'cons_fd'):
            fd = getattr(self, attr)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, attr, None)

    def _write_hidg(self, attr: str, data: bytes) -> bool:
        if not self.enabled or self.udc_state() != 'configured':
            return False
        self._ensure_fds()
        fd = getattr(self, attr)
        if fd is None:
            return False
        try:
            _, writable, _ = select.select([], [fd], [], 0.015)
            if not writable:
                return False
            os.write(fd, data)
            return True
        except BlockingIOError:
            return False
        except OSError as exc:
            if exc.errno in (errno.ESHUTDOWN, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            LOG.warning('USB HID write error (%s): %s; reopening', attr, exc)
            try:
                os.close(fd)
            except OSError:
                pass
            setattr(self, attr, None)
            return False

    def send_keyboard_report(self, report: bytes) -> bool:
        if len(report) != 8:
            raise ValueError(f'Keyboard report must be 8 bytes, got {len(report)}')
        return self._write_hidg('kbd_fd', report)

    def send_consumer_report(self, report: bytes) -> bool:
        if len(report) != 2:
            raise ValueError(f'Consumer report must be 2 bytes, got {len(report)}')
        return self._write_hidg('cons_fd', report)

    def poll_leds(self) -> Optional[int]:
        """Non-blocking read of 1-byte host LED Output Report (CapsLock/NumLock/ScrollLock)."""
        if not self.enabled or self.kbd_fd is None:
            return None
        try:
            readable, _, _ = select.select([self.kbd_fd], [], [], 0)
            if not readable:
                return None
            data = os.read(self.kbd_fd, 8)
            if data:
                new_mask = data[-1]
                if new_mask != self.led_mask:
                    self.led_mask = new_mask
                    if self.on_led_change:
                        self.on_led_change(new_mask)
                return new_mask
        except BlockingIOError:
            pass
        except OSError:
            pass
        return None

    def release_all(self) -> None:
        if self.is_connected():
            self.send_keyboard_report(EMPTY_KEYBOARD_REPORT)
            self.send_consumer_report(EMPTY_CONSUMER_REPORT)

    def _teardown_configfs(self) -> None:
        if not GADGET_DIR.exists():
            return
        try:
            udc_file = GADGET_DIR / 'UDC'
            if udc_file.exists():
                udc_file.write_text('\n')
        except OSError:
            pass

        for path in [
            GADGET_DIR / 'configs' / 'c.1' / 'hid.usb0',
            GADGET_DIR / 'configs' / 'c.1' / 'hid.usb1',
        ]:
            try:
                if path.is_symlink() or path.exists():
                    path.unlink()
            except OSError:
                pass

        for d in [
            GADGET_DIR / 'configs' / 'c.1' / 'strings' / '0x409',
            GADGET_DIR / 'configs' / 'c.1',
            GADGET_DIR / 'functions' / 'hid.usb0',
            GADGET_DIR / 'functions' / 'hid.usb1',
            GADGET_DIR / 'strings' / '0x409',
            GADGET_DIR,
        ]:
            try:
                if d.exists():
                    d.rmdir()
            except OSError:
                pass

    def _restore_adb_services(self) -> None:
        if os.geteuid() == 0:
            if self._restore_adb:
                LOG.info('Restoring adbd.service')
                _run(['systemctl', 'start', 'adbd.service'])
                self._restore_adb = False
            if self._restore_adb_hotplug:
                LOG.info('Restoring cardputer-adb-hotplug.service')
                _run(['systemctl', 'start', 'cardputer-adb-hotplug.service'])
                self._restore_adb_hotplug = False
        for udc_file, old_udc in self._paused_udc_gadgets:
            try:
                if udc_file.exists():
                    LOG.info('Restoring gadget UDC %s -> %s', udc_file, old_udc)
                    udc_file.write_text(old_udc + '\n')
            except OSError:
                pass
        self._paused_udc_gadgets = []

    def disable(self) -> None:
        if not self.enabled and not GADGET_DIR.exists():
            return
        self.release_all()
        self._close_fds()
        self._teardown_configfs()
        self.enabled = False
        self.led_mask = 0
        self._restore_adb_services()
        LOG.info('USB HID gadget disabled')
