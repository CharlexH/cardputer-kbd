"""Pure-HID ASCII string and Pinyin-segment typer over USB/BLE daemon socket."""

import threading
import time
from typing import Callable, List, Optional, Tuple

from keymap import MOD_LSHIFT
from pinyin import TypingSegment

# US-QWERTY ASCII char -> (modifier_mask, HID usage ID)
_ASCII_HID: dict = {
    ' ': (0, 0x2C),
    '\t': (0, 0x2B),
    '\n': (0, 0x28),
    '!': (MOD_LSHIFT, 0x1E),
    '@': (MOD_LSHIFT, 0x1F),
    '#': (MOD_LSHIFT, 0x20),
    '$': (MOD_LSHIFT, 0x21),
    '%': (MOD_LSHIFT, 0x22),
    '^': (MOD_LSHIFT, 0x23),
    '&': (MOD_LSHIFT, 0x24),
    '*': (MOD_LSHIFT, 0x25),
    '(': (MOD_LSHIFT, 0x26),
    ')': (MOD_LSHIFT, 0x27),
    '-': (0, 0x2D),
    '_': (MOD_LSHIFT, 0x2D),
    '=': (0, 0x2E),
    '+': (MOD_LSHIFT, 0x2E),
    '[': (0, 0x2F),
    '{': (MOD_LSHIFT, 0x2F),
    ']': (0, 0x30),
    '}': (MOD_LSHIFT, 0x30),
    '\\': (0, 0x31),
    '|': (MOD_LSHIFT, 0x31),
    ';': (0, 0x33),
    ':': (MOD_LSHIFT, 0x33),
    "'": (0, 0x34),
    '"': (MOD_LSHIFT, 0x34),
    '`': (0, 0x35),
    '~': (MOD_LSHIFT, 0x35),
    ',': (0, 0x36),
    '<': (MOD_LSHIFT, 0x36),
    '.': (0, 0x37),
    '>': (MOD_LSHIFT, 0x37),
    '/': (0, 0x38),
    '?': (MOD_LSHIFT, 0x38),
}

for _i, _ch in enumerate('abcdefghijklmnopqrstuvwxyz'):
    _ASCII_HID[_ch] = (0, 0x04 + _i)
    _ASCII_HID[_ch.upper()] = (MOD_LSHIFT, 0x04 + _i)

for _i, _ch in enumerate('1234567890'):
    _ASCII_HID[_ch] = (0, 0x1E + _i)

EMPTY_REPORT_HEX = ('\x00' * 8).encode().hex()


def char_to_hid(ch: str) -> Optional[Tuple[int, int]]:
    return _ASCII_HID.get(ch)


def build_key_report_hex(mod: int, usage: int) -> str:
    return bytes([mod, 0x00, usage, 0, 0, 0, 0, 0]).hex()


def type_segments(
    segments: List[TypingSegment],
    send_report_hex: Callable[[str], None],
    cancel_event: Optional[threading.Event] = None,
    ble_pacing: bool = False,
) -> int:
    """Type all segments as HID keystrokes. Returns count of characters sent.

    Uses slightly wider intervals over BLE so host connection intervals (15-30ms)
    never drop characters on macOS / Android TV / car head units / game consoles.
    """
    hold_s = 0.018 if ble_pacing else 0.010
    gap_s = 0.020 if ble_pacing else 0.012
    commit_pause_s = 0.095 if ble_pacing else 0.070

    sent = 0
    send_report_hex(EMPTY_REPORT_HEX)
    time.sleep(gap_s)

    for seg in segments:
        if cancel_event and cancel_event.is_set():
            break

        for ch in seg.text:
            if cancel_event and cancel_event.is_set():
                break
            pair = char_to_hid(ch)
            if pair is None:
                continue
            mod, usage = pair
            send_report_hex(build_key_report_hex(mod, usage))
            time.sleep(hold_s)
            send_report_hex(EMPTY_REPORT_HEX)
            time.sleep(gap_s)
            sent += 1

        if seg.commit_space and not (cancel_event and cancel_event.is_set()):
            # Brief settle so host IME registers the complete pinyin syllable before Space
            time.sleep(0.045)
            send_report_hex(build_key_report_hex(0, 0x2C))  # Space -> commit 1st candidate
            time.sleep(hold_s)
            send_report_hex(EMPTY_REPORT_HEX)
            time.sleep(commit_pause_s)

    send_report_hex(EMPTY_REPORT_HEX)
    return sent
