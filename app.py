#!/usr/bin/python3
"""CardputerZero USB + BLE HID Keyboard App.

Direct-framebuffer 320x170 application launched from CardputerZero APPLaunch.
Reads physical TCA8418 keyboard events, maps all normal / SYM / FN / Media keys,
and dispatches HID reports to the root cardputer-hid-daemon over Unix socket.
"""

import fcntl
import json
import mmap
import os
from pathlib import Path
import queue
import select
import signal
import socket
import struct
import sys
import threading
import time
from typing import List, Optional, Tuple

import numpy as np

from hid_typer import type_segments
from keymap import (
    EV_KEY_CYCLE_BLE,
    EV_KEY_DOWN,
    EV_KEY_ENTER,
    EV_KEY_ESC,
    EV_KEY_HELP,
    EV_KEY_LEFT,
    EV_KEY_LEFTALT,
    EV_KEY_LEFTCTRL,
    EV_KEY_PAIR,
    EV_KEY_RIGHT,
    EV_KEY_TAB,
    EV_KEY_UP,
    HidKeyboardState,
    IGNORED_EV_CODES,
    MOD_LALT,
    MOD_LCTRL,
    MOD_LGUI,
)
from pinyin import clean_asr_text, text_to_hid_segments
from screen_lock import BacklightController, ScreenLockController
from ui import HEIGHT, KeyboardRenderer, UiState, WIDTH
from voice import (
    VOICE_TRIGGERS,
    VOICE_TRIGGER_LABELS,
    VoiceRecorder,
    VoiceTriggerController,
    load_voice_config,
    save_voice_config,
    transcribe_wav,
)
from web_setup import VoiceSetupServer

SOCK_PATH = Path('/run/cardputer-kbd/daemon.sock')
SETTINGS_PATH = Path.home() / '.config' / 'cardputer-kbd' / 'settings.json'
EV_STRUCT = struct.Struct('@llHHi')

ROUTES = ['AUTO', 'USB', 'BLE', 'BOTH']
OS_PREFS = ['AUTO', 'MAC', 'PC']
STOP = False


def _on_signal(_signum=None, _frame=None):
    global STOP
    STOP = True


def read_battery_pct() -> int:
    for p in (
        Path('/sys/class/power_supply/bq27220-0/capacity'),
        Path('/sys/class/power_supply/BAT0/capacity'),
    ):
        try:
            return max(0, min(100, int(p.read_text().strip())))
        except (OSError, ValueError):
            continue
    return 100


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_PATH.read_text())
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {'os_pref': 'AUTO', 'route': 'AUTO'}


def save_settings(os_pref: str, route: str) -> None:
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps({'os_pref': os_pref, 'route': route}, indent=2) + '\n')
    except OSError:
        pass


def resolve_effective_os_mode(ui_state: UiState) -> str:
    if ui_state.os_pref in ('MAC', 'PC'):
        return ui_state.os_pref
    # AUTO: detect Apple over BLE (Mac/iPad/iPhone/Apple TV -> MAC);
    # default PC for USB & non-Apple BLE (car head unit, TV, console, headless Linux).
    ble_active = ui_state.ble_connected and (
        ui_state.route in ('BLE', 'BOTH')
        or (ui_state.route == 'AUTO' and not ui_state.usb_connected)
    )
    if ble_active and ui_state.ble_host_is_apple is not None:
        return 'MAC' if ui_state.ble_host_is_apple else 'PC'
    return 'PC'


