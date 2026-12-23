"""Authoritative CardputerZero evdev -> USB/BLE HID keyboard & consumer mapper.

Matches the exact three-layer device-tree keymap of tca8418_keypad_m5stack and
the official CardputerZero symbol table (/usr/share/keymaps/tca8418_keypad_m5stack_keymap.map).
"""

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
import struct

# HID Modifier Bitmasks (Keyboard report byte 0)
MOD_LCTRL = 0x01
MOD_LSHIFT = 0x02
MOD_LALT = 0x04
MOD_LGUI = 0x08
MOD_RCTRL = 0x10
MOD_RSHIFT = 0x20
MOD_RALT = 0x40
MOD_RGUI = 0x80

# Special CardputerZero evdev codes
EV_KEY_ESC = 1
EV_KEY_TAB = 15
EV_KEY_ENTER = 28
EV_KEY_LEFTCTRL = 29
EV_KEY_LEFTSHIFT = 42
EV_KEY_LEFTALT = 56
EV_KEY_UP = 103
EV_KEY_LEFT = 105
EV_KEY_RIGHT = 106
EV_KEY_DOWN = 108
EV_KEY_VOICE = 88       # FN + P (KEY_F12) -> toggle Voice Recording / Send
EV_KEY_CYCLE_BLE = 99   # FN + J (KEY_SYSRQ) -> cycle next paired BLE device
EV_KEY_PAIR = 110       # FN + B (KEY_INSERT) -> toggle BLE Pairing shortcut
EV_KEY_HELP = 138       # FN + H -> toggles our in-app Control Menu
EV_KEY_SYM_HW = 383     # KEY_CD  -> physical SYM layer button (handled by kernel driver)
EV_KEY_FN_HW = 389      # KEY_DVD -> physical FN layer button (handled by kernel driver)
EV_KEY_SYM_SHIFT = 78   # KEY_KPPLUS -> physical SHIFT position in linux,keymap1

IGNORED_EV_CODES = frozenset({EV_KEY_SYM_HW, EV_KEY_FN_HW, EV_KEY_SYM_SHIFT})


@dataclass(frozen=True)
class KeySpec:
    """Mapping from a Linux evdev keycode to a USB HID usage."""
    usage: int
    label: str                  # Keycap label shown in UI
    tape_normal: str            # Short token appended to typing tape when unshifted
    tape_shifted: str           # Short token appended to typing tape when shifted
    # None = inherit physical Shift; True = force Shift ON; False = force Shift OFF
    force_shift: Optional[bool] = None


