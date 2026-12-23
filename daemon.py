#!/usr/bin/python3
"""Root HID daemon for CardputerZero Pocket Keyboard.

Owns both USB Composite HID Gadget (/dev/hidg0, /dev/hidg1) and BlueZ BLE HOGP
peripheral, exposing a local Unix domain socket (/run/cardputer-kbd/daemon.sock,
group 'input', mode 0660) so the user-space CardputerZero UI app needs no sudo.

Automatically releases keys and restores ADB / Bluetooth BR/EDR when the active
UI client disconnects or the service stops.
"""

import grp
import json
import logging
import os
from pathlib import Path
import signal
import socket
import sys
from typing import Dict, Optional

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

from ble_hid import BleHidManager, DEVICE_LOCAL_NAME
from hid_descriptors import EMPTY_CONSUMER_REPORT, EMPTY_KEYBOARD_REPORT
from usb_gadget import UsbHidGadget

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
)
LOG = logging.getLogger('cardputer-kbd.daemon')

SOCK_DIR = Path('/run/cardputer-kbd')
SOCK_PATH = SOCK_DIR / 'daemon.sock'


class HidDaemon:
    def __init__(self, loop: GLib.MainLoop):
        self.loop = loop
        self.bus = dbus.SystemBus()
        self.usb = UsbHidGadget(on_led_change=self._on_usb_led)
        self.ble = BleHidManager(
            self.bus,
            on_led_change=self._on_ble_led,
            on_state_change=self._broadcast_status,
        )

        # Output routing: 'AUTO' (USB if connected else BLE), 'USB', 'BLE', 'BOTH'
        self.route = 'AUTO'
        self.session_active = False
        self.led_mask = 0
        self._last_udc_state = ''
        self._last_usb_sw_host: Optional[bool] = None

        self.server_sock: Optional[socket.socket] = None
        self.clients: Dict[int, socket.socket] = {}
        self.client_bufs: Dict[int, bytes] = {}
        self.client_watches: Dict[int, int] = {}

    def _on_usb_led(self, mask: int) -> None:
        self.led_mask = mask
        self._broadcast_status()

    def _on_ble_led(self, mask: int) -> None:
        self.led_mask = mask
        self._broadcast_status()

    def start(self) -> None:
        SOCK_DIR.mkdir(parents=True, exist_ok=True)
        try:
            input_gid = grp.getgrnam('input').gr_gid
        except KeyError:
            input_gid = os.getegid()
        try:
            os.chown(SOCK_DIR, -1, input_gid)
        except OSError:
            pass
        try:
            os.chmod(SOCK_DIR, 0o770)
        except OSError:
            pass

        if SOCK_PATH.exists():
            SOCK_PATH.unlink()

        self.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server_sock.setblocking(False)
        self.server_sock.bind(str(SOCK_PATH))
        try:
            os.chown(SOCK_PATH, -1, input_gid)
        except OSError:
            pass
        os.chmod(SOCK_PATH, 0o660)
        self.server_sock.listen(4)

        GLib.io_add_watch(self.server_sock.fileno(), GLib.IO_IN, self._on_accept)
        GLib.timeout_add(150, self._periodic_tick)
        LOG.info('HID daemon listening on %s', SOCK_PATH)

    def _periodic_tick(self) -> bool:
        if self.usb.enabled:
            self.usb.poll_leds()
            st = self.usb.udc_state()
            sw_host = self.usb.usb_sw_is_host()
            if st != self._last_udc_state or sw_host != self._last_usb_sw_host:
                if st != self._last_udc_state:
                    LOG.info('USB UDC state -> %s', st)
                if sw_host != self._last_usb_sw_host:
                    LOG.info('USB-SW host hub detected -> %s', sw_host)
                self._last_udc_state = st
                self._last_usb_sw_host = sw_host
                self._broadcast_status()
        return True

    def _on_accept(self, _fd, _cond) -> bool:
        assert self.server_sock is not None
        while True:
            try:
                conn, _ = self.server_sock.accept()
            except BlockingIOError:
                break
            conn.setblocking(False)
            cfd = conn.fileno()
            self.clients[cfd] = conn
            self.client_bufs[cfd] = b''
            self.client_watches[cfd] = GLib.io_add_watch(
                cfd,
                GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                self._on_client_event,
            )
            LOG.info('Client connected (fd=%d, total=%d)', cfd, len(self.clients))
            self._send_to_client(cfd, {'type': 'status', **self.status_dict()})
        return True

    def _drop_client(self, cfd: int) -> None:
        watch = self.client_watches.pop(cfd, None)
        if watch is not None:
            GLib.source_remove(watch)
        conn = self.clients.pop(cfd, None)
        self.client_bufs.pop(cfd, None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        LOG.info('Client disconnected (fd=%d, remaining=%d)', cfd, len(self.clients))
        if not self.clients and self.session_active:
            LOG.info('Last client disconnected; deactivating HID session cleanly')
            self.deactivate_session()

    def _on_client_event(self, cfd: int, cond) -> bool:
        conn = self.clients.get(cfd)
        if conn is None:
            return False
        if cond & (GLib.IO_HUP | GLib.IO_ERR):
            self._drop_client(cfd)
            return False
        try:
            chunk = conn.recv(4096)
        except BlockingIOError:
            return True
        except OSError:
            self._drop_client(cfd)
            return False

        if not chunk:
            self._drop_client(cfd)
            return False

        buf = self.client_bufs.get(cfd, b'') + chunk
        while b'\n' in buf:
            line, buf = buf.split(b'\n', 1)
            if line.strip():
                self._handle_message(cfd, line)
        self.client_bufs[cfd] = buf
        return True

    def _send_to_client(self, cfd: int, payload: dict) -> None:
        conn = self.clients.get(cfd)
        if conn is None:
            return
        try:
            conn.sendall((json.dumps(payload, separators=(',', ':')) + '\n').encode('utf-8'))
        except OSError:
            self._drop_client(cfd)

    def _broadcast_status(self) -> None:
        if not self.clients:
            return
        msg = {'type': 'status', **self.status_dict()}
        for cfd in list(self.clients.keys()):
            self._send_to_client(cfd, msg)

    def status_dict(self) -> dict:
        usb_state = self.usb.udc_state() if self.usb.enabled else 'off'
        usb_conn = self.usb.is_connected()
        ble_conn = self.ble.is_connected()
        ble_sub = bool(self.ble.app and self.ble.app.is_subscribed) if self.ble.enabled else False
        return {
            'session_active': self.session_active,
            'route': self.route,
            'usb_enabled': self.usb.enabled,
            'usb_state': usb_state,
            'usb_connected': usb_conn,
            'usb_sw_host': self.usb.usb_sw_is_host(),
            'usb_error': self.usb.last_error,
            'ble_enabled': self.ble.enabled,
            'ble_connected': ble_conn,
            'ble_subscribed': ble_sub,
            'ble_pairing': self.ble.pairing,
            'ble_advertising': self.ble.advertising,
            'ble_name': DEVICE_LOCAL_NAME,
            'ble_host': self.ble.connected_device_name(),
            'ble_host_is_apple': self.ble.connected_host_is_apple(),
            'ble_error': self.ble.last_error,
            'ble_devices': self.ble.list_devices() if self.ble.enabled else [],
            'led_mask': self.led_mask,
        }

    def activate_session(self, enable_usb: bool = True, enable_ble: bool = True) -> None:
        self.session_active = True
        if enable_usb and not self.usb.enabled:
            self.usb.enable()
        if enable_ble and not self.ble.enabled:
            self.ble.enable(start_pairing=False)
        self._last_udc_state = self.usb.udc_state() if self.usb.enabled else 'off'
        self._broadcast_status()

    def deactivate_session(self) -> None:
        self.session_active = False
        self.usb.release_all()
        self.ble.release_all()
        self.usb.disable()
        self.ble.disable()
        self.led_mask = 0
        self._broadcast_status()

    def _dispatch_targets(self):
        usb_ready = self.usb.is_connected()
        ble_ready = self.ble.is_connected()
        if self.route == 'USB':
            return usb_ready, False
        if self.route == 'BLE':
            return False, ble_ready
        if self.route == 'BOTH':
            return usb_ready, ble_ready
        # AUTO: prefer USB when attached, otherwise BLE
        if usb_ready:
            return True, False
        return False, ble_ready

    def _handle_message(self, cfd: int, raw: bytes) -> None:
        try:
            msg = json.loads(raw.decode('utf-8'))
        except Exception as exc:
            LOG.warning('Bad JSON from client %d: %s', cfd, exc)
            return

        cmd = msg.get('cmd')
        if cmd == 'kbd':
            rep = bytes.fromhex(msg['report'])
            to_usb, to_ble = self._dispatch_targets()
            if to_usb:
                self.usb.send_keyboard_report(rep)
            if to_ble:
                self.ble.send_keyboard_report(rep)
            return

        if cmd == 'consumer':
            rep = bytes.fromhex(msg['report'])
            to_usb, to_ble = self._dispatch_targets()
            if to_usb:
                self.usb.send_consumer_report(rep)
            if to_ble:
                self.ble.send_consumer_report(rep)
            return

        if cmd == 'release_all':
            self.usb.send_keyboard_report(EMPTY_KEYBOARD_REPORT)
            self.usb.send_consumer_report(EMPTY_CONSUMER_REPORT)
            self.ble.send_keyboard_report(EMPTY_KEYBOARD_REPORT)
            self.ble.send_consumer_report(EMPTY_CONSUMER_REPORT)
            return

        if cmd == 'activate':
            self.activate_session(
                enable_usb=bool(msg.get('usb', True)),
                enable_ble=bool(msg.get('ble', True)),
            )
            return

        if cmd == 'deactivate':
            self.deactivate_session()
            return

        if cmd == 'set_route':
            route = msg.get('route', 'AUTO')
            if route in ('AUTO', 'USB', 'BLE', 'BOTH'):
                # Release keys on previous route before switching to prevent stuck keys
                self.usb.release_all()
                self.ble.release_all()
                self.route = route
                self._broadcast_status()
            return

        if cmd == 'ble_pair_start':
            if not self.ble.enabled:
                self.ble.enable(start_pairing=True)
            else:
                self.ble.start_pairing()
            self._broadcast_status()
            return

        if cmd == 'ble_pair_stop':
            self.ble.stop_pairing()
            self._broadcast_status()
            return

        if cmd == 'ble_connect':
            addr = msg.get('address', '')
            if addr:
                self.ble.connect_device(addr)
            return

        if cmd == 'ble_disconnect':
            addr = msg.get('address', '')
            if addr:
                self.ble.disconnect_device(addr)
            return

        if cmd == 'ble_remove':
            addr = msg.get('address', '')
            if addr:
                self.ble.remove_device(addr)
            return

        if cmd == 'ble_cycle':
            ok, info = self.ble.cycle_next_device()
            self._send_to_client(cfd, {'type': 'toast', 'text': info, 'ok': ok})
            self._broadcast_status()
            return

        if cmd == 'status':
            self._send_to_client(cfd, {'type': 'status', **self.status_dict()})
            return

    def shutdown(self) -> None:
        LOG.info('Shutting down HID daemon')
        self.deactivate_session()
        for cfd in list(self.clients.keys()):
            self._drop_client(cfd)
        if self.server_sock is not None:
            try:
                self.server_sock.close()
            except OSError:
                pass
            self.server_sock = None
        if SOCK_PATH.exists():
            try:
                SOCK_PATH.unlink()
            except OSError:
                pass


def main() -> int:
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    loop = GLib.MainLoop()
    daemon = HidDaemon(loop)

    def _on_signal(_signum=None, _frame=None):
        GLib.idle_add(loop.quit)
        return False

    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, _on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, _on_signal)

    try:
        daemon.start()
        loop.run()
    finally:
        daemon.shutdown()
    return 0


if __name__ == '__main__':
    sys.exit(main())
