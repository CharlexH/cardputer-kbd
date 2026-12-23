#!/usr/bin/python3
"""Offline unit & visual verification suite for CardputerZero HID Keyboard."""

import os
from pathlib import Path
import struct
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from hid_descriptors import (
    BLE_REPORT_MAP,
    USB_CONSUMER_REPORT_DESC,
    USB_KEYBOARD_REPORT_DESC,
)
from keymap import (
    CONSUMER_KEYS,
    EV_KEY_HELP,
    EV_KEY_LEFTALT,
    EV_KEY_LEFTCTRL,
    EV_KEY_LEFTSHIFT,
    HidKeyboardState,
    IGNORED_EV_CODES,
    MOD_LALT,
    MOD_LCTRL,
    MOD_LGUI,
    MOD_LSHIFT,
    SYM_SURROGATE_KEYS,
)
from ui import HEIGHT, KeyboardRenderer, UiState, WIDTH
from generate_icon import build_icon
from pinyin import text_to_hid_segments
from hid_typer import char_to_hid
from qr_gen import make_qr_matrix, render_qr_image
from screen_lock import ScreenLockController
from voice import VoiceTriggerController
from web_setup import VoiceSetupServer


def parse_hid_collections(desc: bytes):
    """Lightweight HID short-item parser verifying balanced collections & valid lengths."""
    i = 0
    depth = 0
    report_ids = []
    while i < len(desc):
        b = desc[i]
        assert b != 0xFE, 'Unexpected long item'
        size_code = b & 0x03
        size = 4 if size_code == 3 else size_code
        tag = (b >> 4) & 0x0F
        itype = (b >> 2) & 0x03
        assert i + 1 + size <= len(desc), f'Truncated HID item at offset {i}'
        payload = desc[i + 1 : i + 1 + size]
        if itype == 0 and tag == 0xA:  # Collection
            depth += 1
        elif itype == 0 and tag == 0xC:  # End Collection
            depth -= 1
            assert depth >= 0, 'Unmatched End Collection'
        elif itype == 1 and tag == 0x8:  # Report ID
            report_ids.append(payload[0])
        i += 1 + size
    assert depth == 0, f'Unclosed HID collection (depth={depth})'
    return report_ids


def test_descriptors():
    assert len(USB_KEYBOARD_REPORT_DESC) == 63, f'Expected 63-byte Boot Keyboard desc, got {len(USB_KEYBOARD_REPORT_DESC)}'
    assert parse_hid_collections(USB_KEYBOARD_REPORT_DESC) == []
    assert parse_hid_collections(USB_CONSUMER_REPORT_DESC) == []
    rids = parse_hid_collections(BLE_REPORT_MAP)
    assert rids == [1, 2], f'Expected BLE Report IDs [1, 2], got {rids}'
    assert len(BLE_REPORT_MAP) < 200
    print('PASS: HID descriptors balanced and compliant')


