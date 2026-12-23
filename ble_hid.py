"""BlueZ 5.82 BLE HID over GATT Profile (HOGP) Peripheral for CardputerZero.

Exposes:
  - HID Service (0x1812):
      * 0x2A4A HID Information (read)
      * 0x2A4B Report Map (encrypt-read -> triggers LE Secure Connections pairing)
      * 0x2A4C HID Control Point (write-without-response)
      * 0x2A4E Protocol Mode (read, write-without-response)
      * 0x2A4D Input Report (Keyboard, Report ID 1) + 0x2908 Report Reference
      * 0x2A4D Output Report (LEDs, Report ID 1) + 0x2908 Report Reference
      * 0x2A4D Input Report (Consumer, Report ID 2) + 0x2908 Report Reference
      * 0x2A22 Boot Keyboard Input Report
      * 0x2A32 Boot Keyboard Output Report
  - Battery Service (0x180F):
      * 0x2A19 Battery Level (live bq27220 gauge)
  - Primary LE Advertisement via kernel MGMT_OP_ADD_ADVERTISING (0x003E):
      * Embeds Complete Local Name ("Cardputer KB"), 16-bit HID UUID (0x1812),
        and Keyboard Appearance (0x03C1) directly in ADV_IND so macOS / iOS /
        Android / Windows display the proper name & keyboard icon immediately.
  - NoInputNoOutput Pairing Agent for 1-click JustWorks LE Secure Connections bonding.
"""

import ctypes
import logging
from pathlib import Path
import socket
import struct
import time
from typing import Callable, Dict, List, Optional, Tuple

import dbus
import dbus.exceptions
import dbus.service
from gi.repository import GLib

from hid_descriptors import BLE_REPORT_MAP, EMPTY_CONSUMER_REPORT, EMPTY_KEYBOARD_REPORT

LOG = logging.getLogger('cardputer-kbd.ble')

BLUEZ_SERVICE = 'org.bluez'
ADAPTER_PATH = '/org/bluez/hci0'
ADAPTER_IFACE = 'org.bluez.Adapter1'
DEVICE_IFACE = 'org.bluez.Device1'
GATT_MANAGER_IFACE = 'org.bluez.GattManager1'
AGENT_MANAGER_IFACE = 'org.bluez.AgentManager1'

GATT_SERVICE_IFACE = 'org.bluez.GattService1'
GATT_CHRC_IFACE = 'org.bluez.GattCharacteristic1'
GATT_DESC_IFACE = 'org.bluez.GattDescriptor1'
AGENT_IFACE = 'org.bluez.Agent1'

DBUS_OM_IFACE = 'org.freedesktop.DBus.ObjectManager'
DBUS_PROP_IFACE = 'org.freedesktop.DBus.Properties'

APP_PATH = '/com/cardputer/hid'
AGENT_PATH = '/com/cardputer/hid/agent'
DEVICE_LOCAL_NAME = 'Cardputer KB'
APPEARANCE_KEYBOARD = 0x03C1

# Linux Kernel Bluetooth Management API (net/bluetooth/mgmt.h)
MGMT_OP_READ_INFO = 0x0004
MGMT_OP_SET_POWERED = 0x0005
MGMT_OP_SET_CONNECTABLE = 0x0007
MGMT_OP_SET_BONDABLE = 0x0009
MGMT_OP_SET_LE = 0x000D
MGMT_OP_SET_DEV_CLASS = 0x000E
MGMT_OP_SET_LOCAL_NAME = 0x000F
MGMT_OP_SET_IO_CAPABILITY = 0x0018
MGMT_OP_SET_BREDR = 0x002A
MGMT_OP_SET_SECURE_CONN = 0x002D
MGMT_OP_ADD_ADVERTISING = 0x003E
MGMT_OP_REMOVE_ADVERTISING = 0x003F
MGMT_OP_SET_APPEARANCE = 0x0042

MGMT_EV_CMD_COMPLETE = 0x0001
MGMT_EV_CMD_STATUS = 0x0002
MGMT_EV_DEVICE_CONNECTED = 0x000B
MGMT_EV_DEVICE_DISCONNECTED = 0x000C
MGMT_EV_CONNECT_FAILED = 0x000D
MGMT_EV_AUTH_FAILED = 0x0011
MGMT_EV_NEW_LTK = 0x001B

MGMT_SETTING_BREDR = 0x00000080

MGMT_ADV_FLAG_CONNECTABLE = 0x00000001
MGMT_ADV_FLAG_DISCOV = 0x00000002
MGMT_ADV_FLAG_MANAGED_FLAGS = 0x00000008


def _read_battery_pct() -> int:
    for p in (
        Path('/sys/class/power_supply/bq27220-0/capacity'),
        Path('/sys/class/power_supply/BAT0/capacity'),
    ):
        try:
            val = int(p.read_text().strip())
            return max(0, min(100, val))
        except (OSError, ValueError):
            continue
    return 100


def _ad_elem(ad_type: int, payload: bytes) -> bytes:
    return bytes([len(payload) + 1, ad_type]) + payload


def _build_adv_payloads(local_name: str) -> Tuple[bytes, bytes]:
    """Build primary ADV_IND and SCAN_RSP payloads (both <= 28 bytes for flags margin)."""
    name_bytes = local_name.encode('utf-8')[:14]
    # Primary ADV_IND: UUID 0x1812 (4B) + Appearance 0x03C1 (4B) + Complete Local Name (2+12=14B) = 22B
    # Kernel adds 3B Flags (0x06) when MGMT_ADV_FLAG_MANAGED_FLAGS is set -> 25B <= 31B!
    adv_data = (
        _ad_elem(0x03, struct.pack('<H', 0x1812))
        + _ad_elem(0x19, struct.pack('<H', APPEARANCE_KEYBOARD))
        + _ad_elem(0x09, name_bytes)
    )
    # Scan Response: Complete Local Name + 16-bit Service UUIDs (1812, 180F)
    scan_rsp = (
        _ad_elem(0x09, name_bytes)
        + _ad_elem(0x03, struct.pack('<HH', 0x1812, 0x180F))
    )
    return adv_data, scan_rsp