# Standard Layer 0 (normal) + Layer 2 (FN) Keyboard Usages (HID Usage Page 0x07)
STANDARD_KEYS: Dict[int, KeySpec] = {
    # Control & Whitespace
    1:   KeySpec(0x29, 'ESC',  '⎋', '⎋'),
    14:  KeySpec(0x2A, 'BS',   '⌫', '⌫'),
    15:  KeySpec(0x2B, 'TAB',  '⇥', '⇥'),
    28:  KeySpec(0x28, 'RET',  '\n', '\n'),
    57:  KeySpec(0x2C, 'SPC',  ' ', ' '),
    58:  KeySpec(0x39, 'CAPS', '⇪', '⇪'),

    # Numbers
    2:   KeySpec(0x1E, '1', '1', '!'),
    3:   KeySpec(0x1F, '2', '2', '@'),
    4:   KeySpec(0x20, '3', '3', '#'),
    5:   KeySpec(0x21, '4', '4', '$'),
    6:   KeySpec(0x22, '5', '5', '%'),
    7:   KeySpec(0x23, '6', '6', '^'),
    8:   KeySpec(0x24, '7', '7', '&'),
    9:   KeySpec(0x25, '8', '8', '*'),
    10:  KeySpec(0x26, '9', '9', '('),
    11:  KeySpec(0x27, '0', '0', ')'),
    12:  KeySpec(0x2D, '-', '-', '_'),
    13:  KeySpec(0x2E, '=', '=', '+'),

    # Letters
    16:  KeySpec(0x14, 'Q', 'q', 'Q'),
    17:  KeySpec(0x1A, 'W', 'w', 'W'),
    18:  KeySpec(0x08, 'E', 'e', 'E'),
    19:  KeySpec(0x15, 'R', 'r', 'R'),
    20:  KeySpec(0x17, 'T', 't', 'T'),
    21:  KeySpec(0x1C, 'Y', 'y', 'Y'),
    22:  KeySpec(0x18, 'U', 'u', 'U'),
    23:  KeySpec(0x0C, 'I', 'i', 'I'),
    24:  KeySpec(0x12, 'O', 'o', 'O'),
    25:  KeySpec(0x13, 'P', 'p', 'P'),
    30:  KeySpec(0x04, 'A', 'a', 'A'),
    31:  KeySpec(0x16, 'S', 's', 'S'),
    32:  KeySpec(0x07, 'D', 'd', 'D'),
    33:  KeySpec(0x09, 'F', 'f', 'F'),
    34:  KeySpec(0x0A, 'G', 'g', 'G'),
    35:  KeySpec(0x0B, 'H', 'h', 'H'),
    36:  KeySpec(0x0D, 'J', 'j', 'J'),
    37:  KeySpec(0x0E, 'K', 'k', 'K'),
    38:  KeySpec(0x0F, 'L', 'l', 'L'),
    44:  KeySpec(0x1D, 'Z', 'z', 'Z'),
    45:  KeySpec(0x1B, 'X', 'x', 'X'),
    46:  KeySpec(0x06, 'C', 'c', 'C'),
    47:  KeySpec(0x19, 'V', 'v', 'V'),
    48:  KeySpec(0x05, 'B', 'b', 'B'),
    49:  KeySpec(0x11, 'N', 'n', 'N'),
    50:  KeySpec(0x10, 'M', 'm', 'M'),

    # Function Keys (FN + 1..0, O, P)
    59:  KeySpec(0x3A, 'F1',  'F1',  'F1'),
    60:  KeySpec(0x3B, 'F2',  'F2',  'F2'),
    61:  KeySpec(0x3C, 'F3',  'F3',  'F3'),
    62:  KeySpec(0x3D, 'F4',  'F4',  'F4'),
    63:  KeySpec(0x3E, 'F5',  'F5',  'F5'),
    64:  KeySpec(0x3F, 'F6',  'F6',  'F6'),
    65:  KeySpec(0x40, 'F7',  'F7',  'F7'),
    66:  KeySpec(0x41, 'F8',  'F8',  'F8'),
    67:  KeySpec(0x42, 'F9',  'F9',  'F9'),
    68:  KeySpec(0x43, 'F10', 'F10', 'F10'),
    87:  KeySpec(0x44, 'F11', 'F11', 'F11'),
    88:  KeySpec(0x45, 'F12', 'F12', 'F12'),

    # Navigation & Editing (FN layer)
    99:  KeySpec(0x46, 'PRTSC', '[PS]', '[PS]'),
    110: KeySpec(0x49, 'INS',   'INS', 'INS'),
    102: KeySpec(0x4A, 'HOME',  '↖',  '↖'),
    104: KeySpec(0x4B, 'PGUP',  '⇞',  '⇞'),
    111: KeySpec(0x4C, 'DEL',   '⌦',  '⌦'),
    107: KeySpec(0x4D, 'END',   '↘',  '↘'),
    109: KeySpec(0x4E, 'PGDN',  '⇟',  '⇟'),
    106: KeySpec(0x4F, '→',     '→',  '→'),
    105: KeySpec(0x50, '←',     '←',  '←'),
    108: KeySpec(0x51, '↓',     '↓',  '↓'),
    103: KeySpec(0x52, '↑',     '↑',  '↑'),
}

