"""320x170 split-column hardware UI renderer for CardputerZero HID Keyboard.

Layout:
  - Top bar (24px): USB green/gray pill, BLE cyan/violet/gray pill, optional route
    lock badge (hidden in AUTO), right-aligned keymap badge (⌘MAC / PC) + battery.
  - Sub-status line (16px): active host / pairing status + gentle USB-SW hint.
  - Split main area (100px):
      * Left (54px): vertical modifier keycap column (CTRL / SHIFT / ⌘CMD / CAPS).
      * Right (248px): plain-text typing log card with compact top "READY" header
        and multiline auto-wrapping monospace text area.
  - Bottom footer (22px): [FN+B] Pair  [FN+H] Menu  Hold ESC 3s (or live toast).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from PIL import Image, ImageDraw, ImageFont

from qr_gen import render_qr_image

WIDTH = 320
HEIGHT = 170

# Palette — Dark industrial hardware instrument
C_BG = (11, 14, 20)
C_BAR = (17, 22, 34)
C_CARD = (18, 23, 34)
C_CARD_INSET = (12, 16, 24)
C_BORDER = (38, 48, 68)
C_BORDER_SOFT = (28, 36, 52)
C_TEXT = (241, 245, 249)
C_SUB = (148, 163, 184)
C_MUTED = (88, 102, 126)

C_USB = (34, 197, 94)        # Emerald green
C_USB_BG = (16, 48, 32)
C_BLE = (56, 189, 248)       # Electric cyan
C_BLE_BG = (14, 44, 62)
C_PAIR = (167, 139, 250)     # Soft violet
C_PAIR_BG = (42, 30, 68)
C_AMBER = (245, 158, 11)     # M5Stack amber-orange
C_AMBER_BG = (58, 38, 12)
C_ERR = (239, 68, 68)
C_ERR_BG = (58, 18, 22)

C_KEY_BG = (34, 43, 60)
C_SEL_BG = (34, 52, 82)
C_SEL_BORDER = (56, 189, 248)


FONT_DIR_CANDIDATES = [
    Path('/usr/share/APPLaunch/share/font'),
    Path('/usr/share/fonts/truetype/dejavu'),
    Path('/System/Library/Fonts'),
    Path('/System/Library/Fonts/Supplemental'),
]


def _find_font(names: List[str]) -> Optional[str]:
    for d in FONT_DIR_CANDIDATES:
        if not d.exists():
            continue
        for name in names:
            p = d / name
            if p.exists():
                return str(p)
    return None


class FontBank:
    def __init__(self):
        self._mono_bold = _find_font([
            'JetBrainsMono-Bold.ttf',
            'DejaVuSansMono-Bold.ttf',
            'DejaVuSansMono.ttf',
            'Menlo.ttc',
        ])
        self._mono_reg = _find_font([
            'JetBrainsMono-Regular.ttf',
            'DejaVuSansMono.ttf',
            'LiberationMono-Regular.ttf',
            'Menlo.ttc',
        ])
        self._cjk_reg = _find_font([
            'AlibabaPuHuiTi-3-55-Regular.ttf',
            'NotoSansCJK-Regular.ttc',
            'PingFang.ttc',
        ])
        self._cache: Dict[Tuple[str, int], ImageFont.FreeTypeFont] = {}

    def get(self, kind: str, size: int):
        key = (kind, size)
        if key not in self._cache:
            if kind == 'mono_b':
                path = self._mono_bold
            elif kind == 'cjk':
                path = self._cjk_reg or self._mono_reg
            else:
                path = self._mono_reg
            if path:
                try:
                    self._cache[key] = ImageFont.truetype(path, size)
                except OSError:
                    self._cache[key] = ImageFont.load_default()
            else:
                self._cache[key] = ImageFont.load_default()
        return self._cache[key]


@dataclass
class UiState:
    daemon_connected: bool = False
    daemon_error: str = ''

    route: str = 'AUTO'              # AUTO | USB | BLE | BOTH
    os_pref: str = 'AUTO'            # AUTO | MAC | PC
    os_mode: str = 'MAC'             # Resolved active mode: MAC | PC

    usb_enabled: bool = False
    usb_connected: bool = False
    usb_sw_host: bool = False        # True when physical USB-SW is in Host position
    usb_state: str = 'off'
    usb_error: str = ''

    ble_enabled: bool = False
    ble_connected: bool = False
    ble_subscribed: bool = False
    ble_pairing: bool = False
    ble_name: str = 'Cardputer KB'
    ble_host: str = ''
    ble_host_is_apple: Optional[bool] = None
    ble_error: str = ''
    ble_devices: List[dict] = field(default_factory=list)

    battery_pct: int = 100
    led_mask: int = 0                # bit0=Num, bit1=Caps, bit2=Scroll
    mod_mask: int = 0                # active committed modifier bits
    pending_mod_mask: int = 0        # Mod-Tap key physically pressed (< tap_max_sec)

    active_keys: List[str] = field(default_factory=list)
    recent_keys: List[str] = field(default_factory=list)
    recent_keys_alpha: float = 0.0
    tape: str = ''
    keys_sent: int = 0

    toast: str = ''
    toast_until: float = 0.0

    # Voice input state: 'idle' | 'recording' | 'transcribing' | 'typing'
    voice_state: str = 'idle'
    voice_elapsed: float = 0.0
    voice_level: float = 0.0
    voice_trigger: str = 'ctrl'      # ctrl | alt | tab | fn_p
    voice_auto_space: bool = True
    voice_has_key: bool = False
    voice_setup_url: str = ''
    voice_setup_saved: bool = False
    voice_setup_error: str = ''

    # Screen lock state (Hold TAB 3s)
    screen_locked: bool = False
    lock_hold_progress: float = 0.0  # 0..1 while holding TAB past 0.4s
    lock_hold_rem: float = 0.0

    # Menu state: None | 'main' | 'ble_devices' | 'voice_setup'
    menu_mode: Optional[str] = None
    menu_index: int = 0
    ble_menu_index: int = 0


def _voice_key_badge(trigger: str) -> str:
    return {'ctrl': 'CTRL', 'alt': 'ALT', 'tab': 'TAB', 'fn_p': 'FN+P'}.get(trigger, 'CTRL')


def _voice_key_label(trigger: str) -> str:
    return {'ctrl': 'Tap CTRL', 'alt': 'Tap ALT', 'tab': 'TAB', 'fn_p': 'FN+P'}.get(trigger, 'Tap CTRL')


def _has_cjk(text: str) -> bool:
    return any(0x3000 <= ord(ch) <= 0x9FFF or 0xFF00 <= ord(ch) <= 0xFFEF for ch in text)


def _display_width(ch: str) -> int:
    return 2 if (0x3000 <= ord(ch) <= 0x9FFF or 0xFF00 <= ord(ch) <= 0xFFEF) else 1


def _text_size(draw: ImageDraw.ImageDraw, text: str, font) -> Tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)] + '…'


def _wrap_plain_text(text: str, cols: int, max_lines: int) -> List[str]:
    """Wrap multiline text (CJK width=2, ASCII width=1) and keep trailing lines."""
    lines: List[str] = []
    raw_lines = text.split('\n') if text else ['']
    for rl in raw_lines:
        if not rl:
            lines.append('')
            continue
        cur = []
        w = 0
        for ch in rl:
            cw = _display_width(ch)
            if w + cw > cols and cur:
                lines.append(''.join(cur))
                cur = [ch]
                w = cw
            else:
                cur.append(ch)
                w += cw
        if cur:
            lines.append(''.join(cur))
    if not lines:
        lines = ['']
    return lines[-max_lines:]


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    bg: Tuple[int, int, int],
    fg: Tuple[int, int, int],
    border: Optional[Tuple[int, int, int]] = None,
    dot_color: Optional[Tuple[int, int, int]] = None,
    pad_x: int = 5,
    height: int = 15,
    radius: int = 4,
) -> int:
    tw, th = _text_size(draw, text, font)
    dot_w = 7 if dot_color is not None else 0
    w = pad_x * 2 + dot_w + tw
    draw.rounded_rectangle([x, y, x + w, y + height], radius=radius, fill=bg, outline=border)
    tx = x + pad_x
    if dot_color is not None:
        cy = y + height // 2
        draw.ellipse([tx, cy - 2, tx + 4, cy + 2], fill=dot_color)
        tx += dot_w
    draw.text((tx, y + (height - th) // 2 - 1), text, font=font, fill=fg)
    return w


class KeyboardRenderer:
    def __init__(self):
        self.fonts = FontBank()
        self._qr_cache_url: str = ''
        self._qr_cache_img: Optional[Image.Image] = None

    def render(self, st: UiState, now: float) -> Image.Image:
        img = Image.new('RGB', (WIDTH, HEIGHT), C_BG)
        d = ImageDraw.Draw(img)

        self._draw_top_bar(d, st, now)

        if st.screen_locked:
            self._draw_lock_screen(d, st)
            return img

        if not st.daemon_connected:
            self._draw_daemon_offline(d, st)
            self._draw_footer(d, st, now)
            return img

        self._draw_status_line(d, st, now)
        self._draw_split_main(d, st, now)
        self._draw_footer(d, st, now)

        if st.menu_mode == 'main':
            img = Image.blend(img, Image.new('RGB', (WIDTH, HEIGHT), (4, 6, 10)), 0.72)
            d = ImageDraw.Draw(img)
            self._draw_main_menu(d, st)
        elif st.menu_mode == 'ble_devices':
            img = Image.blend(img, Image.new('RGB', (WIDTH, HEIGHT), (4, 6, 10)), 0.72)
            d = ImageDraw.Draw(img)
            self._draw_ble_devices_menu(d, st)
        elif st.menu_mode == 'voice_setup':
            img = Image.blend(img, Image.new('RGB', (WIDTH, HEIGHT), (4, 6, 10)), 0.80)
            self._draw_voice_setup_modal(img, st)

        return img

    def _draw_top_bar(self, d: ImageDraw.ImageDraw, st: UiState, now: float) -> None:
        d.rectangle([0, 0, WIDTH, 23], fill=C_BAR)
        d.line([0, 23, WIDTH, 23], fill=C_BORDER)

        f_sm = self.fonts.get('mono_b', 10)
        x = 6
        y = 4

        # USB status pill (bright green when connected)
        usb_used = st.route in ('AUTO', 'USB', 'BOTH')
        if st.usb_connected and usb_used:
            w = _draw_pill(d, x, y, 'USB', f_sm, C_USB_BG, C_USB, C_USB, dot_color=C_USB)
        elif st.usb_connected:
            w = _draw_pill(d, x, y, 'USB', f_sm, C_CARD, C_SUB, C_BORDER, dot_color=C_USB)
        else:
            w = _draw_pill(d, x, y, 'USB', f_sm, C_CARD, C_MUTED, C_BORDER_SOFT, dot_color=C_MUTED)
        x += w + 5

        # BLE status pill (pulsing violet when pairing, bright cyan when connected)
        ble_used = st.route in ('BLE', 'BOTH') or (st.route == 'AUTO' and not st.usb_connected)
        pulse = (int(now * 2) % 2) == 0
        if st.ble_pairing:
            dot = C_PAIR if pulse else C_BG
            w = _draw_pill(d, x, y, 'PAIR', f_sm, C_PAIR_BG, C_PAIR, C_PAIR, dot_color=dot)
        elif st.ble_connected and ble_used:
            w = _draw_pill(d, x, y, 'BLE', f_sm, C_BLE_BG, C_BLE, C_BLE, dot_color=C_BLE)
        elif st.ble_connected:
            w = _draw_pill(d, x, y, 'BLE', f_sm, C_CARD, C_SUB, C_BORDER, dot_color=C_BLE)
        else:
            w = _draw_pill(d, x, y, 'BLE', f_sm, C_CARD, C_MUTED, C_BORDER_SOFT, dot_color=C_MUTED)
        x += w + 5

        # Only show route pill when explicitly locked away from default AUTO
        if st.route != 'AUTO':
            _draw_pill(d, x, y, st.route, self.fonts.get('mono', 9), C_CARD_INSET, C_SUB, C_BORDER_SOFT)

        # Right side: Battery % + Connected BLE Host badge (no redundant keymap badge)
        bat_txt = f'{st.battery_pct}%'
        bw, bh = _text_size(d, bat_txt, f_sm)
        bat_x = WIDTH - 6 - bw
        bat_col = C_USB if st.battery_pct > 25 else (C_AMBER if st.battery_pct > 12 else C_ERR)
        d.text((bat_x, y + (15 - bh) // 2 - 1), bat_txt, font=f_sm, fill=bat_col)

        bx = bat_x - 16
        by = y + 4
        d.rectangle([bx, by, bx + 11, by + 7], outline=C_SUB, width=1)
        d.rectangle([bx + 12, by + 2, bx + 13, by + 5], fill=C_SUB)
        fill_w = max(1, int(9 * st.battery_pct / 100))
        d.rectangle([bx + 1, by + 1, bx + 1 + fill_w, by + 6], fill=bat_col)

        # Connected BLE device name pill in top-right (replaces keymap pill)
        if st.ble_connected and st.ble_host:
            host_lbl = _truncate(st.ble_host, 13)
            hw, _ = _text_size(d, host_lbl, f_sm)
            pill_w = hw + 17
            hx = bx - 6 - pill_w
            if hx > x + 4:
                _draw_pill(d, hx, y, host_lbl, f_sm, C_BLE_BG, C_BLE, C_BLE, dot_color=C_BLE)

    def _draw_status_line(self, d: ImageDraw.ImageDraw, st: UiState, now: float) -> None:
        f = self.fonts.get('mono', 9)
        f_b = self.fonts.get('mono_b', 10)
        y = 27

        usb_active = st.usb_connected and st.route in ('AUTO', 'USB', 'BOTH')
        ble_active = st.ble_connected and (st.route in ('BLE', 'BOTH') or (st.route == 'AUTO' and not st.usb_connected))

        right_hint = ''
        right_col = C_MUTED

        if st.ble_pairing:
            dot = C_PAIR if (int(now * 2) % 2 == 0) else C_MUTED
            d.ellipse([7, y + 4, 12, y + 9], fill=dot)
            d.text((17, y), f'Pairing "{st.ble_name}"', font=f_b, fill=C_PAIR)
            if st.usb_connected:
                right_hint, right_col = 'USB Ready', C_USB
            elif st.usb_sw_host:
                right_hint, right_col = 'SW:OTG', C_MUTED
        elif usb_active and ble_active:
            d.ellipse([7, y + 4, 12, y + 9], fill=C_USB)
            d.text((17, y), 'USB + BLE Active', font=f_b, fill=C_TEXT)
        elif usb_active:
            d.ellipse([7, y + 4, 12, y + 9], fill=C_USB)
            d.text((17, y), 'USB Keyboard Connected', font=f_b, fill=C_USB)
        elif ble_active:
            d.ellipse([7, y + 4, 12, y + 9], fill=C_BLE)
            paired = [dv for dv in st.ble_devices if dv.get('paired')]
            if len(paired) > 1:
                cur_i = next((i + 1 for i, dv in enumerate(paired) if dv.get('connected')), 1)
                d.text((17, y), f'BLE Connected ({cur_i}/{len(paired)})', font=f_b, fill=C_BLE)
            else:
                d.text((17, y), 'BLE Connected', font=f_b, fill=C_BLE)
            if st.usb_sw_host:
                right_hint, right_col = 'SW:OTG', C_MUTED
        else:
            # Gentle non-intrusive hint matching physical chassis OTG <-> USB switch labels
            d.ellipse([7, y + 4, 12, y + 9], fill=C_AMBER)
            if 'ADB' in st.usb_error:
                d.text((17, y + 1), 'Turn off Settings->ADB for USB · FN+B', font=f, fill=C_AMBER)
            elif st.usb_sw_host:
                d.text((17, y + 1), 'Switch OTG->USB + C2  ·  FN+B Pair', font=f, fill=C_SUB)
            else:
                d.text((17, y + 1), 'Plug USB-C2 or press FN+B to pair BLE', font=f, fill=C_SUB)

        if right_hint:
            rw, _ = _text_size(d, right_hint, f)
            d.text((WIDTH - 7 - rw, y + 1), right_hint, font=f, fill=right_col)

    def _draw_split_main(self, d: ImageDraw.ImageDraw, st: UiState, now: float) -> None:
        # --- Left column: Vertical modifier keycaps (x=6..60, y=45..143) ---
        lx0, lx1 = 6, 60
        ly = 45
        mh = 22
        gap = 3
        f_mod = self.fonts.get('mono_b', 10)
        caps_on = bool(st.led_mask & 0x02)

        alt_bit = 0x88 if st.os_mode == 'MAC' else 0x44
        mods = [
            ('CTRL',  bool(st.mod_mask & 0x11), bool(st.pending_mod_mask & 0x11), C_AMBER, C_AMBER_BG),
            ('SHIFT', bool(st.mod_mask & 0x22), False,                            C_AMBER, C_AMBER_BG),
            ('⌘CMD' if st.os_mode == 'MAC' else 'ALT',
             bool(st.mod_mask & alt_bit), bool(st.pending_mod_mask & alt_bit),
             C_AMBER, C_AMBER_BG),
            ('CAPS',  caps_on, False, C_USB, C_USB_BG),
        ]

        for label, active, pending, fg_on, bg_on in mods:
            if active:
                bg, fg, border = bg_on, fg_on, fg_on
            elif pending:
                bg, fg, border = (40, 32, 18), fg_on, fg_on
            else:
                bg, fg, border = C_CARD, C_MUTED, C_BORDER_SOFT
            d.rounded_rectangle([lx0, ly, lx1, ly + mh], radius=4, fill=bg, outline=border)
            tw, th = _text_size(d, label, f_mod)
            d.text((lx0 + (lx1 - lx0 - tw) // 2, ly + (mh - th) // 2 - 1), label, font=f_mod, fill=fg)
            ly += mh + gap

        # --- Right column: Plain-text typing log card (x=66..314, y=45..143) ---
        rx0, ry0, rx1, ry1 = 66, 45, WIDTH - 6, 143
        d.rounded_rectangle([rx0, ry0, rx1, ry1], radius=6, fill=C_CARD_INSET, outline=C_BORDER)

        # Compact top prompt header inside the right card (16px high, preserving top rounded corners)
        hdr_y = ry0 + 16
        hdr_fill = C_ERR_BG if st.voice_state == 'recording' else (C_PAIR_BG if st.voice_state == 'transcribing' else C_CARD)
        d.rounded_rectangle([rx0 + 1, ry0 + 1, rx1 - 1, hdr_y + 5], radius=5, fill=hdr_fill)
        d.rectangle([rx0 + 1, hdr_y, rx1 - 1, hdr_y + 6], fill=C_CARD_INSET)
        d.line([rx0 + 1, hdr_y, rx1 - 1, hdr_y], fill=C_ERR if st.voice_state == 'recording' else C_BORDER_SOFT)

        f_hdr = self.fonts.get('mono', 9)
        f_hdr_b = self.fonts.get('mono_b', 9)

        any_active = (
            (st.usb_connected and st.route in ('AUTO', 'USB', 'BOTH'))
            or (st.ble_connected and st.route in ('AUTO', 'BLE', 'BOTH'))
        )
        v_badge = _voice_key_badge(st.voice_trigger)
        if st.voice_state == 'recording':
            rec_dot = C_ERR if (int(now * 3) % 2 == 0) else (120, 32, 40)
            d.ellipse([rx0 + 6, ry0 + 5, rx0 + 11, ry0 + 10], fill=rec_dot)
            d.text((rx0 + 15, ry0 + 3), f'REC {st.voice_elapsed:.1f}s', font=f_hdr_b, fill=C_ERR)
            rh = f'{v_badge}/RET Send · ESC'
            rw, _ = _text_size(d, rh, f_hdr)
            d.text((rx1 - 6 - rw, ry0 + 3), rh, font=f_hdr, fill=C_SUB)
        elif st.voice_state == 'transcribing':
            d.text((rx0 + 6, ry0 + 3), f'VOICE · Recognizing {st.voice_elapsed:.1f}s...', font=f_hdr_b, fill=C_PAIR)
            rh = 'ESC Cancel'
            rw, _ = _text_size(d, rh, f_hdr)
            d.text((rx1 - 6 - rw, ry0 + 3), rh, font=f_hdr, fill=C_MUTED)
        elif st.voice_state == 'typing':
            d.text((rx0 + 6, ry0 + 3), 'VOICE · Typing via HID...', font=f_hdr_b, fill=C_USB)
        elif any_active:
            d.text((rx0 + 6, ry0 + 3), 'READY · Type on keyboard', font=f_hdr, fill=C_SUB)
        elif st.ble_pairing:
            d.text((rx0 + 6, ry0 + 3), 'PAIRING · Select "Cardputer KB"', font=f_hdr, fill=C_PAIR)
        else:
            d.text((rx0 + 6, ry0 + 3), 'STANDBY · Waiting for host', font=f_hdr, fill=C_MUTED)

        # Live active keycap indicator tucked cleanly at top-right of the card header
        if st.voice_state == 'idle' and st.active_keys:
            combo = '+'.join(st.active_keys[:3])
            combo = _truncate(combo, 12)
            cw, _ = _text_size(d, combo, f_hdr_b)
            d.rounded_rectangle([rx1 - cw - 10, ry0 + 2, rx1 - 4, hdr_y - 2], radius=3, fill=C_AMBER_BG, outline=C_AMBER)
            d.text((rx1 - cw - 7, ry0 + 3), combo, font=f_hdr_b, fill=C_AMBER)

        # If actively recording, show live 18-bar audio VU meter right inside the card
        if st.voice_state == 'recording':
            bar_x0 = rx0 + 10
            bar_y0 = hdr_y + 12
            bar_h = 34
            n_bars = 18
            bw = 9
            bgap = 3
            lit = max(1, int(round(st.voice_level * n_bars)))
            for i in range(n_bars):
                bx = bar_x0 + i * (bw + bgap)
                if bx + bw > rx1 - 8:
                    break
                # Subtle organic contour across meter
                is_on = i < lit
                if is_on:
                    col = C_ERR if i >= 14 else (C_AMBER if i >= 10 else C_USB)
                else:
                    col = C_CARD
                # Slight wave height per bar when lit
                frac = 0.45 + 0.55 * (i / max(1, n_bars - 1)) if is_on else 0.35
                bh = max(6, int(bar_h * frac))
                by = bar_y0 + (bar_h - bh) // 2
                d.rounded_rectangle([bx, by, bx + bw, by + bh], radius=2, fill=col, outline=C_BORDER_SOFT if not is_on else None)
            hint = f'Speak clearly... tap {v_badge} or Enter to send'
            d.text((rx0 + 10, ry1 - 18), hint, font=self.fonts.get('mono', 9), fill=C_SUB)
            return

        # Multiline pure-text typing log (up to 5 lines x 32 cols, CJK auto-font)
        f_txt = self.fonts.get('mono', 11)
        f_cjk = self.fonts.get('cjk', 11)
        lines = _wrap_plain_text(st.tape, cols=32, max_lines=5)
        cursor = '_' if (int(now * 1.5) % 2 == 0) else ' '

        ty = hdr_y + 4
        line_h = 14
        if not st.tape:
            d.text((rx0 + 7, ty), cursor, font=f_txt, fill=C_SUB if any_active else C_MUTED)
        else:
            for idx, line in enumerate(lines):
                is_last = (idx == len(lines) - 1)
                col = C_TEXT if is_last else C_SUB
                text_out = (line + cursor) if is_last else line
                font_use = f_cjk if _has_cjk(line) else f_txt
                d.text((rx0 + 7, ty), text_out, font=font_use, fill=col)
                ty += line_h

    def _draw_footer(self, d: ImageDraw.ImageDraw, st: UiState, now: float) -> None:
        y0 = 148
        d.rectangle([0, y0, WIDTH, HEIGHT], fill=C_BAR)
        d.line([0, y0, WIDTH, y0], fill=C_BORDER)

        f = self.fonts.get('mono', 9)
        f_b = self.fonts.get('mono_b', 9)

        if st.lock_hold_progress > 0.0:
            lbl = f'Hold TAB to lock {st.lock_hold_rem:.1f}s'
            d.text((8, y0 + 5), lbl, font=f_b, fill=C_AMBER)
            bx0, by0, bx1, by1 = 166, y0 + 6, WIDTH - 8, y0 + 16
            d.rounded_rectangle([bx0, by0, bx1, by1], radius=3, fill=C_CARD, outline=C_BORDER)
            fill_w = max(2, int((bx1 - bx0 - 2) * min(1.0, st.lock_hold_progress)))
            d.rounded_rectangle([bx0 + 1, by0 + 1, bx0 + 1 + fill_w, by1 - 1], radius=2, fill=C_AMBER)
            return

        if st.toast and now < st.toast_until:
            t_font = self.fonts.get('cjk', 10) if _has_cjk(st.toast) else f_b
            d.text((8, y0 + 5), _truncate(st.toast, 42), font=t_font, fill=C_AMBER)
            return

        # Compact 4-shortcut footer: Mic + Pair + Next + Menu + ESC
        cx = 5
        rec_on = st.voice_state == 'recording'
        mic_bg = C_ERR_BG if rec_on else C_KEY_BG
        mic_fg = C_ERR if rec_on else C_AMBER
        mic_bd = C_ERR if rec_on else C_BORDER
        mic_lbl = 'Send' if rec_on else 'Mic'
        v_badge = _voice_key_badge(st.voice_trigger)
        w0 = _draw_pill(d, cx, y0 + 3, v_badge, f_b, mic_bg, mic_fg, mic_bd, pad_x=3, height=15, radius=3)
        cx += w0 + 3
        d.text((cx, y0 + 6), mic_lbl, font=f, fill=C_ERR if rec_on else C_SUB)
        cx += _text_size(d, mic_lbl, f)[0] + 6

        pair_bg = C_PAIR_BG if st.ble_pairing else C_KEY_BG
        pair_fg = C_PAIR if st.ble_pairing else C_BLE
        pair_bd = C_PAIR if st.ble_pairing else C_BORDER
        pair_lbl = 'Stop' if st.ble_pairing else 'Pair'
        w1 = _draw_pill(d, cx, y0 + 3, 'FN+B', f_b, pair_bg, pair_fg, pair_bd, pad_x=3, height=15, radius=3)
        cx += w1 + 3
        d.text((cx, y0 + 6), pair_lbl, font=f, fill=C_PAIR if st.ble_pairing else C_SUB)
        cx += _text_size(d, pair_lbl, f)[0] + 6

        w2 = _draw_pill(d, cx, y0 + 3, 'FN+J', f_b, C_KEY_BG, C_BLE, C_BORDER, pad_x=3, height=15, radius=3)
        cx += w2 + 3
        d.text((cx, y0 + 6), 'Next', font=f, fill=C_SUB)
        cx += _text_size(d, 'Next', f)[0] + 6

        w3 = _draw_pill(d, cx, y0 + 3, 'FN+H', f_b, C_KEY_BG, C_TEXT, C_BORDER, pad_x=3, height=15, radius=3)
        cx += w3 + 3
        d.text((cx, y0 + 6), 'Menu', font=f, fill=C_SUB)

        right = 'ESC 3s'
        rw, _ = _text_size(d, right, f)
        if cx + _text_size(d, 'Menu', f)[0] + 8 < WIDTH - 5 - rw:
            d.text((WIDTH - 5 - rw, y0 + 6), right, font=f, fill=C_MUTED)

    def _draw_lock_screen(self, d: ImageDraw.ImageDraw, st: UiState) -> None:
        # Clean centered lock card (keeps connection & battery visible on top bar)
        x0, y0, x1, y1 = 14, 34, WIDTH - 14, 142
        d.rounded_rectangle([x0, y0, x1, y1], radius=8, fill=C_CARD, outline=C_BORDER)

        # Crisp vector padlock icon on left-center
        cx, cy = x0 + 36, y0 + 42
        d.arc([cx - 10, cy - 22, cx + 10, cy - 2], start=180, end=0, fill=C_BLE, width=2)
        d.line([cx - 10, cy - 12, cx - 10, cy - 6], fill=C_BLE, width=2)
        d.line([cx + 10, cy - 12, cx + 10, cy - 6], fill=C_BLE, width=2)
        d.rounded_rectangle([cx - 14, cy - 7, cx + 14, cy + 16], radius=4, fill=C_BLE_BG, outline=C_BLE, width=2)
        d.ellipse([cx - 3, cy + 1, cx + 3, cy + 7], fill=C_BLE)
        d.line([cx, cy + 6, cx, cy + 11], fill=C_BLE, width=2)

        f_title = self.fonts.get('mono_b', 13)
        f_sub = self.fonts.get('mono', 10)
        f_sm = self.fonts.get('mono', 9)
        f_b = self.fonts.get('mono_b', 10)

        tx = x0 + 66
        d.text((tx, y0 + 16), 'SCREEN LOCKED', font=f_title, fill=C_TEXT)

        if st.usb_connected and st.ble_connected:
            link_txt, link_col = 'USB + BLE Active', C_USB
        elif st.usb_connected:
            link_txt, link_col = 'USB Connected (kept alive)', C_USB
        elif st.ble_connected:
            host = _truncate(st.ble_host or 'BLE Host', 16)
            link_txt, link_col = f'BLE · {host}', C_BLE
        else:
            link_txt, link_col = 'Keys blocked · Standby', C_SUB
        d.text((tx, y0 + 36), link_txt, font=f_sub, fill=link_col)

        if st.lock_hold_progress > 0.0:
            d.text((tx, y0 + 58), f'Unlocking... {st.lock_hold_rem:.1f}s', font=f_b, fill=C_USB)
            bx0, by0, bx1, by1 = tx, y0 + 76, x1 - 16, y0 + 86
            d.rounded_rectangle([bx0, by0, bx1, by1], radius=3, fill=C_CARD_INSET, outline=C_BORDER)
            fw = max(2, int((bx1 - bx0 - 2) * min(1.0, st.lock_hold_progress)))
            d.rounded_rectangle([bx0 + 1, by0 + 1, bx0 + 1 + fw, by1 - 1], radius=2, fill=C_USB)
        else:
            _draw_pill(d, tx, y0 + 58, 'ENTER', f_b, C_BLE_BG, C_BLE, C_BLE, pad_x=6, height=18, radius=4)
            d.text((tx + 52, y0 + 61), 'Press to unlock', font=f_b, fill=C_TEXT)
            d.text((tx, y0 + 82), 'or hold TAB 3s · auto-sleep', font=f_sm, fill=C_MUTED)

        # Quiet bottom strip
        y_f = 148
        d.rectangle([0, y_f, WIDTH, HEIGHT], fill=C_BAR)
        d.line([0, y_f, WIDTH, y_f], fill=C_BORDER)
        msg = 'All HID inputs paused while locked'
        mw, _ = _text_size(d, msg, f_sm)
        d.text(((WIDTH - mw) // 2, y_f + 5), msg, font=f_sm, fill=C_MUTED)

    def _draw_daemon_offline(self, d: ImageDraw.ImageDraw, st: UiState) -> None:
        x0, y0, x1, y1 = 10, 36, WIDTH - 10, 140
        d.rounded_rectangle([x0, y0, x1, y1], radius=7, fill=C_ERR_BG, outline=C_ERR)
        d.text((20, y0 + 12), 'HID Daemon Not Running', font=self.fonts.get('mono_b', 12), fill=C_ERR)
        d.text((20, y0 + 34), 'Run one-time setup via SSH:', font=self.fonts.get('mono', 10), fill=C_TEXT)
        d.text((20, y0 + 52), 'sudo ~/.local/share/cardputer-kbd', font=self.fonts.get('mono_b', 10), fill=C_AMBER)
        d.text((20, y0 + 66), '     /install.sh', font=self.fonts.get('mono_b', 10), fill=C_AMBER)
        if st.daemon_error:
            d.text((20, y0 + 84), _truncate(st.daemon_error, 40), font=self.fonts.get('mono', 9), fill=C_SUB)

    def _draw_main_menu(self, d: ImageDraw.ImageDraw, st: UiState) -> None:
        x0, y0, x1, y1 = 12, 5, WIDTH - 12, 165
        d.rounded_rectangle([x0, y0, x1, y1], radius=8, fill=(14, 19, 29), outline=C_BLE, width=1)

        f_hdr = self.fonts.get('mono_b', 10)
        f_row = self.fonts.get('mono', 10)
        f_val = self.fonts.get('mono_b', 10)

        d.text((x0 + 10, y0 + 5), 'KEYBOARD MENU', font=f_hdr, fill=C_BLE)
        esc_t = 'ESC Close'
        ew, _ = _text_size(d, esc_t, self.fonts.get('mono', 9))
        d.text((x1 - 10 - ew, y0 + 6), esc_t, font=self.fonts.get('mono', 9), fill=C_MUTED)
        d.line([x0 + 6, y0 + 19, x1 - 6, y0 + 19], fill=C_BORDER)

        pair_val = 'STOP PAIRING' if st.ble_pairing else 'Start (FN+B)'
        dev_count = len(st.ble_devices)
        os_val = f'AUTO ({st.os_mode})' if st.os_pref == 'AUTO' else ('⌘MAC (Alt->Cmd)' if st.os_pref == 'MAC' else 'PC (Alt->Alt)')
        vkey_val = _voice_key_label(st.voice_trigger)
        voice_val = 'Auto-Space' if st.voice_auto_space else 'Manual Pick'
        setup_val = 'Web QR >' if st.voice_has_key else 'Set Key! >'

        rows = [
            ('Route', st.route),
            ('BLE Pair', pair_val),
            ('BLE Devices', f'{dev_count} paired >'),
            ('Alt Key', os_val),
            ('Voice Key', vkey_val),
            ('Voice Pinyin', voice_val),
            ('Voice Setup', setup_val),
            ('Exit App', 'Return Home'),
        ]

        ry = y0 + 22
        rh = 16
        for idx, (label, val) in enumerate(rows):
            sel = (idx == st.menu_index)
            if sel:
                d.rounded_rectangle([x0 + 6, ry, x1 - 6, ry + rh - 1], radius=4, fill=C_SEL_BG, outline=C_SEL_BORDER)
            fg_l = C_TEXT if sel else C_SUB
            fg_v = (
                C_AMBER if (sel and idx in (0, 3, 4, 5))
                else (C_PAIR if (idx == 1 and st.ble_pairing)
                      else (C_ERR if idx == 7
                            else (C_AMBER if (idx == 6 and not st.voice_has_key)
                                  else (C_BLE if idx == 6 else C_TEXT))))
            )
            d.text((x0 + 12, ry + 1), label, font=f_row, fill=fg_l)
            vw, _ = _text_size(d, val, f_val)
            d.text((x1 - 12 - vw, ry + 1), val, font=f_val, fill=fg_v)
            ry += rh + 1

    def _draw_ble_devices_menu(self, d: ImageDraw.ImageDraw, st: UiState) -> None:
        x0, y0, x1, y1 = 12, 10, WIDTH - 12, 160
        d.rounded_rectangle([x0, y0, x1, y1], radius=8, fill=(14, 19, 29), outline=C_BLE, width=1)

        f_hdr = self.fonts.get('mono_b', 10)
        f_row = self.fonts.get('mono', 10)
        f_sm = self.fonts.get('mono', 9)

        d.text((x0 + 10, y0 + 7), 'BLE PAIRED DEVICES', font=f_hdr, fill=C_BLE)
        d.line([x0 + 6, y0 + 22, x1 - 6, y0 + 22], fill=C_BORDER)

        devs = st.ble_devices
        if not devs:
            d.text((x0 + 16, y0 + 52), 'No paired devices yet.', font=f_row, fill=C_SUB)
            d.text((x0 + 16, y0 + 70), 'Press FN+B to start pairing.', font=f_sm, fill=C_MUTED)
        else:
            ry = y0 + 28
            rh = 22
            max_vis = 4
            start = max(0, min(st.ble_menu_index - max_vis + 1, len(devs) - max_vis))
            for i in range(start, min(len(devs), start + max_vis)):
                dev = devs[i]
                sel = (i == st.ble_menu_index)
                if sel:
                    d.rounded_rectangle([x0 + 6, ry, x1 - 6, ry + rh - 1], radius=4, fill=C_SEL_BG, outline=C_SEL_BORDER)
                dot = C_BLE if dev.get('connected') else C_MUTED
                d.ellipse([x0 + 12, ry + 8, x0 + 17, ry + 13], fill=dot)
                name = _truncate(dev.get('name') or dev.get('address', '?'), 20)
                d.text((x0 + 22, ry + 5), name, font=f_row, fill=C_TEXT if sel else C_SUB)
                tag = 'CONN' if dev.get('connected') else 'IDLE'
                tw, _ = _text_size(d, tag, f_sm)
                d.text((x1 - 12 - tw, ry + 6), tag, font=f_sm, fill=C_BLE if dev.get('connected') else C_MUTED)
                ry += rh + 2

        d.line([x0 + 6, y1 - 20, x1 - 6, y1 - 20], fill=C_BORDER_SOFT)
        d.text((x0 + 10, y1 - 15), 'RET:Conn/Disc  D:Forget  ESC:Back', font=f_sm, fill=C_MUTED)

    def _draw_voice_setup_modal(self, img: Image.Image, st: UiState) -> None:
        d = ImageDraw.Draw(img)
        x0, y0, x1, y1 = 8, 6, WIDTH - 8, 164
        d.rounded_rectangle([x0, y0, x1, y1], radius=8, fill=(14, 19, 29), outline=C_BLE, width=1)

        f_hdr = self.fonts.get('mono_b', 10)
        f_txt = self.fonts.get('mono', 9)
        f_b = self.fonts.get('mono_b', 9)

        d.text((x0 + 10, y0 + 6), 'VOICE WEB SETUP', font=f_hdr, fill=C_BLE)
        esc_t = 'ESC Close'
        ew, _ = _text_size(d, esc_t, f_txt)
        d.text((x1 - 10 - ew, y0 + 7), esc_t, font=f_txt, fill=C_MUTED)
        d.line([x0 + 6, y0 + 21, x1 - 6, y0 + 21], fill=C_BORDER)

        if st.voice_setup_url:
            if self._qr_cache_url != st.voice_setup_url or self._qr_cache_img is None:
                try:
                    self._qr_cache_img = render_qr_image(st.voice_setup_url, box_size=124, quiet=3)
                    self._qr_cache_url = st.voice_setup_url
                except Exception:
                    self._qr_cache_img = None
            if self._qr_cache_img is not None:
                img.paste(self._qr_cache_img, (x0 + 10, y0 + 27))

            rx = x0 + 142
            d.text((rx, y0 + 28), '1. Same WiFi on phone', font=f_txt, fill=C_SUB)
            d.text((rx, y0 + 42), '2. Scan QR or visit:', font=f_txt, fill=C_SUB)

            # URL box (wrap cleanly if longer than 23 chars)
            url_clean = st.voice_setup_url.replace('http://', '')
            d.rounded_rectangle([rx, y0 + 58, x1 - 10, y0 + 86], radius=4, fill=C_CARD_INSET, outline=C_BORDER)
            d.text((rx + 5, y0 + 62), 'http://', font=f_txt, fill=C_MUTED)
            d.text((rx + 5, y0 + 73), _truncate(url_clean, 22), font=f_b, fill=C_AMBER)

            if st.voice_setup_saved:
                d.rounded_rectangle([rx, y0 + 94, x1 - 10, y0 + 114], radius=4, fill=C_USB_BG, outline=C_USB)
                d.text((rx + 6, y0 + 99), 'Saved! Press ESC', font=f_b, fill=C_USB)
            else:
                d.ellipse([rx + 2, y0 + 101, rx + 7, y0 + 106], fill=C_USB)
                d.text((rx + 12, y0 + 98), 'Web server active', font=f_txt, fill=C_USB)
                d.text((rx, y0 + 114), 'Free ASR: SiliconFlow', font=f_txt, fill=C_SUB)

            d.text((rx, y0 + 137), 'ESC stops web server', font=f_txt, fill=C_MUTED)
        else:
            d.text((x0 + 16, y0 + 46), 'WiFi not connected', font=self.fonts.get('mono_b', 11), fill=C_ERR)
            d.text((x0 + 16, y0 + 68), 'Connect CardputerZero to WiFi', font=f_txt, fill=C_SUB)
            d.text((x0 + 16, y0 + 84), 'first, then reopen Voice Setup.', font=f_txt, fill=C_SUB)
            if st.voice_setup_error:
                d.text((x0 + 16, y0 + 106), _truncate(st.voice_setup_error, 38), font=f_txt, fill=C_MUTED)
            d.text((x0 + 16, y0 + 136), 'Press ESC to go back', font=f_txt, fill=C_MUTED)
