"""CardputerZero native-style Hold-TAB-3s screen lock & LCD backlight controller.

Matches CardputerZero APPLaunch's built-in lock gesture:
  - Hold bare TAB for 3.0s -> lock keyboard & turn off LCD backlight (USB/BLE stays connected).
  - Short tap TAB (<0.40s) -> normal TAB key tap (or Voice trigger if Voice Key == TAB).
  - Modifier + TAB (Alt+Tab, Shift+Tab, Ctrl+Tab) -> immediate passthrough with zero delay.
  - While locked: all keys blocked from reaching host; press TAB to wake lock screen for 4s,
    then press ENTER (or keep holding TAB 3s) to unlock.
"""

from pathlib import Path
from typing import List, Optional, Tuple

EV_KEY_TAB = 15
EV_KEY_ENTER = 28

BACKLIGHT_DIR = Path('/sys/class/backlight/backlight')
BRIGHTNESS_PATH = BACKLIGHT_DIR / 'brightness'
MAX_BRIGHTNESS_PATH = BACKLIGHT_DIR / 'max_brightness'


class BacklightController:
    """Safe reader/writer for CardputerZero's /sys/class/backlight/backlight."""

    def __init__(self, default_brightness: int = 80):
        self.default_brightness = default_brightness
        self.max_brightness = self._read_int(MAX_BRIGHTNESS_PATH, 100)
        cur = self._read_int(BRIGHTNESS_PATH, default_brightness)
        self.saved_brightness = cur if cur > 0 else min(default_brightness, self.max_brightness)
        self.is_off = False

    @staticmethod
    def _read_int(path: Path, fallback: int) -> int:
        try:
            return int(path.read_text().strip())
        except (OSError, ValueError):
            return fallback

    def _write(self, val: int) -> bool:
        clamped = max(0, min(self.max_brightness, int(val)))
        try:
            BRIGHTNESS_PATH.write_text(f'{clamped}\n')
            return True
        except OSError:
            return False

    def sleep_screen(self) -> None:
        cur = self._read_int(BRIGHTNESS_PATH, 0)
        if cur > 0:
            self.saved_brightness = cur
        self._write(0)
        self.is_off = True

    def wake_screen(self) -> None:
        target = self.saved_brightness if self.saved_brightness > 0 else self.default_brightness
        self._write(target)
        self.is_off = False

    def restore_if_off(self) -> None:
        if self.is_off:
            self.wake_screen()