# CardputerZero SYM Layer (linux,keymap1) -> Exact US-QWERTY HID Key + Shift State
# Verified 1:1 against /usr/share/keymaps/tca8418_keypad_m5stack_keymap.map
SYM_SURROGATE_KEYS: Dict[int, KeySpec] = {
    # Row 4 / Row 0 (SYM + 1..0) -> ! @ # $ % ^ & * ( )
    26:  KeySpec(0x1E, '!', '!', '!', force_shift=True),
    27:  KeySpec(0x1F, '@', '@', '@', force_shift=True),
    39:  KeySpec(0x20, '#', '#', '#', force_shift=True),
    40:  KeySpec(0x21, '$', '$', '$', force_shift=True),
    41:  KeySpec(0x22, '%', '%', '%', force_shift=True),
    43:  KeySpec(0x23, '^', '^', '^', force_shift=True),
    51:  KeySpec(0x24, '&', '&', '&', force_shift=True),
    52:  KeySpec(0x25, '*', '*', '*', force_shift=True),
    53:  KeySpec(0x26, '(', '(', '(', force_shift=True),
    94:  KeySpec(0x27, ')', ')', ')', force_shift=True),

    # Row 1 (SYM + Q..P) -> ~ ` _ - + = [ ] { }
    55:  KeySpec(0x35, '~', '~', '~', force_shift=True),
    69:  KeySpec(0x35, '`', '`', '`', force_shift=False),
    70:  KeySpec(0x2D, '_', '_', '_', force_shift=True),
    71:  KeySpec(0x2D, '-', '-', '-', force_shift=False),
    72:  KeySpec(0x2E, '+', '+', '+', force_shift=True),
    73:  KeySpec(0x2E, '=', '=', '=', force_shift=False),
    74:  KeySpec(0x2F, '[', '[', '[', force_shift=False),
    75:  KeySpec(0x30, ']', ']', ']', force_shift=False),
    76:  KeySpec(0x2F, '{', '{', '{', force_shift=True),
    77:  KeySpec(0x30, '}', '}', '}', force_shift=True),

    # Row 2 (SYM + A..L) -> ; : ' " < > \ |
    79:  KeySpec(0x33, ';', ';', ';', force_shift=False),
    80:  KeySpec(0x33, ':', ':', ':', force_shift=True),
    81:  KeySpec(0x34, "'", "'", "'", force_shift=False),
    82:  KeySpec(0x34, '"', '"', '"', force_shift=True),
    83:  KeySpec(0x36, '<', '<', '<', force_shift=True),
    85:  KeySpec(0x37, '>', '>', '>', force_shift=True),
    86:  KeySpec(0x31, '\\', '\\', '\\', force_shift=False),
    89:  KeySpec(0x31, '|', '|', '|', force_shift=True),

    # Row 3 (SYM + V B N M) -> , . / ?
    90:  KeySpec(0x36, ',', ',', ',', force_shift=False),
    91:  KeySpec(0x37, '.', '.', '.', force_shift=False),
    92:  KeySpec(0x38, '/', '/', '/', force_shift=False),
    93:  KeySpec(0x38, '?', '?', '?', force_shift=True),
}

KEY_TABLE: Dict[int, KeySpec] = {**STANDARD_KEYS, **SYM_SURROGATE_KEYS}

# Consumer Control Usages (HID Usage Page 0x0C, 16-bit)
CONSUMER_KEYS: Dict[int, Tuple[int, str]] = {
    113: (0x00E2, 'MUTE'),
    114: (0x00EA, 'VOL-'),
    115: (0x00E9, 'VOL+'),
    163: (0x00B5, 'NEXT'),
    164: (0x00CD, 'PLAY'),
    165: (0x00B6, 'PREV'),
    224: (0x0070, 'BRI-'),
    225: (0x006F, 'BRI+'),
}

MODIFIER_BASE_CODES = {
    29:  'LCTRL',
    42:  'LSHIFT',
    56:  'LALT',
    125: 'LGUI',
    97:  'RCTRL',
    54:  'RSHIFT',
    100: 'RALT',
    126: 'RGUI',
}