def test_keymap_and_sym_layer():
    # Verify all 32 SYM surrogate keys from CardputerZero official keymap exist
    assert len(SYM_SURROGATE_KEYS) == 32, f'Expected 32 SYM keys, got {len(SYM_SURROGATE_KEYS)}'

    st = HidKeyboardState(os_mode='MAC')

    # Basic letter 'a' -> HID 0x04
    rep, cons, tok = st.process_evdev(30, 1)
    assert rep == bytes([0x00, 0x00, 0x04, 0, 0, 0, 0, 0])
    assert cons is None and tok == 'a'
    # Repeat (val=2) must be ignored
    assert st.process_evdev(30, 2) == (None, None, None)
    # Release
    rep, _, _ = st.process_evdev(30, 0)
    assert rep == b'\x00' * 8

    # MAC mode: Alt (56) + C (46) -> Cmd+C (MOD_LGUI + 0x06)
    st.process_evdev(EV_KEY_LEFTALT, 1)
    rep, _, tok = st.process_evdev(46, 1)
    assert rep == bytes([MOD_LGUI, 0x00, 0x06, 0, 0, 0, 0, 0])
    assert tok == '⌘C'
    st.release_all()

    # PC mode: Alt (56) + Tab (15) -> Alt+Tab (MOD_LALT + 0x2B)
    st.set_os_mode('PC')
    st.process_evdev(EV_KEY_LEFTALT, 1)
    rep, _, _ = st.process_evdev(15, 1)
    assert rep == bytes([MOD_LALT, 0x00, 0x2B, 0, 0, 0, 0, 0])
    st.release_all()

    # SYM shifted symbol: keycode 26 ('!') forces Shift ON even when Shift isn't held
    rep, _, tok = st.process_evdev(26, 1)
    assert rep == bytes([MOD_LSHIFT, 0x00, 0x1E, 0, 0, 0, 0, 0]) and tok == '!'
    st.process_evdev(26, 0)

    # SYM unshifted symbol: keycode 71 ('-') forces Shift OFF even if Shift is held
    st.process_evdev(EV_KEY_LEFTSHIFT, 1)
    rep, _, tok = st.process_evdev(71, 1)
    assert rep == bytes([0x00, 0x00, 0x2D, 0, 0, 0, 0, 0]) and tok == '-'
    st.release_all()

    # SYM keycode 93 ('?') -> Shift + '/' (0x38)
    rep, _, tok = st.process_evdev(93, 1)
    assert rep == bytes([MOD_LSHIFT, 0x00, 0x38, 0, 0, 0, 0, 0]) and tok == '?'
    st.release_all()

    # Consumer media key: Vol+ (115) -> 0x00E9
    rep, cons, tok = st.process_evdev(115, 1)
    assert rep is None and cons == struct.pack('<H', 0x00E9) and tok == '[VOL+]'
    rep, cons, _ = st.process_evdev(115, 0)
    assert cons == b'\x00\x00'

    # Ignored hardware layer keys (SYM/FN/SYM-SHIFT) produce nothing
    for ig in IGNORED_EV_CODES:
        assert st.process_evdev(ig, 1) == (None, None, None)

    # 6-key rollover cap
    for code in (30, 31, 32, 33, 34, 35, 36):  # a s d f g h j
        rep, _, _ = st.process_evdev(code, 1)
    assert len(rep) == 8 and rep[2:].count(0) == 0
    k, c = st.release_all()
    assert k == b'\x00' * 8 and c == b'\x00\x00'
    print('PASS: Keymap, SYM layer, MAC/PC modes, Consumer keys, and 6KRO verified')