class BtMgmtSocket:
    """Direct kernel HCI_CHANNEL_CONTROL client (no btmgmt subprocess hangs)."""

    def __init__(self, index: int = 0, timeout: float = 2.0):
        self.index = index
        self.timeout = timeout
        self.sock: Optional[socket.socket] = None

    def open(self) -> 'BtMgmtSocket':
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
        s.settimeout(self.timeout)
        libc = ctypes.CDLL(None, use_errno=True)
        addr = struct.pack('<HHH', socket.AF_BLUETOOTH, 0xFFFF, 3)  # HCI_DEV_NONE, HCI_CHANNEL_CONTROL
        if libc.bind(s.fileno(), addr, len(addr)) != 0:
            err = ctypes.get_errno()
            s.close()
            raise OSError(err, f'HCI_CHANNEL_CONTROL bind failed (errno={err})')
        self.sock = s
        return self

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def __enter__(self) -> 'BtMgmtSocket':
        return self.open()

    def __exit__(self, *_exc) -> None:
        self.close()

    def cmd(self, opcode: int, param: bytes = b'') -> Tuple[int, bytes]:
        assert self.sock is not None
        self.sock.send(struct.pack('<HHH', opcode, self.index, len(param)) + param)
        deadline = time.monotonic() + self.timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f'MGMT opcode {opcode:#06x} timed out')
            self.sock.settimeout(rem)
            pkt = self.sock.recv(1024)
            if len(pkt) < 9:
                continue
            ev, idx, plen = struct.unpack_from('<HHH', pkt, 0)
            if idx != self.index:
                continue
            if ev in (MGMT_EV_CMD_COMPLETE, MGMT_EV_CMD_STATUS):
                c_op, status = struct.unpack_from('<HB', pkt, 6)
                if c_op == opcode:
                    payload = pkt[9:6 + plen] if ev == MGMT_EV_CMD_COMPLETE else b''
                    return status, payload

    def read_current_settings(self) -> int:
        status, payload = self.cmd(MGMT_OP_READ_INFO)
        if status != 0 or len(payload) < 17:
            return 0
        _sup, cur = struct.unpack_from('<II', payload, 9)
        return cur

    def set_local_name(self, name: str, short_name: str = '') -> int:
        nb = name.encode('utf-8')[:248]
        sb = (short_name or name).encode('utf-8')[:10]
        param = nb.ljust(249, b'\x00') + sb.ljust(11, b'\x00')
        status, _ = self.cmd(MGMT_OP_SET_LOCAL_NAME, param)
        return status

    def set_appearance(self, appearance: int) -> int:
        status, _ = self.cmd(MGMT_OP_SET_APPEARANCE, struct.pack('<H', appearance))
        return status

    def add_advertising(self, instance: int, discoverable: bool, local_name: str) -> int:
        adv_data, scan_rsp = _build_adv_payloads(local_name)
        flags = MGMT_ADV_FLAG_CONNECTABLE | MGMT_ADV_FLAG_MANAGED_FLAGS
        if discoverable:
            flags |= MGMT_ADV_FLAG_DISCOV
        param = (
            struct.pack('<BIHHBB', instance, flags, 0, 0, len(adv_data), len(scan_rsp))
            + adv_data
            + scan_rsp
        )
        status, _ = self.cmd(MGMT_OP_ADD_ADVERTISING, param)
        return status

    def remove_advertising(self, instance: int = 1) -> int:
        status, _ = self.cmd(MGMT_OP_REMOVE_ADVERTISING, struct.pack('<B', instance))
        return status


def _tune_apple_ble_conn_params() -> None:
    """Apply Apple Accessory Design Guidelines BLE connection interval defaults."""
    base = Path('/sys/kernel/debug/bluetooth/hci0')
    params = {
        'conn_min_interval': '12',     # 15 ms (12 * 1.25ms)
        'conn_max_interval': '24',     # 30 ms (24 * 1.25ms)
        'conn_latency': '0',
        'supervision_timeout': '400',  # 4000 ms (400 * 10ms)
    }
    for key, val in params.items():
        p = base / key
        try:
            if p.exists():
                p.write_text(val + '\n')
        except OSError:
            pass


def _to_dbus_bytes(data: bytes) -> dbus.Array:
    return dbus.Array([dbus.Byte(b) for b in data], signature='y')


class InvalidArgsException(dbus.exceptions.DBusException):
    _dbus_error_name = 'org.freedesktop.DBus.Error.InvalidArgs'


class NotSupportedException(dbus.exceptions.DBusException):
    _dbus_error_name = 'org.bluez.Error.NotSupported'


class GattDescriptor(dbus.service.Object):
    def __init__(self, bus, path: str, uuid: str, flags: List[str], chrc_path: str, value: bytes):
        self.path = path
        self.uuid = uuid
        self.flags = flags
        self.chrc_path = chrc_path
        self.value = value
        super().__init__(bus, path)

    def get_properties(self):
        return {
            GATT_DESC_IFACE: {
                'Characteristic': dbus.ObjectPath(self.chrc_path),
                'UUID': self.uuid,
                'Flags': dbus.Array(self.flags, signature='s'),
            }
        }

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='ss', out_signature='v')
    def Get(self, interface, prop):
        props = self.GetAll(interface)
        if prop not in props:
            raise InvalidArgsException()
        return props[prop]

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface):
        if interface != GATT_DESC_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[GATT_DESC_IFACE]

    @dbus.service.method(GATT_DESC_IFACE, in_signature='a{sv}', out_signature='ay')
    def ReadValue(self, options):
        offset = int(options.get('offset', 0))
        LOG.info('Desc ReadValue %s (%s) offset=%d', self.uuid, self.path, offset)
        return _to_dbus_bytes(self.value[offset:])

    @dbus.service.method(GATT_DESC_IFACE, in_signature='aya{sv}')
    def WriteValue(self, value, options):
        raise NotSupportedException()