class HidKeyboardState:
    """Tracks pressed evdev keys and builds USB/BLE 8-byte keyboard + 2-byte consumer reports."""

    def __init__(self, os_mode: str = 'MAC'):
        self.os_mode = os_mode if os_mode in ('MAC', 'PC') else 'MAC'
        self._held_mods: Dict[int, str] = {}     # ev_code -> modifier name
        self._held_keys: List[Tuple[int, KeySpec]] = []  # ordered list of (ev_code, KeySpec)
        self._held_consumer: List[Tuple[int, int, str]] = []  # (ev_code, usage16, label)
        self.last_kbd_report = b'\x00' * 8
        self.last_consumer_report = b'\x00\x00'

    def set_os_mode(self, os_mode: str) -> None:
        if os_mode in ('MAC', 'PC'):
            self.os_mode = os_mode

    def _modifier_bit(self, name: str) -> int:
        if name == 'LCTRL':
            return MOD_LCTRL
        if name == 'LSHIFT':
            return MOD_LSHIFT
        if name == 'LALT':
            return MOD_LGUI if self.os_mode == 'MAC' else MOD_LALT
        if name == 'LGUI':
            return MOD_LALT if self.os_mode == 'MAC' else MOD_LGUI
        if name == 'RCTRL':
            return MOD_RCTRL
        if name == 'RSHIFT':
            return MOD_RSHIFT
        if name == 'RALT':
            return MOD_RGUI if self.os_mode == 'MAC' else MOD_RALT
        if name == 'RGUI':
            return MOD_RALT if self.os_mode == 'MAC' else MOD_RGUI
        return 0

    @property
    def active_mod_mask(self) -> int:
        mask = 0
        for name in self._held_mods.values():
            mask |= self._modifier_bit(name)
        return mask

    def active_labels(self) -> List[str]:
        """Returns visual keycap labels currently held down."""
        labels: List[str] = []
        mask = self.active_mod_mask
        if mask & (MOD_LCTRL | MOD_RCTRL):
            labels.append('CTRL')
        if mask & (MOD_LSHIFT | MOD_RSHIFT):
            labels.append('SHIFT')
        if mask & (MOD_LALT | MOD_RALT):
            labels.append('ALT')
        if mask & (MOD_LGUI | MOD_RGUI):
            labels.append('CMD' if self.os_mode == 'MAC' else 'WIN')
        for _, spec in self._held_keys:
            labels.append(spec.label)
        for _, _, lbl in self._held_consumer:
            labels.append(lbl)
        return labels

    def build_keyboard_report(self) -> bytes:
        mod_mask = self.active_mod_mask

        # Apply explicit shift overrides from SYM-layer symbols.
        # If multiple keys are held, the most recent SYM symbol dictates forced shift.
        for _, spec in self._held_keys:
            if spec.force_shift is True:
                mod_mask |= MOD_LSHIFT
            elif spec.force_shift is False:
                mod_mask &= ~(MOD_LSHIFT | MOD_RSHIFT)

        usages: List[int] = []
        for _, spec in self._held_keys:
            if spec.usage not in usages:
                usages.append(spec.usage)
            if len(usages) >= 6:
                break

        report = bytes([mod_mask, 0x00] + usages + [0x00] * (6 - len(usages)))
        self.last_kbd_report = report
        return report

    def build_consumer_report(self) -> bytes:
        usage = self._held_consumer[-1][1] if self._held_consumer else 0
        report = struct.pack('<H', usage)
        self.last_consumer_report = report
        return report

    def process_evdev(self, ev_code: int, value: int) -> Tuple[Optional[bytes], Optional[bytes], Optional[str]]:
        """Process an EV_KEY event (value: 1=down, 0=up, 2=repeat).

        Returns (kbd_report_or_None, consumer_report_or_None, tape_token_or_None).
        Autorepeat (value == 2) is intentionally ignored because the USB/BLE host OS
        performs key repeat while the HID key remains held in the report.
        """
        if value == 2 or ev_code in IGNORED_EV_CODES:
            return None, None, None

        # Modifier keys
        if ev_code in MODIFIER_BASE_CODES:
            if value == 1:
                self._held_mods[ev_code] = MODIFIER_BASE_CODES[ev_code]
            elif value == 0:
                self._held_mods.pop(ev_code, None)
            new_rep = self.build_keyboard_report()
            return new_rep, None, None

        # Consumer / media keys
        if ev_code in CONSUMER_KEYS:
            usage16, lbl = CONSUMER_KEYS[ev_code]
            self._held_consumer = [x for x in self._held_consumer if x[0] != ev_code]
            token = None
            if value == 1:
                self._held_consumer.append((ev_code, usage16, lbl))
                token = f'[{lbl}]'
            new_cons = self.build_consumer_report()
            return None, new_cons, token

        # Standard or SYM-surrogate keyboard keys
        spec = KEY_TABLE.get(ev_code)
        if spec is None:
            return None, None, None

        self._held_keys = [x for x in self._held_keys if x[0] != ev_code]
        token = None
        if value == 1:
            self._held_keys.append((ev_code, spec))
            shifted = bool(self.active_mod_mask & (MOD_LSHIFT | MOD_RSHIFT))
            if spec.force_shift is True:
                shifted = True
            elif spec.force_shift is False:
                shifted = False
            token = spec.tape_shifted if shifted else spec.tape_normal
            # Prefix non-shift shortcuts for clear visual feedback on tape
            non_shift = self.active_mod_mask & ~(MOD_LSHIFT | MOD_RSHIFT)
            if non_shift:
                prefix = ''
                if non_shift & (MOD_LCTRL | MOD_RCTRL):
                    prefix += '^'
                if non_shift & (MOD_LALT | MOD_RALT):
                    prefix += '⌥' if self.os_mode == 'MAC' else 'A-'
                if non_shift & (MOD_LGUI | MOD_RGUI):
                    prefix += '⌘' if self.os_mode == 'MAC' else 'W-'
                token = f'{prefix}{spec.label}'

        new_rep = self.build_keyboard_report()
        return new_rep, None, token

    def release_all(self) -> Tuple[bytes, bytes]:
        """Clear all held keys and return all-zero release reports."""
        self._held_mods.clear()
        self._held_keys.clear()
        self._held_consumer.clear()
        self.last_kbd_report = b'\x00' * 8
        self.last_consumer_report = b'\x00\x00'
        return self.last_kbd_report, self.last_consumer_report