def test_voice_pinyin_and_typer():
    segs = text_to_hid_segments('<|zh|><|NEUTRAL|>虹桥火车站。', auto_space=True)
    assert len(segs) == 1 and segs[0].text == 'hongqiaohuochezhan' and segs[0].commit_space

    segs2 = text_to_hid_segments('流浪地球2', auto_space=True)
    assert [(s.kind, s.text, s.commit_space) for s in segs2] == [
        ('pinyin', 'liulangdiqiu', True),
        ('ascii', '2', False),
    ]

    segs3 = text_to_hid_segments('音乐银行重庆', auto_space=False)
    assert len(segs3) == 1 and segs3[0].text == 'yinyueyinhangchongqing' and not segs3[0].commit_space

    segs4 = text_to_hid_segments('docker compose up!', auto_space=True)
    assert len(segs4) == 1 and segs4[0].kind == 'ascii' and segs4[0].text == 'docker compose up'

    for ch in 'azAZ09 -_=+[]\\;\',./!@#$%^&*()':
        assert char_to_hid(ch) is not None, f'Missing ASCII HID for {ch!r}'

    # Test VoiceTriggerController Mod-Tap CTRL (default, 0.24s tap threshold)
    vt = VoiceTriggerController(mode='ctrl', tap_max_sec=0.24)
    # 1) Quick solo tap CTRL (<0.24s) -> triggers ONLY on release, ZERO HID events sent!
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 1, 10.0, 0, IGNORED_EV_CODES)
    assert ev == [] and not trig and vt.has_pending
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 0, 10.12, 0, IGNORED_EV_CODES)
    assert ev == [] and trig and not vt.has_pending

    # 2) Fast chord Ctrl+C (20ms apart) -> commits CTRL down BEFORE C down, does NOT trigger voice!
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 1, 20.0, 0, IGNORED_EV_CODES)
    assert ev == [] and not trig
    ev, trig = vt.process_idle_event(46, 1, 20.02, 0, IGNORED_EV_CODES)  # C down
    assert ev == [(EV_KEY_LEFTCTRL, 1), (46, 1)] and not trig and not vt.has_pending
    ev, trig = vt.process_idle_event(46, 0, 20.08, MOD_LCTRL, IGNORED_EV_CODES)
    assert ev == [(46, 0)] and not trig
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 0, 20.10, MOD_LCTRL, IGNORED_EV_CODES)
    assert ev == [(EV_KEY_LEFTCTRL, 0)] and not trig

    # 3) Long hold CTRL (>=0.24s) -> timeout commits real CTRL down; later release does NOT trigger voice
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 1, 30.0, 0, IGNORED_EV_CODES)
    assert ev == [] and not trig
    assert vt.poll_timeout(30.18) == []
    assert vt.poll_timeout(30.25) == [(EV_KEY_LEFTCTRL, 1)]
    assert not vt.has_pending
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 0, 30.50, MOD_LCTRL, IGNORED_EV_CODES)
    assert ev == [(EV_KEY_LEFTCTRL, 0)] and not trig

    # 4) Fast rollover: typing 'o' release arriving while CTRL is held must NOT cancel CTRL tap!
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 1, 40.0, 0, IGNORED_EV_CODES)
    assert ev == [] and not trig
    ev, trig = vt.process_idle_event(24, 0, 40.02, 0, IGNORED_EV_CODES)  # lingering 'o' key-up
    assert ev == [(24, 0)] and not trig and vt.has_pending
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 0, 40.10, 0, IGNORED_EV_CODES)
    assert ev == [] and trig

    # 5) Multi-modifier chord (Shift already held + Ctrl) -> passes straight through
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 1, 50.0, MOD_LSHIFT, IGNORED_EV_CODES)
    assert ev == [(EV_KEY_LEFTCTRL, 1)] and not trig and not vt.has_pending

    # 6) Swallowed release after stopping recording does NOT leak or re-trigger
    vt.swallow_release(EV_KEY_LEFTCTRL)
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 0, 51.0, 0, IGNORED_EV_CODES)
    assert ev == [] and not trig

    # 7) Tap ALT mode
    vt.set_mode('alt')
    ev, trig = vt.process_idle_event(EV_KEY_LEFTALT, 1, 60.0, 0, IGNORED_EV_CODES)
    assert ev == [] and not trig
    ev, trig = vt.process_idle_event(EV_KEY_LEFTALT, 0, 60.10, 0, IGNORED_EV_CODES)
    assert ev == [] and trig

    # 8) TAB mode: bare TAB triggers voice, Alt+TAB passes through
    vt.set_mode('tab')
    ev, trig = vt.process_idle_event(15, 1, 70.0, 0, IGNORED_EV_CODES)
    assert ev == [] and trig
    ev, trig = vt.process_idle_event(15, 0, 70.05, 0, IGNORED_EV_CODES)
    assert ev == [] and not trig
    ev, trig = vt.process_idle_event(15, 1, 71.0, MOD_LALT, IGNORED_EV_CODES)
    assert ev == [(15, 1)] and not trig

    # 9) FN+P mode leaves CTRL/ALT/TAB completely untouched
    vt.set_mode('fn_p')
    ev, trig = vt.process_idle_event(EV_KEY_LEFTCTRL, 1, 80.0, 0, IGNORED_EV_CODES)
    assert ev == [(EV_KEY_LEFTCTRL, 1)] and not trig
    ev, trig = vt.process_idle_event(88, 1, 80.5, 0, IGNORED_EV_CODES)
    assert ev == [] and trig

    # Test ScreenLockController (Hold TAB 3s lock / TAB + ENTER or Hold TAB 3s unlock)
    sl = ScreenLockController(hold_sec=3.0, tap_max_sec=0.40, peek_sec=4.0)
    # 1) Short tap TAB (<0.40s) -> emits normal TAB tap, stays unlocked
    a = sl.process_event(15, 1, 10.0, 0, IGNORED_EV_CODES)
    assert a['handled'] and not a['emit_tab_tap']
    a = sl.process_event(15, 0, 10.15, 0, IGNORED_EV_CODES)
    assert a['handled'] and a['emit_tab_tap'] and not sl.locked

    # 2) Alt+Tab -> bypasses lock controller immediately with zero delay
    a = sl.process_event(15, 1, 11.0, MOD_LALT, IGNORED_EV_CODES)
    assert not a['handled'] and not sl.is_holding_tab

    # 3) Hold TAB 1.5s then release -> cancels lock silently, emits NO stray TAB
    sl.process_event(15, 1, 20.0, 0, IGNORED_EV_CODES)
    prog, rem = sl.lock_progress(21.5)
    assert 0.3 < prog < 0.6 and 1.4 < rem < 1.6
    a = sl.process_event(15, 0, 21.5, 0, IGNORED_EV_CODES)
    assert a['handled'] and not a['emit_tab_tap'] and not sl.locked

    # 4) Hold TAB 3.0s -> locks & turns screen off; releasing TAB does NOT wake screen
    sl.process_event(15, 1, 30.0, 0, IGNORED_EV_CODES)
    assert not sl.poll(32.5)['became_locked']
    assert sl.poll(33.05)['became_locked']
    assert sl.locked and not sl.screen_awake
    a = sl.process_event(15, 0, 33.2, 0, IGNORED_EV_CODES)
    assert a['handled'] and not a['wake_screen'] and not sl.screen_awake

    # 5) While locked & dark, random key 'a' is blocked and does NOT wake screen
    a = sl.process_event(30, 1, 35.0, 0, IGNORED_EV_CODES)
    assert a['handled'] and not a['wake_screen'] and sl.locked

    # 6) Pressing TAB wakes lock screen; 4s without ENTER puts it back to sleep
    a = sl.process_event(15, 1, 40.0, 0, IGNORED_EV_CODES)
    assert a['handled'] and a['wake_screen'] and sl.screen_awake
    sl.process_event(15, 0, 40.1, 0, IGNORED_EV_CODES)
    assert not sl.poll(43.5)['sleep_screen']
    assert sl.poll(44.1)['sleep_screen'] and not sl.screen_awake and sl.locked

    # 7) Pressing TAB then ENTER unlocks cleanly and swallows ENTER release
    assert sl.process_event(15, 1, 50.0, 0, IGNORED_EV_CODES)['wake_screen']
    sl.process_event(15, 0, 50.1, 0, IGNORED_EV_CODES)
    assert sl.process_event(28, 1, 51.0, 0, IGNORED_EV_CODES)['became_unlocked']
    assert not sl.locked
    assert sl.process_event(28, 0, 51.1, 0, IGNORED_EV_CODES)['handled']

    # 8) Symmetric Hold TAB 3s also unlocks when locked
    sl.process_event(15, 1, 60.0, 0, IGNORED_EV_CODES)
    assert sl.poll(63.1)['became_locked']
    sl.process_event(15, 0, 63.2, 0, IGNORED_EV_CODES)
    assert sl.process_event(15, 1, 70.0, 0, IGNORED_EV_CODES)['wake_screen']
    assert sl.poll(73.1)['became_unlocked'] and not sl.locked
    assert sl.process_event(15, 0, 73.2, 0, IGNORED_EV_CODES)['handled']

    # Test QR generator + on-demand local VoiceSetupServer
    qm = make_qr_matrix('http://192.168.1.247:8765')
    assert len(qm) == 25 and len(qm[0]) == 25
    qimg = render_qr_image('http://192.168.1.247:8765', box_size=124, quiet=3)
    assert qimg.size == (124, 124)

    srv = VoiceSetupServer()
    assert srv.start(preferred_port=0) and srv.running and srv.port > 0
    try:
        import urllib.request, json as _json
        with urllib.request.urlopen(f'http://127.0.0.1:{srv.port}/', timeout=3.0) as resp:
            html = resp.read().decode('utf-8')
            assert resp.status == 200 and 'cloud.siliconflow.cn' in html
        with urllib.request.urlopen(f'http://127.0.0.1:{srv.port}/api/config', timeout=3.0) as resp:
            cfg_j = _json.loads(resp.read().decode('utf-8'))
            assert 'has_key' in cfg_j and 'api_key' not in cfg_j  # raw secret never leaked!
    finally:
        srv.stop()
    assert not srv.running

    print('PASS: Offline Pinyin, polyphones, Mod-Tap voice triggers, Hold-TAB lock, QR web setup, and HID typer verified')