class GattCharacteristic(dbus.service.Object):
    def __init__(
        self,
        bus,
        path: str,
        uuid: str,
        flags: List[str],
        service_path: str,
        value: bytes = b'',
        on_write: Optional[Callable[[bytes], None]] = None,
        on_read: Optional[Callable[[], bytes]] = None,
        on_notify_change: Optional[Callable[[bool], None]] = None,
    ):
        self.path = path
        self.uuid = uuid
        self.flags = flags
        self.service_path = service_path
        self.value = value
        self.notifying = False
        self.descriptors: List[GattDescriptor] = []
        self._on_write = on_write
        self._on_read = on_read
        self._on_notify_change = on_notify_change
        super().__init__(bus, path)

    def add_descriptor(self, uuid: str, flags: List[str], value: bytes) -> GattDescriptor:
        idx = len(self.descriptors)
        desc = GattDescriptor(
            self.connection,
            f'{self.path}/desc{idx}',
            uuid,
            flags,
            self.path,
            value,
        )
        self.descriptors.append(desc)
        return desc

    def get_properties(self):
        return {
            GATT_CHRC_IFACE: {
                'Service': dbus.ObjectPath(self.service_path),
                'UUID': self.uuid,
                'Flags': dbus.Array(self.flags, signature='s'),
                'Descriptors': dbus.Array([dbus.ObjectPath(d.path) for d in self.descriptors], signature='o'),
            }
        }

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='ss', out_signature='v')
    def Get(self, interface, prop):
        props = self.GetAll(interface)
        if prop not in props:
            raise InvalidArgsException()
        return props[prop]

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface):
        if interface != GATT_CHRC_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[GATT_CHRC_IFACE]

    @dbus.service.method(GATT_CHRC_IFACE, in_signature='a{sv}', out_signature='ay')
    def ReadValue(self, options):
        if self._on_read is not None:
            self.value = self._on_read()
        offset = int(options.get('offset', 0))
        LOG.info('Chrc ReadValue %s (%s) offset=%d len=%d', self.uuid, self.path, offset, len(self.value))
        return _to_dbus_bytes(self.value[offset:])

    @dbus.service.method(GATT_CHRC_IFACE, in_signature='aya{sv}')
    def WriteValue(self, value, options):
        raw = bytes(int(b) for b in value)
        self.value = raw
        LOG.info('Chrc WriteValue %s (%s) data=%s', self.uuid, self.path, raw.hex())
        if self._on_write is not None:
            self._on_write(raw)

    @dbus.service.method(GATT_CHRC_IFACE)
    def StartNotify(self):
        if not self.notifying:
            self.notifying = True
            LOG.info('StartNotify on %s (%s)', self.uuid, self.path)
            if self._on_notify_change:
                self._on_notify_change(True)

    @dbus.service.method(GATT_CHRC_IFACE)
    def StopNotify(self):
        if self.notifying:
            self.notifying = False
            LOG.info('StopNotify on %s (%s)', self.uuid, self.path)
            if self._on_notify_change:
                self._on_notify_change(False)

    @dbus.service.signal(DBUS_PROP_IFACE, signature='sa{sv}as')
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

    def notify(self, data: bytes) -> bool:
        self.value = data
        if not self.notifying:
            return False
        self.PropertiesChanged(GATT_CHRC_IFACE, {'Value': _to_dbus_bytes(data)}, [])
        return True


class GattService(dbus.service.Object):
    def __init__(self, bus, path: str, uuid: str, primary: bool = True):
        self.path = path
        self.uuid = uuid
        self.primary = primary
        self.characteristics: List[GattCharacteristic] = []
        super().__init__(bus, path)

    def add_characteristic(self, *args, **kwargs) -> GattCharacteristic:
        idx = len(self.characteristics)
        chrc = GattCharacteristic(self.connection, f'{self.path}/char{idx}', *args, service_path=self.path, **kwargs)
        self.characteristics.append(chrc)
        return chrc

    def get_properties(self):
        return {
            GATT_SERVICE_IFACE: {
                'UUID': self.uuid,
                'Primary': dbus.Boolean(self.primary),
                'Characteristics': dbus.Array([dbus.ObjectPath(c.path) for c in self.characteristics], signature='o'),
            }
        }

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='ss', out_signature='v')
    def Get(self, interface, prop):
        props = self.GetAll(interface)
        if prop not in props:
            raise InvalidArgsException()
        return props[prop]

    @dbus.service.method(DBUS_PROP_IFACE, in_signature='s', out_signature='a{sv}')
    def GetAll(self, interface):
        if interface != GATT_SERVICE_IFACE:
            raise InvalidArgsException()
        return self.get_properties()[GATT_SERVICE_IFACE]