class Framebuffer:
    def __init__(self, device: str = '/dev/fb0'):
        self.file = open(device, 'r+b', buffering=0)
        self.memory = None
        try:
            info = fcntl.ioctl(self.file, 0x4600, bytes(160))
            w, h, _vw, _vh, xo, yo, bpp, _ = struct.unpack_from('8I', info)
            if (w, h, bpp, xo, yo) != (WIDTH, HEIGHT, 16, 0, 0):
                raise RuntimeError(f'Unsupported framebuffer: {w}x{h} {bpp}bpp offset {xo},{yo}')
            name = Path(device).name
            self.stride = int(Path('/sys/class/graphics', name, 'stride').read_text())
            self.memory = mmap.mmap(
                self.file.fileno(),
                self.stride * HEIGHT,
                flags=mmap.MAP_SHARED,
                prot=mmap.PROT_WRITE | mmap.PROT_READ,
            )
            self.surface = np.ndarray((HEIGHT, self.stride // 2), dtype='<u2', buffer=self.memory)
        except BaseException:
            self.close()
            raise

    def show_image(self, image) -> None:
        arr = np.asarray(image, dtype=np.uint16)
        packed = ((arr[..., 0] >> 3) << 11) | ((arr[..., 1] >> 2) << 5) | (arr[..., 2] >> 3)
        self.surface[:, :WIDTH] = packed

    def close(self) -> None:
        if hasattr(self, 'surface'):
            del self.surface
        if self.memory is not None:
            self.memory.close()
            self.memory = None
        self.file.close()


class CardputerInput:
    """Non-blocking reader for CardputerZero built-in TCA8418 keyboard (no EVIOCGRAB)."""

    def __init__(self):
        self.fd: Optional[int] = None
        self.pending = b''
        preferred = Path('/dev/input/cardputer-zero-internal')
        if preferred.exists():
            try:
                self.fd = os.open(str(preferred), os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                self.fd = None
        if self.fd is None:
            for node in sorted(Path('/sys/class/input').glob('event*')):
                try:
                    if 'tca8418' in (node / 'device/name').read_text().lower():
                        self.fd = os.open('/dev/input/' + node.name, os.O_RDONLY | os.O_NONBLOCK)
                        break
                except (OSError, PermissionError):
                    continue
        if self.fd is None:
            raise RuntimeError('Built-in TCA8418 keyboard not found')
        # Drain launcher launch-key residue so Enter doesn't leak on startup
        self.read_events()

    def read_events(self) -> List[Tuple[int, int]]:
        events: List[Tuple[int, int]] = []
        if self.fd is None:
            return events
        while select.select([self.fd], [], [], 0)[0]:
            try:
                chunk = os.read(self.fd, EV_STRUCT.size * 32)
            except BlockingIOError:
                break
            if not chunk:
                break
            self.pending += chunk
            count = len(self.pending) // EV_STRUCT.size
            for i in range(count):
                _, _, etype, code, val = EV_STRUCT.unpack_from(self.pending, i * EV_STRUCT.size)
                if etype == 1:  # EV_KEY
                    events.append((code, val))
            self.pending = self.pending[count * EV_STRUCT.size:]
        return events

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class DaemonClient:
    def __init__(self):
        self.sock: Optional[socket.socket] = None
        self.buf = b''
        self.last_error = ''
        self._send_lock = threading.Lock()

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def connect(self) -> bool:
        self.close()
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.5)
            s.connect(str(SOCK_PATH))
            s.setblocking(False)
            self.sock = s
            self.buf = b''
            self.last_error = ''
            return True
        except OSError as exc:
            self.last_error = str(exc)
            self.sock = None
            return False

    def send(self, payload: dict) -> bool:
        with self._send_lock:
            if self.sock is None:
                return False
            try:
                self.sock.sendall((json.dumps(payload, separators=(',', ':')) + '\n').encode('utf-8'))
                return True
            except OSError as exc:
                self.last_error = str(exc)
                self.close()
                return False

    def poll_messages(self) -> List[dict]:
        msgs: List[dict] = []
        if self.sock is None:
            return msgs
        try:
            while select.select([self.sock], [], [], 0)[0]:
                chunk = self.sock.recv(8192)
                if not chunk:
                    self.close()
                    break
                self.buf += chunk
                while b'\n' in self.buf:
                    line, self.buf = self.buf.split(b'\n', 1)
                    if line.strip():
                        try:
                            msgs.append(json.loads(line.decode('utf-8')))
                        except json.JSONDecodeError:
                            pass
        except BlockingIOError:
            pass
        except OSError as exc:
            self.last_error = str(exc)
            self.close()
        return msgs

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
            self.buf = b''


def apply_status(ui_state: UiState, msg: dict) -> None:
    ui_state.route = msg.get('route', ui_state.route)
    ui_state.usb_enabled = bool(msg.get('usb_enabled', False))
    ui_state.usb_connected = bool(msg.get('usb_connected', False))
    ui_state.usb_sw_host = bool(msg.get('usb_sw_host', False))
    ui_state.usb_state = str(msg.get('usb_state', 'off'))
    ui_state.usb_error = str(msg.get('usb_error', ''))
    ui_state.ble_enabled = bool(msg.get('ble_enabled', False))
    ui_state.ble_connected = bool(msg.get('ble_connected', False))
    ui_state.ble_subscribed = bool(msg.get('ble_subscribed', False))
    ui_state.ble_pairing = bool(msg.get('ble_pairing', False))
    ui_state.ble_name = str(msg.get('ble_name', 'Cardputer KB'))
    ui_state.ble_host = str(msg.get('ble_host', ''))
    ui_state.ble_host_is_apple = msg.get('ble_host_is_apple', None)
    ui_state.ble_error = str(msg.get('ble_error', ''))
    ui_state.ble_devices = list(msg.get('ble_devices', []))
    ui_state.led_mask = int(msg.get('led_mask', 0))
    if ui_state.ble_devices:
        ui_state.ble_menu_index = min(ui_state.ble_menu_index, len(ui_state.ble_devices) - 1)
    else:
        ui_state.ble_menu_index = 0


def set_toast(ui_state: UiState, text: str, now: float, duration: float = 2.0) -> None:
    ui_state.toast = text
    ui_state.toast_until = now + duration


def main() -> int:
    global STOP
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    settings = load_settings()
    os_pref = settings.get('os_pref', 'AUTO')
    route = settings.get('route', 'AUTO')
    if os_pref not in OS_PREFS:
        os_pref = 'AUTO'
    if route not in ROUTES:
        route = 'AUTO'

    voice_cfg = load_voice_config()
    v_trigger = str(voice_cfg.get('trigger_key', 'ctrl'))
    if v_trigger not in VOICE_TRIGGERS:
        v_trigger = 'ctrl'
    voice_trig = VoiceTriggerController(mode=v_trigger)
    voice_rec = VoiceRecorder(max_seconds=int(voice_cfg.get('max_seconds', 25)))
    voice_events: queue.Queue = queue.Queue()
    voice_cancel = threading.Event()
    voice_job_id = 0
    voice_phase_started = 0.0
    voice_worker: Optional[threading.Thread] = None

    def _on_web_cfg_saved(new_cfg: dict) -> None:
        voice_events.put((0, 'cfg_saved', None, new_cfg))

    voice_web = VoiceSetupServer(on_saved=_on_web_cfg_saved)

    backlight = BacklightController()
    screen_lock = ScreenLockController(hold_sec=3.0, tap_max_sec=0.40, peek_sec=4.0)

    fb = Framebuffer()
    kbd_in = CardputerInput()
    renderer = KeyboardRenderer()
    ui_state = UiState(
        route=route,
        os_pref=os_pref,
        os_mode='MAC' if os_pref == 'MAC' else 'PC',
        battery_pct=read_battery_pct(),
        voice_trigger=v_trigger,
        voice_auto_space=bool(voice_cfg.get('auto_space', True)),
        voice_has_key=bool(str(voice_cfg.get('api_key', '')).strip()),
    )
    hid_state = HidKeyboardState(os_mode=ui_state.os_mode)
    daemon = DaemonClient()

    if daemon.connect():
        ui_state.daemon_connected = True
        daemon.send({'cmd': 'set_route', 'route': route})
        daemon.send({'cmd': 'activate', 'usb': True, 'ble': True})
    else:
        ui_state.daemon_connected = False
        ui_state.daemon_error = daemon.last_error

    last_bat_poll = time.monotonic()
    last_reconnect_try = time.monotonic()
    last_key_release_ts = 0.0
    last_blink_tick = 0
    dirty = True

    def start_voice_recording(now: float) -> None:
        nonlocal voice_cfg, voice_cancel, voice_job_id
        voice_cfg = load_voice_config()
        ui_state.voice_has_key = bool(str(voice_cfg.get('api_key', '')).strip())
        ui_state.voice_auto_space = bool(voice_cfg.get('auto_space', True))
        trig = str(voice_cfg.get('trigger_key', ui_state.voice_trigger))
        if trig in VOICE_TRIGGERS:
            ui_state.voice_trigger = trig
            voice_trig.set_mode(trig)
        if not ui_state.voice_has_key:
            set_toast(ui_state, 'No Key! Open FN+H -> Voice Setup', now, 3.5)
            return
        hid_state.release_all()
        daemon.send({'cmd': 'release_all'})
        ui_state.active_keys = []
        ui_state.mod_mask = 0
        voice_cancel.set()
        voice_cancel = threading.Event()
        voice_job_id += 1
        if voice_rec.start():
            ui_state.voice_state = 'recording'
            ui_state.voice_elapsed = 0.0
            ui_state.voice_level = 0.0
        else:
            set_toast(ui_state, voice_rec.error or 'Mic unavailable', now, 3.0)

    def cancel_voice(now: float) -> None:
        nonlocal voice_cancel, voice_job_id
        voice_cancel.set()
        voice_job_id += 1
        if voice_rec.recording:
            voice_rec.cancel()
        ui_state.voice_state = 'idle'
        ui_state.voice_elapsed = 0.0
        ui_state.voice_level = 0.0
        daemon.send({'cmd': 'release_all'})
        set_toast(ui_state, 'Voice cancelled', now, 1.5)

    def stop_and_send_voice(now: float) -> None:
        nonlocal voice_worker, voice_cancel, voice_job_id, voice_phase_started
        wav_bytes = voice_rec.stop()
        if not wav_bytes:
            ui_state.voice_state = 'idle'
            set_toast(ui_state, 'Recording too short', now, 1.8)
            return
        ui_state.voice_state = 'transcribing'
        ui_state.voice_elapsed = 0.0
        ui_state.voice_level = 0.0
        voice_phase_started = now
        voice_cancel.set()
        job_cancel = threading.Event()
        voice_cancel = job_cancel
        voice_job_id += 1
        my_job_id = voice_job_id
        cfg_snap = dict(voice_cfg)
        ble_pacing = not (ui_state.usb_connected and ui_state.route in ('AUTO', 'USB'))

        def _worker():
            try:
                raw_text = transcribe_wav(wav_bytes, cfg_snap, timeout=30.0)
                if job_cancel.is_set():
                    voice_events.put((my_job_id, 'done', None, None))
                    return
                strip_p = bool(cfg_snap.get('strip_trailing_punct', True))
                auto_sp = bool(cfg_snap.get('auto_space', True))
                cleaned = clean_asr_text(raw_text, strip_trailing_punct=strip_p)
                segs = text_to_hid_segments(raw_text, auto_space=auto_sp, strip_trailing_punct=strip_p)
                if not segs:
                    voice_events.put((my_job_id, 'empty', cleaned, None))
                    return
                voice_events.put((my_job_id, 'typing', cleaned, segs))
                type_segments(
                    segs,
                    lambda rep_hex: daemon.send({'cmd': 'kbd', 'report': rep_hex}),
                    cancel_event=job_cancel,
                    ble_pacing=ble_pacing,
                )
                if job_cancel.is_set():
                    voice_events.put((my_job_id, 'done', None, None))
                    return
                voice_events.put((my_job_id, 'sent', cleaned, segs))
            except Exception as exc:
                voice_events.put((my_job_id, 'error', str(exc), None))

        voice_worker = threading.Thread(target=_worker, daemon=True)
        voice_worker.start()

    def open_menu():
        voice_trig.clear_pending()
        ui_state.pending_mod_mask = 0
        if ui_state.voice_state != 'idle':
            cancel_voice(time.monotonic())
        hid_state.release_all()
        daemon.send({'cmd': 'release_all'})
        ui_state.active_keys = []
        ui_state.mod_mask = 0
        ui_state.menu_mode = 'main'

    def open_voice_setup():
        voice_web.start()
        ui_state.voice_setup_url = voice_web.url
        ui_state.voice_setup_saved = False
        ui_state.voice_setup_error = voice_web.error
        ui_state.menu_mode = 'voice_setup'

    def close_menu():
        if voice_web.running:
            voice_web.stop()
        ui_state.voice_setup_url = ''
        ui_state.voice_setup_saved = False
        ui_state.voice_setup_error = ''
        ui_state.menu_mode = None

    def handle_menu_key(code: int, now: float) -> None:
        global STOP
        # Support both FN+arrows (103/108/105/106) and direct CardputerZero arrow-printed keys
        # (F=33 Up, X=45 Down, Z=44 Left, C=46 Right), plus WASD / JK.
        UP_KEYS = (EV_KEY_UP, 33, 17, 37)       # Up / F / W / K
        DOWN_KEYS = (EV_KEY_DOWN, 45, 31, 36)   # Down / X / S / J
        LEFT_KEYS = (EV_KEY_LEFT, 44, 30)       # Left / Z / A
        RIGHT_KEYS = (EV_KEY_RIGHT, 46, 32)     # Right / C / D

        if ui_state.menu_mode == 'main':
            if code in (EV_KEY_ESC, EV_KEY_HELP):
                close_menu()
            elif code in UP_KEYS:
                ui_state.menu_index = (ui_state.menu_index - 1) % 8
            elif code in DOWN_KEYS:
                ui_state.menu_index = (ui_state.menu_index + 1) % 8
            elif code in (EV_KEY_ENTER, 57) or code in LEFT_KEYS or code in RIGHT_KEYS:
                idx = ui_state.menu_index
                is_confirm = code in (EV_KEY_ENTER, 57)
                if idx == 0:
                    step = -1 if code in LEFT_KEYS else 1
                    cur = ROUTES.index(ui_state.route) if ui_state.route in ROUTES else 0
                    new_route = ROUTES[(cur + step) % len(ROUTES)]
                    ui_state.route = new_route
                    daemon.send({'cmd': 'set_route', 'route': new_route})
                    ui_state.os_mode = resolve_effective_os_mode(ui_state)
                    hid_state.set_os_mode(ui_state.os_mode)
                    save_settings(ui_state.os_pref, new_route)
                    set_toast(ui_state, f'Route -> {new_route}', now)
                elif idx == 1 and is_confirm:
                    if ui_state.ble_pairing:
                        daemon.send({'cmd': 'ble_pair_stop'})
                        set_toast(ui_state, 'BLE pairing stopped', now)
                    else:
                        daemon.send({'cmd': 'ble_pair_start'})
                        set_toast(ui_state, f'Pairing "{ui_state.ble_name}"...', now, 3.0)
                        close_menu()
                elif idx == 2 and (is_confirm or code in RIGHT_KEYS):
                    daemon.send({'cmd': 'status'})
                    ui_state.menu_mode = 'ble_devices'
                elif idx == 3:
                    step = -1 if code in LEFT_KEYS else 1
                    cur = OS_PREFS.index(ui_state.os_pref) if ui_state.os_pref in OS_PREFS else 0
                    new_pref = OS_PREFS[(cur + step) % len(OS_PREFS)]
                    ui_state.os_pref = new_pref
                    ui_state.os_mode = resolve_effective_os_mode(ui_state)
                    hid_state.set_os_mode(ui_state.os_mode)
                    save_settings(new_pref, ui_state.route)
                    set_toast(ui_state, f'Alt key -> {new_pref} ({ui_state.os_mode})', now)
                elif idx == 4:
                    step = -1 if code in LEFT_KEYS else 1
                    cur = VOICE_TRIGGERS.index(ui_state.voice_trigger) if ui_state.voice_trigger in VOICE_TRIGGERS else 0
                    new_trig = VOICE_TRIGGERS[(cur + step) % len(VOICE_TRIGGERS)]
                    ui_state.voice_trigger = new_trig
                    voice_trig.set_mode(new_trig)
                    voice_cfg['trigger_key'] = new_trig
                    save_voice_config(voice_cfg)
                    set_toast(ui_state, f'Voice Key -> {VOICE_TRIGGER_LABELS[new_trig]}', now)
                elif idx == 5:
                    ui_state.voice_auto_space = not ui_state.voice_auto_space
                    voice_cfg['auto_space'] = ui_state.voice_auto_space
                    save_voice_config(voice_cfg)
                    lbl = 'Auto-Space ON' if ui_state.voice_auto_space else 'Manual Pick'
                    set_toast(ui_state, f'Voice Pinyin -> {lbl}', now)
                elif idx == 6 and (is_confirm or code in RIGHT_KEYS):
                    open_voice_setup()
                elif idx == 7 and is_confirm:
                    STOP = True

        elif ui_state.menu_mode == 'voice_setup':
            if code in (EV_KEY_ESC, EV_KEY_HELP, *LEFT_KEYS):
                if voice_web.running:
                    voice_web.stop()
                ui_state.voice_setup_url = ''
                ui_state.voice_setup_error = ''
                if code == EV_KEY_HELP:
                    ui_state.menu_mode = None
                else:
                    ui_state.menu_mode = 'main'

        elif ui_state.menu_mode == 'ble_devices':
            if code in (EV_KEY_ESC, *LEFT_KEYS):
                ui_state.menu_mode = 'main'
            elif code == EV_KEY_HELP:
                close_menu()
            elif code in UP_KEYS and ui_state.ble_devices:
                ui_state.ble_menu_index = (ui_state.ble_menu_index - 1) % len(ui_state.ble_devices)
            elif code in DOWN_KEYS and ui_state.ble_devices:
                ui_state.ble_menu_index = (ui_state.ble_menu_index + 1) % len(ui_state.ble_devices)
            elif code in (EV_KEY_ENTER, 57) and ui_state.ble_devices:
                dev = ui_state.ble_devices[ui_state.ble_menu_index]
                addr = dev['address']
                if dev.get('connected'):
                    daemon.send({'cmd': 'ble_disconnect', 'address': addr})
                    set_toast(ui_state, f'Disconnecting {dev["name"]}', now)
                else:
                    daemon.send({'cmd': 'ble_connect', 'address': addr})
                    set_toast(ui_state, f'Connecting {dev["name"]}...', now)
            elif code in (32, 111, 14) and ui_state.ble_devices:  # D / Del / Backspace -> Forget
                dev = ui_state.ble_devices[ui_state.ble_menu_index]
                daemon.send({'cmd': 'ble_remove', 'address': dev['address']})
                set_toast(ui_state, f'Forgot {dev["name"]}', now)

    def dispatch_hid_event(code: int, val: int, now: float) -> None:
        nonlocal last_key_release_ts, dirty
        kbd_rep, cons_rep, token = hid_state.process_evdev(code, val)
        if kbd_rep is not None:
            daemon.send({'cmd': 'kbd', 'report': kbd_rep.hex()})
            dirty = True
        if cons_rep is not None:
            daemon.send({'cmd': 'consumer', 'report': cons_rep.hex()})
            dirty = True

        ui_state.mod_mask = hid_state.active_mod_mask
        labels = hid_state.active_labels()
        ui_state.active_keys = labels
        if labels:
            ui_state.recent_keys = list(labels)
            ui_state.recent_keys_alpha = 1.0
        elif val == 0:
            last_key_release_ts = now

        if token is not None:
            ui_state.keys_sent += 1
            if token == '⌫':
                ui_state.tape = ui_state.tape[:-1]
            elif token == '⇥':
                ui_state.tape = (ui_state.tape + '  ')[-400:]
            else:
                ui_state.tape = (ui_state.tape + token)[-400:]
            dirty = True

    def sync_pending_mod_ui() -> None:
        nonlocal dirty
        p = voice_trig.pending_code
        if p == EV_KEY_LEFTCTRL:
            pm = MOD_LCTRL
        elif p == EV_KEY_LEFTALT:
            pm = MOD_LGUI if ui_state.os_mode == 'MAC' else MOD_LALT
        else:
            pm = 0
        if pm != ui_state.pending_mod_mask:
            ui_state.pending_mod_mask = pm
            dirty = True

    def enter_screen_lock(now: float) -> None:
        nonlocal dirty
        voice_trig.clear_pending()
        ui_state.pending_mod_mask = 0
        if ui_state.voice_state != 'idle':
            cancel_voice(now)
        hid_state.release_all()
        daemon.send({'cmd': 'release_all'})
        ui_state.active_keys = []
        ui_state.mod_mask = 0
        ui_state.menu_mode = None
        ui_state.screen_locked = True
        ui_state.lock_hold_progress = 0.0
        ui_state.lock_hold_rem = 0.0
        # Turn backlight off immediately, then pre-render lock card to framebuffer
        backlight.sleep_screen()
        fb.show_image(renderer.render(ui_state, now))
        dirty = False

    def exit_screen_lock(now: float) -> None:
        nonlocal dirty
        ui_state.screen_locked = False
        ui_state.lock_hold_progress = 0.0
        ui_state.lock_hold_rem = 0.0
        set_toast(ui_state, 'Screen unlocked', now, 1.8)
        fb.show_image(renderer.render(ui_state, now))
        backlight.wake_screen()
        dirty = False

    try:
        while not STOP:
            now = time.monotonic()

            # Adaptive poll interval: responsive during holds/recording, low CPU when dark/locked
            if screen_lock.locked and not screen_lock.screen_awake:
                wait_s = 0.25
            elif voice_trig.has_pending or screen_lock.is_holding_tab:
                wait_s = 0.03
            elif ui_state.voice_state == 'recording':
                wait_s = 0.06
            else:
                wait_s = 0.08

            watch_fds = [kbd_in.fd]
            if daemon.sock is not None:
                watch_fds.append(daemon.sock.fileno())
            try:
                select.select(watch_fds, [], [], wait_s)
            except InterruptedError:
                continue

            now = time.monotonic()

            # Poll Hold-TAB 3s lock / unlock / auto-sleep timers
            lock_poll = screen_lock.poll(now)
            if lock_poll['became_locked']:
                enter_screen_lock(now)
            elif lock_poll['became_unlocked']:
                exit_screen_lock(now)
            elif lock_poll['sleep_screen']:
                ui_state.lock_hold_progress = 0.0
                ui_state.lock_hold_rem = 0.0
                backlight.sleep_screen()
                dirty = False

            # Update smooth Hold-TAB progress bar when holding past tap threshold
            if screen_lock.is_holding_tab:
                prog, rem = screen_lock.lock_progress(now)
                if abs(prog - ui_state.lock_hold_progress) >= 0.02 or (prog > 0) != (ui_state.lock_hold_progress > 0):
                    ui_state.lock_hold_progress = prog
                    ui_state.lock_hold_rem = rem
                    dirty = True
            elif ui_state.lock_hold_progress > 0.0:
                ui_state.lock_hold_progress = 0.0
                ui_state.lock_hold_rem = 0.0
                dirty = True

            # Commit pending Mod-Tap key as a real modifier if held >= tap_max_sec
            if not screen_lock.locked and ui_state.daemon_connected and ui_state.menu_mode is None and ui_state.voice_state == 'idle':
                for f_code, f_val in voice_trig.poll_timeout(now):
                    dispatch_hid_event(f_code, f_val, now)
                sync_pending_mod_ui()

            # 1. Process physical keyboard events with minimal latency
            for code, val in kbd_in.read_events():
                # Screen-lock filter runs first so locked mode blocks ALL keys cleanly
                eff_mod_mask = hid_state.active_mod_mask | (1 if voice_trig.has_pending else 0)
                can_hold_lock = (
                    ui_state.daemon_connected
                    and ui_state.menu_mode is None
                    and ui_state.voice_state == 'idle'
                )
                l_act = screen_lock.process_event(
                    code,
                    val,
                    now,
                    eff_mod_mask,
                    IGNORED_EV_CODES,
                    can_start_hold=can_hold_lock,
                )
                if l_act['wake_screen']:
                    ui_state.lock_hold_progress = 0.0
                    ui_state.lock_hold_rem = 0.0
                    fb.show_image(renderer.render(ui_state, now))
                    backlight.wake_screen()
                    dirty = False
                if l_act['became_unlocked']:
                    exit_screen_lock(now)
                    continue
                if l_act['emit_tab_tap']:
                    if ui_state.voice_trigger == 'tab':
                        start_voice_recording(now)
                        dirty = True
                    else:
                        dispatch_hid_event(EV_KEY_TAB, 1, now)
                        ble_on = ui_state.ble_connected and not (ui_state.usb_connected and ui_state.route in ('AUTO', 'USB'))
                        time.sleep(0.025 if ble_on else 0.015)
                        dispatch_hid_event(EV_KEY_TAB, 0, now)
                    continue
                for f_code, f_val in l_act['forward']:
                    dispatch_hid_event(f_code, f_val, now)
                if l_act['handled']:
                    if ui_state.lock_hold_progress > 0.0 and not screen_lock.is_holding_tab:
                        ui_state.lock_hold_progress = 0.0
                        ui_state.lock_hold_rem = 0.0
                        dirty = True
                    continue

                if not ui_state.daemon_connected:
                    if val == 1 and code == EV_KEY_ESC:
                        STOP = True
                    continue

                if ui_state.menu_mode is not None:
                    if val == 1 or (val == 2 and code in (EV_KEY_UP, EV_KEY_DOWN, 33, 45, 17, 31, 36, 37)):
                        handle_menu_key(code, now)
                        dirty = True
                    continue

                # While voice recording/transcribing/typing is active, intercept control keys
                if ui_state.voice_state == 'recording':
                    if val == 1:
                        if voice_trig.is_stop_key(code):
                            voice_trig.swallow_release(code)
                            stop_and_send_voice(now)
                            dirty = True
                        elif code == EV_KEY_ESC:
                            voice_trig.swallow_release(code)
                            cancel_voice(now)
                            dirty = True
                    continue

                if ui_state.voice_state in ('transcribing', 'typing'):
                    if val == 1 and code == EV_KEY_ESC:
                        voice_trig.swallow_release(code)
                        cancel_voice(now)
                        dirty = True
                    continue

                # FN + H opens the in-app Control Menu
                if code == EV_KEY_HELP:
                    if val == 1:
                        screen_lock.cancel_hold()
                        open_menu()
                        dirty = True
                    continue

                # FN + J cycles to the next paired BLE device in order
                if code == EV_KEY_CYCLE_BLE:
                    if val == 1:
                        screen_lock.cancel_hold()
                        voice_trig.clear_pending()
                        ui_state.pending_mod_mask = 0
                        hid_state.release_all()
                        daemon.send({'cmd': 'release_all'})
                        ui_state.active_keys = []
                        ui_state.mod_mask = 0
                        daemon.send({'cmd': 'ble_cycle'})
                        dirty = True
                    continue

                # FN + B toggles BLE pairing mode on / off
                if code == EV_KEY_PAIR:
                    if val == 1:
                        screen_lock.cancel_hold()
                        voice_trig.clear_pending()
                        ui_state.pending_mod_mask = 0
                        hid_state.release_all()
                        daemon.send({'cmd': 'release_all'})
                        ui_state.active_keys = []
                        ui_state.mod_mask = 0
                        if ui_state.ble_pairing:
                            daemon.send({'cmd': 'ble_pair_stop'})
                            set_toast(ui_state, 'BLE Pairing stopped', now, 2.0)
                        else:
                            daemon.send({'cmd': 'ble_pair_start'})
                            set_toast(ui_state, f'BLE Pairing: "{ui_state.ble_name}"', now, 3.0)
                        dirty = True
                    continue

                # Filter through VoiceTriggerController (Mod-Tap CTRL/ALT, TAB, or FN+P)
                forward_events, trigger_voice = voice_trig.process_idle_event(
                    code, val, now, hid_state.active_mod_mask, IGNORED_EV_CODES
                )
                sync_pending_mod_ui()
                for f_code, f_val in forward_events:
                    dispatch_hid_event(f_code, f_val, now)
                if trigger_voice:
                    start_voice_recording(now)
                    dirty = True

            # 2. Process daemon status broadcasts
            if daemon.connected:
                for msg in daemon.poll_messages():
                    mtype = msg.get('type')
                    if mtype == 'status':
                        apply_status(ui_state, msg)
                        ui_state.os_mode = resolve_effective_os_mode(ui_state)
                        hid_state.set_os_mode(ui_state.os_mode)
                        dirty = True
                    elif mtype == 'toast':
                        set_toast(ui_state, str(msg.get('text', '')), now, 2.5)
                        dirty = True
                if not daemon.connected:
                    ui_state.daemon_connected = False
                    ui_state.daemon_error = daemon.last_error or 'Connection closed'
                    dirty = True
            elif now - last_reconnect_try > 2.0:
                last_reconnect_try = now
                if daemon.connect():
                    ui_state.daemon_connected = True
                    daemon.send({'cmd': 'set_route', 'route': ui_state.route})
                    daemon.send({'cmd': 'activate', 'usb': True, 'ble': True})
                    dirty = True

            # 2b. Process voice recording auto-stop & background ASR worker events
            if ui_state.voice_state == 'recording':
                ui_state.voice_elapsed = voice_rec.elapsed()
                ui_state.voice_level = voice_rec.level
                if not voice_rec.recording:
                    stop_and_send_voice(now)
                dirty = True
            elif ui_state.voice_state == 'transcribing':
                elapsed_tr = max(0.0, now - voice_phase_started)
                if abs(elapsed_tr - ui_state.voice_elapsed) >= 0.1:
                    ui_state.voice_elapsed = elapsed_tr
                    dirty = True

            while True:
                try:
                    ev_job, ev_kind, ev_text, ev_segs = voice_events.get_nowait()
                except queue.Empty:
                    break
                if ev_kind == 'cfg_saved' and isinstance(ev_segs, dict):
                    voice_cfg = dict(ev_segs)
                    ui_state.voice_has_key = bool(str(voice_cfg.get('api_key', '')).strip())
                    ui_state.voice_auto_space = bool(voice_cfg.get('auto_space', True))
                    trig = str(voice_cfg.get('trigger_key', ui_state.voice_trigger))
                    if trig in VOICE_TRIGGERS:
                        ui_state.voice_trigger = trig
                        voice_trig.set_mode(trig)
                    voice_rec.max_seconds = max(3, min(60, int(voice_cfg.get('max_seconds', 25))))
                    ui_state.voice_setup_saved = True
                    set_toast(ui_state, 'Voice config saved!', now, 2.5)
                    dirty = True
                    continue
                if ev_job != voice_job_id:
                    continue
                if ev_kind == 'typing':
                    ui_state.voice_state = 'typing'
                    dirty = True
                elif ev_kind == 'sent':
                    ui_state.voice_state = 'idle'
                    if ev_text:
                        sep = '\n' if (ui_state.tape and not ui_state.tape.endswith('\n')) else ''
                        ui_state.tape = (ui_state.tape + sep + ev_text + '\n')[-400:]
                        host_connected = (
                            (ui_state.usb_connected and ui_state.route in ('AUTO', 'USB', 'BOTH'))
                            or (ui_state.ble_connected and ui_state.route in ('AUTO', 'BLE', 'BOTH'))
                        )
                        py_preview = ' '.join(s.text for s in (ev_segs or []))
                        if not host_connected:
                            set_toast(ui_state, f'(No host) {ev_text}', now, 2.5)
                        elif py_preview and py_preview != ev_text:
                            set_toast(ui_state, f'{ev_text} -> {py_preview}', now, 2.5)
                        else:
                            set_toast(ui_state, f'Sent: {ev_text}', now, 2.0)
                    dirty = True
                elif ev_kind == 'empty':
                    ui_state.voice_state = 'idle'
                    set_toast(ui_state, 'No speech recognized', now, 2.0)
                    dirty = True
                elif ev_kind == 'error':
                    ui_state.voice_state = 'idle'
                    set_toast(ui_state, ev_text or 'Voice error', now, 3.0)
                    dirty = True
                elif ev_kind == 'done':
                    ui_state.voice_state = 'idle'
                    dirty = True

            # 3. Periodic battery poll & visual fade / blink refresh
            if now - last_bat_poll > 15.0:
                last_bat_poll = now
                pct = read_battery_pct()
                if pct != ui_state.battery_pct:
                    ui_state.battery_pct = pct
                    dirty = True

            if not ui_state.active_keys and ui_state.recent_keys_alpha > 0.0:
                elapsed = now - last_key_release_ts
                new_alpha = max(0.0, 1.0 - elapsed / 1.1)
                if abs(new_alpha - ui_state.recent_keys_alpha) > 0.25 or new_alpha == 0.0:
                    ui_state.recent_keys_alpha = new_alpha
                    dirty = True

            # Keep gentle 1.5Hz blink alive for cursor & pairing dot with low CPU usage
            blink_tick = int(now * 1.5)
            if blink_tick != last_blink_tick:
                last_blink_tick = blink_tick
                if ui_state.menu_mode is None and (ui_state.ble_pairing or ui_state.usb_connected or ui_state.ble_connected):
                    dirty = True

            if (ui_state.toast and now >= ui_state.toast_until) or dirty:
                if ui_state.toast and now >= ui_state.toast_until:
                    ui_state.toast = ''
                if not backlight.is_off:
                    frame = renderer.render(ui_state, now)
                    fb.show_image(frame)
                dirty = False

    finally:
        if voice_web.running:
            voice_web.stop()
        backlight.restore_if_off()
        voice_cancel.set()
        if voice_rec.recording:
            voice_rec.cancel()
        hid_state.release_all()
        if daemon.connected:
            daemon.send({'cmd': 'release_all'})
            daemon.send({'cmd': 'deactivate'})
            time.sleep(0.05)
            daemon.close()
        kbd_in.close()
        fb.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