def test_ui_and_icon_renders(out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    r = KeyboardRenderer()

    scenarios = {
        '01_standby.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_mode='MAC',
            usb_sw_host=True,
            battery_pct=94,
        ),
        '02_usb_typing.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_mode='MAC',
            usb_enabled=True,
            usb_connected=True,
            usb_state='configured',
            battery_pct=100,
            led_mask=0x02,
            mod_mask=MOD_LGUI,
            active_keys=['CMD', 'C'],
            tape='Hello MacBook Pro!\nCardputerZero USB keyboard works\nfast & clean ⌘C',
        ),
        '03_ble_pairing.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_mode='MAC',
            usb_sw_host=True,
            ble_enabled=True,
            ble_pairing=True,
            ble_name='Cardputer KB',
            battery_pct=82,
        ),
        '04_ble_connected.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_pref='AUTO',
            os_mode='MAC',
            usb_sw_host=True,
            ble_enabled=True,
            ble_connected=True,
            ble_subscribed=True,
            ble_host='MacBook Pro',
            ble_host_is_apple=True,
            ble_devices=[
                {'name': 'MacBook Pro', 'address': 'AA:BB:CC:DD:EE:01', 'connected': True, 'paired': True},
                {'name': 'iPad Pro', 'address': 'AA:BB:CC:DD:EE:02', 'connected': False, 'paired': True},
            ],
            battery_pct=76,
            mod_mask=MOD_LGUI,
            active_keys=['CMD', 'C'],
            tape='git status\non branch main\nnothing to commit',
        ),
        '05_main_menu.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_mode='MAC',
            usb_connected=True,
            ble_enabled=True,
            ble_devices=[{'name': 'MacBook Pro', 'address': 'AA:BB:CC:DD:EE:FF', 'connected': True}],
            voice_trigger='ctrl',
            voice_has_key=True,
            menu_mode='main',
            menu_index=4,
            battery_pct=91,
        ),
        '06_ble_devices.png': UiState(
            daemon_connected=True,
            route='BLE',
            os_mode='MAC',
            ble_enabled=True,
            ble_connected=True,
            ble_devices=[
                {'name': 'Charlex MacBook Pro', 'address': 'AA:BB:CC:DD:EE:01', 'connected': True},
                {'name': 'iPad Pro M4', 'address': 'AA:BB:CC:DD:EE:02', 'connected': False},
            ],
            menu_mode='ble_devices',
            ble_menu_index=0,
            battery_pct=88,
        ),
        '07_voice_recording.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_pref='AUTO',
            os_mode='PC',
            ble_enabled=True,
            ble_connected=True,
            ble_host='LivingRoom TV',
            voice_state='recording',
            voice_elapsed=2.4,
            voice_level=0.72,
            voice_has_key=True,
            battery_pct=84,
        ),
        '08_voice_cjk_log.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_pref='AUTO',
            os_mode='PC',
            ble_enabled=True,
            ble_connected=True,
            ble_host='LivingRoom TV',
            voice_state='idle',
            voice_has_key=True,
            tape='虹桥火车站\n流浪地球2\ndocker ps\n',
            toast='流浪地球2 -> liulangdiqiu 2',
            toast_until=99.0,
            battery_pct=83,
        ),
        '09_locking_bar.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_mode='PC',
            ble_enabled=True,
            ble_connected=True,
            ble_host='LivingRoom TV',
            lock_hold_progress=0.62,
            lock_hold_rem=1.0,
            tape='docker ps\n',
            battery_pct=82,
        ),
        '10_screen_locked.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_mode='PC',
            ble_enabled=True,
            ble_connected=True,
            ble_host='LivingRoom TV',
            screen_locked=True,
            battery_pct=82,
        ),
        '11_voice_web_setup.png': UiState(
            daemon_connected=True,
            route='AUTO',
            os_mode='PC',
            ble_enabled=True,
            ble_connected=True,
            ble_host='LivingRoom TV',
            menu_mode='voice_setup',
            voice_setup_url='http://192.168.1.247:8765',
            battery_pct=86,
        ),
    }

    for fname, state in scenarios.items():
        img = r.render(state, now=1.0)
        assert img.size == (WIDTH, HEIGHT) and img.mode == 'RGB'
        img.save(out_dir / fname)

    icon = build_icon(100)
    assert icon.size == (100, 100) and icon.mode == 'RGBA'
    icon.save(out_dir / 'icon_100x100.png')
    print(f'PASS: Rendered {len(scenarios)} UI screens + icon to {out_dir}')


if __name__ == '__main__':
    test_descriptors()
    test_keymap_and_sym_layer()
    test_voice_pinyin_and_typer()
    preview_dir = Path(os.environ.get('PREVIEW_DIR', str(ROOT / 'previews')))
    test_ui_and_icon_renders(preview_dir)