class HidGattApplication(dbus.service.Object):
    def __init__(self, bus, on_led_change: Optional[Callable[[int], None]] = None,
                 on_notify_state: Optional[Callable[[], None]] = None):
        self.path = APP_PATH
        self.services: List[GattService] = []
        self.protocol_mode = 1  # 1 = Report Protocol, 0 = Boot Protocol
        self.suspended = False
        self.led_mask = 0
        self._on_led_change = on_led_change
        self._on_notify_state = on_notify_state
        super().__init__(bus, APP_PATH)

        # --- Service 0: Human Interface Device (0x1812) ---
        # Strictly follows Bluetooth SIG HOGP 1.0 Table 3.1 + macOS IOBluetoothHIDDriver
        hid_svc = GattService(bus, f'{APP_PATH}/service0', '1812', primary=True)

        # 0x2A4A HID Information: HID v1.11 (0x0111 LE), Country=0, Flags=0x03 (RemoteWake|NormallyConnectable)
        hid_svc.add_characteristic('2a4a', ['read'], value=bytes([0x11, 0x01, 0x00, 0x03]))

        # 0x2A4B Report Map (encrypt-read triggers LE pairing/bonding automatically)
        hid_svc.add_characteristic('2a4b', ['encrypt-read'], value=BLE_REPORT_MAP)

        # 0x2A4C HID Control Point (HOGP 1.0: Write Without Response only)
        hid_svc.add_characteristic(
            '2a4c',
            ['write-without-response'],
            value=bytes([0x01]),
            on_write=self._on_control_point,
        )

        # 0x2A4E Protocol Mode (HOGP 1.0: Read + Write Without Response)
        hid_svc.add_characteristic(
            '2a4e',
            ['read', 'write-without-response'],
            value=bytes([0x01]),
            on_write=self._on_protocol_mode,
        )

        # 0x2A4D Input Report: Keyboard (Report ID 1, 8 bytes)
        self.kbd_in = hid_svc.add_characteristic(
            '2a4d',
            ['encrypt-read', 'notify'],
            value=EMPTY_KEYBOARD_REPORT,
            on_notify_change=self._notify_changed,
        )
        self.kbd_in.add_descriptor('2908', ['read'], bytes([0x01, 0x01]))

        # 0x2A4D Output Report: Keyboard LEDs (Report ID 1, 1 byte)
        self.kbd_out = hid_svc.add_characteristic(
            '2a4d',
            ['encrypt-read', 'encrypt-write', 'write-without-response'],
            value=bytes([0x00]),
            on_write=self._on_led_write,
        )
        self.kbd_out.add_descriptor('2908', ['read'], bytes([0x01, 0x02]))

        # 0x2A4D Input Report: Consumer Control (Report ID 2, 2 bytes)
        self.consumer_in = hid_svc.add_characteristic(
            '2a4d',
            ['encrypt-read', 'notify'],
            value=EMPTY_CONSUMER_REPORT,
            on_notify_change=self._notify_changed,
        )
        self.consumer_in.add_descriptor('2908', ['read'], bytes([0x02, 0x01]))

        # 0x2A22 Boot Keyboard Input Report (8 bytes)
        self.boot_kbd_in = hid_svc.add_characteristic(
            '2a22',
            ['encrypt-read', 'notify'],
            value=EMPTY_KEYBOARD_REPORT,
            on_notify_change=self._notify_changed,
        )

        # 0x2A32 Boot Keyboard Output Report (1 byte)
        self.boot_kbd_out = hid_svc.add_characteristic(
            '2a32',
            ['encrypt-read', 'encrypt-write', 'write-without-response'],
            value=bytes([0x00]),
            on_write=self._on_led_write,
        )

        self.services.append(hid_svc)

        # --- Service 1: Battery Service (0x180F) ---
        bat_svc = GattService(bus, f'{APP_PATH}/service1', '180f', primary=True)
        self.bat_level = bat_svc.add_characteristic(
            '2a19',
            ['read', 'notify'],
            value=bytes([_read_battery_pct()]),
            on_read=lambda: bytes([_read_battery_pct()]),
        )
        self.services.append(bat_svc)

    def _on_control_point(self, data: bytes) -> None:
        if data:
            self.suspended = (data[0] == 0)
            LOG.info('BLE HID Control Point: suspended=%s', self.suspended)

    def _on_protocol_mode(self, data: bytes) -> None:
        if data:
            self.protocol_mode = 0 if data[0] == 0 else 1
            LOG.info('BLE HID Protocol Mode: %s', 'Boot' if self.protocol_mode == 0 else 'Report')

    def _on_led_write(self, data: bytes) -> None:
        if data:
            self.led_mask = data[0]
            if self._on_led_change:
                self._on_led_change(self.led_mask)

    def _notify_changed(self, _active: bool) -> None:
        if self._on_notify_state:
            self._on_notify_state()

    @property
    def is_subscribed(self) -> bool:
        return self.kbd_in.notifying or self.boot_kbd_in.notifying

    @dbus.service.method(DBUS_OM_IFACE, out_signature='a{oa{sa{sv}}}')
    def GetManagedObjects(self):
        response = {}
        for svc in self.services:
            response[dbus.ObjectPath(svc.path)] = svc.get_properties()
            for chrc in svc.characteristics:
                response[dbus.ObjectPath(chrc.path)] = chrc.get_properties()
                for desc in chrc.descriptors:
                    response[dbus.ObjectPath(desc.path)] = desc.get_properties()
        return response

    def unregister_dbus_objects(self) -> None:
        for svc in self.services:
            for chrc in svc.characteristics:
                for desc in chrc.descriptors:
                    try:
                        desc.remove_from_connection()
                    except Exception:
                        pass
                try:
                    chrc.remove_from_connection()
                except Exception:
                    pass
            try:
                svc.remove_from_connection()
            except Exception:
                pass
        try:
            self.remove_from_connection()
        except Exception:
            pass