class ScreenLockController:
    """Deterministic, unit-testable Hold-TAB-3s screen lock state machine."""

    def __init__(
        self,
        hold_sec: float = 3.0,
        tap_max_sec: float = 0.40,
        peek_sec: float = 4.0,
    ):
        self.hold_sec = hold_sec
        self.tap_max_sec = tap_max_sec
        self.peek_sec = peek_sec

        self.locked: bool = False
        self.screen_awake: bool = True
        self.peek_until: float = 0.0

        # Unlocked Hold-TAB tracking
        self._tab_down_ts: Optional[float] = None
        self._swallow_tab_up: bool = False
        self._swallow_enter_up: bool = False

        # Locked Hold-TAB alternative unlock tracking
        self._locked_tab_down_ts: Optional[float] = None

    @property
    def is_holding_tab(self) -> bool:
        return (not self.locked and self._tab_down_ts is not None) or (
            self.locked and self._locked_tab_down_ts is not None
        )

    def lock_progress(self, now: float) -> Tuple[float, float]:
        """Returns (progress 0..1, remaining_sec) when holding TAB past tap_max_sec, else (0, 0)."""
        ts = self._locked_tab_down_ts if self.locked else self._tab_down_ts
        if ts is None:
            return 0.0, 0.0
        elapsed = max(0.0, now - ts)
        if elapsed < self.tap_max_sec:
            return 0.0, 0.0
        span = max(0.1, self.hold_sec - self.tap_max_sec)
        prog = min(1.0, (elapsed - self.tap_max_sec) / span)
        rem = max(0.0, self.hold_sec - elapsed)
        return prog, rem

    def cancel_hold(self) -> None:
        self._tab_down_ts = None

    def process_event(
        self,
        code: int,
        val: int,
        now: float,
        active_mod_mask: int,
        ignored_codes: frozenset = frozenset(),
        can_start_hold: bool = True,
    ) -> dict:
        """Process a raw evdev key event.

        Returns an action dict:
          - 'handled': bool (True if event was consumed by lock controller)
          - 'forward': list[(code, val)] (extra raw events to send to HID pipeline)
          - 'emit_tab_tap': bool (emit a clean bare TAB press+release or TAB voice trigger)
          - 'became_locked': bool (transitioned to locked -> turn off backlight & release HID)
          - 'became_unlocked': bool (transitioned to unlocked -> wake backlight)
          - 'wake_screen': bool (woke lock screen backlight for peek)
          - 'sleep_screen': bool (put lock screen backlight back to sleep)
        """
        res = {
            'handled': False,
            'forward': [],
            'emit_tab_tap': False,
            'became_locked': False,
            'became_unlocked': False,
            'wake_screen': False,
            'sleep_screen': False,
        }

        # --- LOCKED STATE: block everything from reaching host ---
        if self.locked:
            res['handled'] = True
            if code == EV_KEY_TAB:
                if val == 0:
                    if self._swallow_tab_up:
                        self._swallow_tab_up = False
                    self._locked_tab_down_ts = None
                    return res
                if val == 2:
                    return res
                if val == 1:
                    self._swallow_tab_up = False
                    self._locked_tab_down_ts = now
                    self.peek_until = now + self.peek_sec
                    if not self.screen_awake:
                        self.screen_awake = True
                        res['wake_screen'] = True
                    return res

            if code == EV_KEY_ENTER and val == 1 and self.screen_awake:
                self.locked = False
                self.screen_awake = True
                self.peek_until = 0.0
                self._locked_tab_down_ts = None
                self._swallow_enter_up = True
                res['became_unlocked'] = True
                return res

            return res

        # --- UNLOCKED STATE ---
        # Swallow stray ENTER/TAB release right after unlocking
        if code == EV_KEY_ENTER and self._swallow_enter_up:
            if val == 0:
                self._swallow_enter_up = False
                res['handled'] = True
                return res
            if val == 2:
                res['handled'] = True
                return res
            self._swallow_enter_up = False

        if code == EV_KEY_TAB and self._swallow_tab_up:
            if val == 0:
                self._swallow_tab_up = False
                res['handled'] = True
                return res
            if val == 2:
                res['handled'] = True
                return res
            self._swallow_tab_up = False

        # Currently holding bare TAB
        if self._tab_down_ts is not None:
            if code == EV_KEY_TAB:
                res['handled'] = True
                if val == 2:
                    return res
                if val == 0:
                    elapsed = now - self._tab_down_ts
                    self._tab_down_ts = None
                    if elapsed < self.tap_max_sec:
                        res['emit_tab_tap'] = True
                    return res
                return res

            if code in ignored_codes:
                return res

            if val == 1:
                # Another key pressed while holding TAB -> cancel lock hold & commit TAB down first
                self._tab_down_ts = None
                res['forward'] = [(EV_KEY_TAB, 1)]
                return res

            return res

        # Fresh bare TAB press -> enter hold check
        if code == EV_KEY_TAB and val == 1 and active_mod_mask == 0 and can_start_hold:
            self._tab_down_ts = now
            res['handled'] = True
            return res

        return res

    def poll(self, now: float) -> dict:
        """Poll time-based transitions (3s lock threshold, 3s unlock threshold, 4s peek sleep)."""
        res = {
            'became_locked': False,
            'became_unlocked': False,
            'sleep_screen': False,
        }

        if not self.locked:
            if self._tab_down_ts is not None and (now - self._tab_down_ts) >= self.hold_sec:
                self._tab_down_ts = None
                self.locked = True
                self.screen_awake = False
                self.peek_until = 0.0
                self._swallow_tab_up = True
                self._locked_tab_down_ts = None
                res['became_locked'] = True
            return res

        # Locked state timers
        if self._locked_tab_down_ts is not None and (now - self._locked_tab_down_ts) >= self.hold_sec:
            self._locked_tab_down_ts = None
            self.locked = False
            self.screen_awake = True
            self.peek_until = 0.0
            self._swallow_tab_up = True
            res['became_unlocked'] = True
            return res

        if self.screen_awake and self._locked_tab_down_ts is None and now >= self.peek_until:
            self.screen_awake = False
            res['sleep_screen'] = True

        return res