class AutoPairAgent(dbus.service.Object):
    """NoInputNoOutput agent that auto-accepts LE JustWorks pairing and trusts paired hosts."""

    def __init__(self, bus):
        self.bus = bus
        super().__init__(bus, AGENT_PATH)

    def _trust_device(self, device_path: str) -> None:
        try:
            dev_props = dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, device_path), DBUS_PROP_IFACE)
            dev_props.Set(DEVICE_IFACE, 'Trusted', dbus.Boolean(True))
        except Exception as exc:
            LOG.warning('Could not mark %s trusted: %s', device_path, exc)

    @dbus.service.method(AGENT_IFACE, in_signature='', out_signature='')
    def Release(self):
        LOG.info('BLE Agent released')

    @dbus.service.method(AGENT_IFACE, in_signature='os', out_signature='')
    def AuthorizeService(self, device, uuid):
        LOG.info('AuthorizeService %s uuid=%s', device, uuid)
        self._trust_device(device)

    @dbus.service.method(AGENT_IFACE, in_signature='o', out_signature='s')
    def RequestPinCode(self, device):
        self._trust_device(device)
        return '0000'

    @dbus.service.method(AGENT_IFACE, in_signature='o', out_signature='u')
    def RequestPasskey(self, device):
        self._trust_device(device)
        return dbus.UInt32(0)

    @dbus.service.method(AGENT_IFACE, in_signature='ouq', out_signature='')
    def DisplayPasskey(self, device, passkey, entered):
        LOG.info('DisplayPasskey %s: %06u', device, passkey)

    @dbus.service.method(AGENT_IFACE, in_signature='os', out_signature='')
    def DisplayPinCode(self, device, pincode):
        LOG.info('DisplayPinCode %s: %s', device, pincode)

    @dbus.service.method(AGENT_IFACE, in_signature='ou', out_signature='')
    def RequestConfirmation(self, device, passkey):
        LOG.info('Auto-confirming pairing for %s (passkey %06u)', device, passkey)
        self._trust_device(device)

    @dbus.service.method(AGENT_IFACE, in_signature='o', out_signature='')
    def RequestAuthorization(self, device):
        LOG.info('Auto-authorizing %s', device)
        self._trust_device(device)

    @dbus.service.method(AGENT_IFACE, in_signature='', out_signature='')
    def Cancel(self):
        LOG.info('Pairing cancelled')


class BleHidManager:
    """High-level controller for BLE HOGP Keyboard on BlueZ 5.82."""

    def __init__(
        self,
        bus: dbus.SystemBus,
        on_led_change: Optional[Callable[[int], None]] = None,
        on_state_change: Optional[Callable[[], None]] = None,
    ):
        self.bus = bus
        self.on_led_change = on_led_change
        self.on_state_change = on_state_change

        self.enabled = False
        self.pairing = False
        self.advertising = False
        self.last_error = ''
        self._restore_bredr = False
        self._orig_alias = 'CardputerZero'

        self.app: Optional[HidGattApplication] = None
        self.agent: Optional[AutoPairAgent] = None
        self._bat_timer_id: Optional[int] = None
        self._pairing_timer_id: Optional[int] = None
        self._signal_match = None
        self._mgmt_mon: Optional[BtMgmtSocket] = None
        self._mgmt_watch_id: Optional[int] = None

    def _adapter_props(self):
        return dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, ADAPTER_PATH), DBUS_PROP_IFACE)

    def _adapter(self):
        return dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, ADAPTER_PATH), ADAPTER_IFACE)

    def _gatt_mgr(self):
        return dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, ADAPTER_PATH), GATT_MANAGER_IFACE)

    def _agent_mgr(self):
        return dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, '/org/bluez'), AGENT_MANAGER_IFACE)

    def _object_mgr(self):
        return dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, '/'), DBUS_OM_IFACE)

    def _start_mgmt_monitor(self) -> None:
        self._stop_mgmt_monitor()
        try:
            mon = BtMgmtSocket(index=0, timeout=0.5).open()
            assert mon.sock is not None
            mon.sock.setblocking(False)
            self._mgmt_mon = mon
            self._mgmt_watch_id = GLib.io_add_watch(mon.sock.fileno(), GLib.IO_IN, self._on_mgmt_event)
        except Exception as exc:
            LOG.warning('Could not start MGMT event monitor: %s', exc)

    def _stop_mgmt_monitor(self) -> None:
        if self._mgmt_watch_id is not None:
            GLib.source_remove(self._mgmt_watch_id)
            self._mgmt_watch_id = None
        if self._mgmt_mon is not None:
            self._mgmt_mon.close()
            self._mgmt_mon = None

    def _on_mgmt_event(self, _fd, _cond) -> bool:
        if self._mgmt_mon is None or self._mgmt_mon.sock is None:
            return False
        try:
            while True:
                pkt = self._mgmt_mon.sock.recv(1024)
                if len(pkt) < 6:
                    break
                ev, idx, plen = struct.unpack_from('<HHH', pkt, 0)
                if idx != 0:
                    continue
                body = pkt[6:6 + plen]
                if ev == MGMT_EV_DEVICE_CONNECTED and len(body) >= 7:
                    addr = ':'.join(f'{b:02X}' for b in reversed(body[:6]))
                    LOG.info('MGMT Device Connected: %s (type=%d)', addr, body[6])
                elif ev == MGMT_EV_DEVICE_DISCONNECTED and len(body) >= 8:
                    addr = ':'.join(f'{b:02X}' for b in reversed(body[:6]))
                    LOG.info('MGMT Device Disconnected: %s reason=0x%02x', addr, body[7])
                elif ev == MGMT_EV_AUTH_FAILED and len(body) >= 8:
                    addr = ':'.join(f'{b:02X}' for b in reversed(body[:6]))
                    LOG.warning('MGMT Auth Failed: %s status=0x%02x', addr, body[7])
                    if self.pairing:
                        LOG.info('Auto-clearing stale half-bond for %s during pairing', addr)
                        GLib.idle_add(self.remove_device, addr)
                elif ev == MGMT_EV_NEW_LTK and len(body) >= 9:
                    addr = ':'.join(f'{b:02X}' for b in reversed(body[:6]))
                    LOG.info('MGMT New LTK bonded: %s (key_type=%d)', addr, body[8])
        except BlockingIOError:
            pass
        except OSError:
            return False
        return True

    def _switch_controller_le_only(self) -> None:
        self._restore_bredr = False
        try:
            self._orig_alias = str(self._adapter_props().Get(ADAPTER_IFACE, 'Alias'))
        except Exception:
            self._orig_alias = 'CardputerZero'

        try:
            with BtMgmtSocket(index=0, timeout=2.0) as mgmt:
                cur = mgmt.read_current_settings()
                self._restore_bredr = bool(cur & MGMT_SETTING_BREDR)
                LOG.info('Configuring HCI0 for LE-only HOGP via kernel MGMT (was bredr=%s)', self._restore_bredr)
                mgmt.cmd(MGMT_OP_SET_POWERED, b'\x00')
                mgmt.cmd(MGMT_OP_SET_LE, b'\x01')
                mgmt.cmd(MGMT_OP_SET_CONNECTABLE, b'\x01')
                mgmt.cmd(MGMT_OP_SET_BONDABLE, b'\x01')
                mgmt.cmd(MGMT_OP_SET_SECURE_CONN, b'\x01')
                if self._restore_bredr:
                    mgmt.cmd(MGMT_OP_SET_DEV_CLASS, bytes([0x05, 0x40]))
                    mgmt.cmd(MGMT_OP_SET_BREDR, b'\x00')
                mgmt.set_appearance(APPEARANCE_KEYBOARD)
                mgmt.set_local_name(DEVICE_LOCAL_NAME, 'Cardputer')
                mgmt.cmd(MGMT_OP_SET_IO_CAPABILITY, b'\x03')  # NoInputNoOutput (JustWorks)
                mgmt.cmd(MGMT_OP_SET_POWERED, b'\x01')
        except Exception as exc:
            LOG.warning('Kernel MGMT LE-only switch warning: %s', exc)

        _tune_apple_ble_conn_params()

        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            try:
                if bool(self._adapter_props().Get(ADAPTER_IFACE, 'Powered')):
                    break
            except Exception:
                pass
            time.sleep(0.1)
        time.sleep(0.2)

        try:
            props = self._adapter_props()
            props.Set(ADAPTER_IFACE, 'Powered', dbus.Boolean(True))
            props.Set(ADAPTER_IFACE, 'Pairable', dbus.Boolean(True))
            props.Set(ADAPTER_IFACE, 'PairableTimeout', dbus.UInt32(0))
            props.Set(ADAPTER_IFACE, 'Alias', dbus.String(DEVICE_LOCAL_NAME))
        except Exception as exc:
            LOG.warning('Adapter property setup warning: %s', exc)

    def _restore_controller_mode(self) -> None:
        LOG.info('Restoring HCI0 controller mode (bredr=%s, alias=%s)', self._restore_bredr, self._orig_alias)
        try:
            with BtMgmtSocket(index=0, timeout=2.0) as mgmt:
                mgmt.remove_advertising(1)
                mgmt.cmd(MGMT_OP_SET_POWERED, b'\x00')
                if self._restore_bredr:
                    mgmt.cmd(MGMT_OP_SET_BREDR, b'\x01')
                mgmt.set_local_name(self._orig_alias or 'CardputerZero')
                mgmt.cmd(MGMT_OP_SET_POWERED, b'\x01')
        except Exception as exc:
            LOG.warning('Kernel MGMT restore warning: %s', exc)
        try:
            props = self._adapter_props()
            props.Set(ADAPTER_IFACE, 'Alias', dbus.String(self._orig_alias or 'CardputerZero'))
        except Exception:
            pass

    def _purge_unpaired_devices(self) -> None:
        """Remove stale half-connected/unpaired device objects so fresh pairing never collides."""
        try:
            objects = self._object_mgr().GetManagedObjects()
        except Exception:
            return
        for path, ifaces in objects.items():
            if not str(path).startswith(ADAPTER_PATH + '/dev_'):
                continue
            dev = ifaces.get(DEVICE_IFACE)
            if not dev:
                continue
            if not bool(dev.get('Paired', False)) and not bool(dev.get('Connected', False)):
                try:
                    self._adapter().RemoveDevice(dbus.ObjectPath(path))
                    LOG.info('Purged stale unpaired device %s', path)
                except Exception:
                    pass

    def enable(self, start_pairing: bool = False) -> bool:
        if self.enabled:
            if start_pairing:
                self.start_pairing()
            return True

        self.last_error = ''
        try:
            self._switch_controller_le_only()
            self._start_mgmt_monitor()
            self._purge_unpaired_devices()

            # Register Pairing Agent (NoInputNoOutput -> seamless JustWorks)
            self.agent = AutoPairAgent(self.bus)
            try:
                self._agent_mgr().RegisterAgent(dbus.ObjectPath(AGENT_PATH), 'NoInputNoOutput')
                self._agent_mgr().RequestDefaultAgent(dbus.ObjectPath(AGENT_PATH))
            except dbus.exceptions.DBusException as exc:
                LOG.warning('Agent registration note: %s', exc)

            # Register GATT Application (HID + Battery)
            self.app = HidGattApplication(
                self.bus,
                on_led_change=self.on_led_change,
                on_notify_state=self._emit_state_change,
            )
            self._gatt_mgr().RegisterApplication(
                dbus.ObjectPath(APP_PATH),
                {},
                reply_handler=lambda: self._on_gatt_registered(start_pairing),
                error_handler=lambda e: self._on_async_error('GATT register', e),
            )

            self._signal_match = self.bus.add_signal_receiver(
                self._on_dbus_props_changed,
                dbus_interface=DBUS_PROP_IFACE,
                signal_name='PropertiesChanged',
                path_keyword='path',
            )

            self._bat_timer_id = GLib.timeout_add_seconds(60, self._poll_battery)
            self.enabled = True
            self._emit_state_change()
            return True
        except Exception as exc:
            self.last_error = f'BLE setup failed: {exc}'
            LOG.exception(self.last_error)
            self.disable()
            return False

    def _on_gatt_registered(self, start_pairing: bool) -> None:
        LOG.info('BLE HOGP GATT application registered')
        if not self.enabled:
            return
        has_paired = len(self.list_devices()) > 0
        if start_pairing or not has_paired:
            self.start_pairing()
        else:
            self._set_advertising(discoverable=False)

    def _on_async_error(self, context: str, err) -> None:
        self.last_error = f'{context}: {err}'
        LOG.error(self.last_error)
        self._emit_state_change()

    def _on_dbus_props_changed(self, interface, changed, _invalidated, path=''):
        if interface != DEVICE_IFACE or not path.startswith(ADAPTER_PATH + '/dev_'):
            return
        if 'Paired' in changed:
            paired = bool(changed['Paired'])
            LOG.info('BLE device %s Paired=%s', path, paired)
            if paired:
                try:
                    dev_props = dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, path), DBUS_PROP_IFACE)
                    dev_props.Set(DEVICE_IFACE, 'Trusted', dbus.Boolean(True))
                except Exception:
                    pass
                if self.pairing:
                    self.pairing = False
                    self._cancel_pairing_timer()
                    GLib.timeout_add(500, self._set_reconnect_advertising)
        if 'Connected' in changed:
            connected = bool(changed['Connected'])
            LOG.info('BLE device %s Connected=%s', path, connected)
            if not connected and self.enabled:
                GLib.timeout_add(400, self._refresh_advertising_after_disconnect)
        if any(k in changed for k in ('Connected', 'Paired', 'Alias', 'Name')):
            self._emit_state_change()

    def _set_reconnect_advertising(self) -> bool:
        if self.enabled and not self.pairing:
            self._set_advertising(discoverable=False)
        return False

    def _refresh_advertising_after_disconnect(self) -> bool:
        if self.enabled:
            self._set_advertising(discoverable=self.pairing)
        return False

    def _emit_state_change(self) -> None:
        if self.on_state_change:
            self.on_state_change()

    def _poll_battery(self) -> bool:
        if not self.enabled or not self.app:
            return False
        pct = _read_battery_pct()
        self.app.bat_level.notify(bytes([pct]))
        return True

    def _stop_advertising(self) -> None:
        try:
            with BtMgmtSocket(index=0, timeout=1.5) as mgmt:
                mgmt.remove_advertising(1)
        except Exception:
            pass
        self.advertising = False

    def _set_advertising(self, discoverable: bool) -> None:
        try:
            with BtMgmtSocket(index=0, timeout=2.0) as mgmt:
                mgmt.remove_advertising(1)
                st = mgmt.add_advertising(1, discoverable=discoverable, local_name=DEVICE_LOCAL_NAME)
                if st == 0:
                    self.advertising = True
                    LOG.info('Kernel MGMT BLE Adv active (name=%s, discoverable=%s)', DEVICE_LOCAL_NAME, discoverable)
                else:
                    self.advertising = False
                    self.last_error = f'MGMT add_adv status={st}'
                    LOG.error(self.last_error)
        except Exception as exc:
            self.advertising = False
            self.last_error = f'BLE adv failed: {exc}'
            LOG.warning(self.last_error)
        self._emit_state_change()

    def _cancel_pairing_timer(self) -> None:
        if self._pairing_timer_id is not None:
            GLib.source_remove(self._pairing_timer_id)
            self._pairing_timer_id = None

    def start_pairing(self, timeout_sec: int = 180) -> None:
        if not self.enabled:
            self.enable(start_pairing=True)
            return
        self.pairing = True
        self._cancel_pairing_timer()
        for dev in self.list_devices():
            if dev['connected']:
                self.disconnect_device(dev['address'])
        self._purge_unpaired_devices()
        try:
            self._adapter_props().Set(ADAPTER_IFACE, 'Pairable', dbus.Boolean(True))
        except Exception:
            pass
        self._set_advertising(discoverable=True)
        self._pairing_timer_id = GLib.timeout_add_seconds(timeout_sec, self._on_pairing_timeout)
        self._emit_state_change()

    def _on_pairing_timeout(self) -> bool:
        self._pairing_timer_id = None
        if self.pairing:
            self.stop_pairing()
        return False

    def stop_pairing(self) -> None:
        self.pairing = False
        self._cancel_pairing_timer()
        if self.enabled:
            self._set_advertising(discoverable=False)
        self._emit_state_change()

    def list_devices(self) -> List[Dict]:
        devices: List[Dict] = []
        try:
            objects = self._object_mgr().GetManagedObjects()
        except Exception:
            return devices
        apple_uuids = (
            'd0611e78-bbb4-4591-a5f8-487910ae4366',  # Apple Continuity
            '9fa480e0-4967-4542-9390-d343dc5d04ae',  # Apple Media Service
            '7905f431-b5ce-4e99-a00f-4b1e122d00d0',  # Apple Notification Center
        )
        for path, ifaces in objects.items():
            if not str(path).startswith(ADAPTER_PATH + '/dev_'):
                continue
            dev = ifaces.get(DEVICE_IFACE)
            if not dev:
                continue
            if not bool(dev.get('Paired', False)) and not bool(dev.get('Connected', False)):
                continue
            name = str(dev.get('Alias', dev.get('Name', dev.get('Address', 'Unknown'))))
            uuids = [str(u).lower() for u in dev.get('UUIDs', [])]
            low_name = name.lower()
            is_apple = (
                any(au in uuids for au in apple_uuids)
                or any(tok in low_name for tok in ('mac', 'ipad', 'iphone', 'apple'))
            )
            devices.append({
                'path': str(path),
                'address': str(dev.get('Address', '')),
                'name': name,
                'connected': bool(dev.get('Connected', False)),
                'paired': bool(dev.get('Paired', False)),
                'trusted': bool(dev.get('Trusted', False)),
                'is_apple': is_apple,
            })
        # Stable ordering by MAC address so FN+J cycles deterministically
        devices.sort(key=lambda d: d['address'])
        return devices

    def connected_device_name(self) -> str:
        for dev in self.list_devices():
            if dev['connected']:
                return dev['name']
        return ''

    def connected_host_is_apple(self) -> Optional[bool]:
        for dev in self.list_devices():
            if dev['connected']:
                return bool(dev.get('is_apple', False))
        return None

    def cycle_next_device(self) -> Tuple[bool, str]:
        """Cycle to the next paired BLE host in deterministic order."""
        paired = [d for d in self.list_devices() if d['paired']]
        if not paired:
            return False, 'No paired BLE devices'
        cur_idx = next((i for i, d in enumerate(paired) if d['connected']), -1)
        if len(paired) == 1:
            target = paired[0]
            if target['connected']:
                return False, f'Only 1 device ({target["name"]})'
            self.connect_device(target['address'])
            return True, f'Connecting {target["name"]}...'
        next_dev = paired[(cur_idx + 1) % len(paired)]
        self.connect_device(next_dev['address'])
        return True, f'BLE -> {next_dev["name"]}'

    def is_connected(self) -> bool:
        if not self.enabled:
            return False
        return any(d['connected'] for d in self.list_devices())

    def _device_path(self, address: str) -> str:
        return f"{ADAPTER_PATH}/dev_{address.upper().replace(':', '_')}"

    def connect_device(self, address: str) -> bool:
        # Cleanly release keys and disconnect any other active host before switching
        self.release_all()
        for dev in self.list_devices():
            if dev['connected'] and dev['address'].upper() != address.upper():
                self.disconnect_device(dev['address'])
        if self.pairing:
            self.stop_pairing()
        try:
            dev = dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, self._device_path(address)), DEVICE_IFACE)
            dev.Connect(
                reply_handler=lambda: self._emit_state_change(),
                error_handler=lambda e: LOG.warning('Connect %s error: %s', address, e),
            )
            return True
        except Exception as exc:
            LOG.warning('Connect %s failed: %s', address, exc)
            return False

    def disconnect_device(self, address: str) -> bool:
        try:
            dev = dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, self._device_path(address)), DEVICE_IFACE)
            dev.Disconnect()
            self._emit_state_change()
            return True
        except Exception as exc:
            LOG.warning('Disconnect %s failed: %s', address, exc)
            return False

    def remove_device(self, address: str) -> bool:
        try:
            self._adapter().RemoveDevice(dbus.ObjectPath(self._device_path(address)))
            self._emit_state_change()
            return True
        except Exception as exc:
            LOG.warning('RemoveDevice %s failed: %s', address, exc)
            return False

    def send_keyboard_report(self, report: bytes) -> bool:
        if not self.enabled or not self.app:
            return False
        if self.app.protocol_mode == 0 and self.app.boot_kbd_in.notifying:
            return self.app.boot_kbd_in.notify(report)
        if self.app.kbd_in.notifying:
            return self.app.kbd_in.notify(report)
        if self.app.boot_kbd_in.notifying:
            return self.app.boot_kbd_in.notify(report)
        return False

    def send_consumer_report(self, report: bytes) -> bool:
        if not self.enabled or not self.app:
            return False
        if self.app.consumer_in.notifying:
            return self.app.consumer_in.notify(report)
        return False

    def release_all(self) -> None:
        if self.enabled and self.app:
            self.send_keyboard_report(EMPTY_KEYBOARD_REPORT)
            self.send_consumer_report(EMPTY_CONSUMER_REPORT)

    def disable(self) -> None:
        if not self.enabled and self.app is None:
            return
        self.release_all()
        # Gracefully disconnect active BLE hosts before powering off HCI0 so macOS/iOS
        # does not stall waiting for supervision timeout on the next app launch.
        had_conn = False
        for dev in self.list_devices():
            if dev['connected']:
                self.disconnect_device(dev['address'])
                had_conn = True
        if had_conn:
            time.sleep(0.25)

        self.pairing = False
        self._cancel_pairing_timer()

        if self._bat_timer_id is not None:
            GLib.source_remove(self._bat_timer_id)
            self._bat_timer_id = None

        if self._signal_match is not None:
            try:
                self._signal_match.remove()
            except Exception:
                pass
            self._signal_match = None

        self._stop_advertising()
        self._stop_mgmt_monitor()

        if self.app is not None:
            try:
                self._gatt_mgr().UnregisterApplication(dbus.ObjectPath(APP_PATH))
            except Exception:
                pass
            self.app.unregister_dbus_objects()
            self.app = None

        if self.agent is not None:
            try:
                self._agent_mgr().UnregisterAgent(dbus.ObjectPath(AGENT_PATH))
            except Exception:
                pass
            try:
                self.agent.remove_from_connection()
            except Exception:
                pass
            self.agent = None

        was_enabled = self.enabled
        self.enabled = False
        if was_enabled:
            self._restore_controller_mode()
        LOG.info('BLE HID peripheral disabled')
