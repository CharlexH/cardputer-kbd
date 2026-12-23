"""Onboard ES8389 microphone recorder + SiliconFlow / OpenAI-compatible Cloud ASR client.

Captures stereo 16kHz PCM from PipeWire (pw-record) and extracts the Left channel
where CardputerZero's MEMS microphone is physically wired, computes live audio VU
levels for the UI, applies gentle auto-gain normalization, and uploads WAV via
standard library HTTPS multipart/form-data (zero extra dependencies).
"""

import io
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import threading
import time
from typing import Optional
import urllib.error
import urllib.request
import uuid
import wave

VOICE_CONFIG_PATH = Path.home() / '.config' / 'cardputer-kbd' / 'voice.json'

VOICE_TRIGGERS = ('ctrl', 'alt', 'tab', 'fn_p')
VOICE_TRIGGER_LABELS = {
    'ctrl': 'Tap CTRL',
    'alt': 'Tap ALT',
    'tab': 'TAB',
    'fn_p': 'FN+P',
}
VOICE_TRIGGER_BADGES = {
    'ctrl': 'CTRL',
    'alt': 'ALT',
    'tab': 'TAB',
    'fn_p': 'FN+P',
}
VOICE_TRIGGER_CODES = {
    'ctrl': 29,   # EV_KEY_LEFTCTRL
    'alt': 56,    # EV_KEY_LEFTALT
    'tab': 15,    # EV_KEY_TAB
    'fn_p': 88,   # EV_KEY_VOICE (FN + P = KEY_F12)
}
MOD_TAP_TRIGGERS = frozenset({'ctrl', 'alt'})

DEFAULT_VOICE_CONFIG = {
    'api_url': 'https://api.siliconflow.cn/v1/audio/transcriptions',
    'model': 'FunAudioLLM/SenseVoiceSmall',
    'api_key': '',
    'language': '',
    'trigger_key': 'ctrl',
    'auto_space': True,
    'strip_trailing_punct': True,
    'max_seconds': 25,
}


class VoiceTriggerController:
    """Zero-conflict voice hotkey controller with Mod-Tap support.

    In 'ctrl' / 'alt' modes, pressing the modifier alone buffers it until either:
      - Released within tap_max_sec with no other key pressed -> triggers voice (zero HID leak)
      - Another key is pressed down (chord like Ctrl+C / Alt+Tab) -> commits modifier before that key
      - Held >= tap_max_sec -> commits modifier down as a normal modifier hold
    In 'tab' mode, bare TAB triggers voice while modifier+TAB (Alt+Tab / Shift+Tab) passes through.
    In 'fn_p' mode, FN+P triggers voice and all single keys pass straight through.
    """

    def __init__(self, mode: str = 'ctrl', tap_max_sec: float = 0.24):
        self.mode = mode if mode in VOICE_TRIGGERS else 'ctrl'
        self.tap_max_sec = tap_max_sec
        self.pending_code: Optional[int] = None
        self.pending_down_ts: float = 0.0
        self._swallow_up: set = set()

    def set_mode(self, mode: str) -> None:
        if mode in VOICE_TRIGGERS:
            self.mode = mode
        self.pending_code = None

    @property
    def has_pending(self) -> bool:
        return self.pending_code is not None

    def clear_pending(self) -> None:
        self.pending_code = None

    def swallow_release(self, code: int) -> None:
        self._swallow_up.add(code)

    def is_stop_key(self, code: int) -> bool:
        return code in (VOICE_TRIGGER_CODES[self.mode], 28, 57)  # trigger / Enter / Space

    def poll_timeout(self, now: float) -> list:
        """If a Mod-Tap key has been held >= tap_max_sec, commit it as a real modifier down."""
        if self.pending_code is not None and (now - self.pending_down_ts) >= self.tap_max_sec:
            p_code = self.pending_code
            self.pending_code = None
            return [(p_code, 1)]
        return []

    def process_idle_event(
        self,
        code: int,
        val: int,
        now: float,
        active_mod_mask: int,
        ignored_codes: frozenset = frozenset(),
    ):
        """Process an evdev key event while voice_state == 'idle'.

        Returns (events_to_forward: list[tuple[int, int]], start_voice: bool).
        """
        if code in self._swallow_up:
            if val == 0:
                self._swallow_up.discard(code)
                return [], False
            if val == 2:
                return [], False
            self._swallow_up.discard(code)

        trig_code = VOICE_TRIGGER_CODES[self.mode]

        if self.mode in MOD_TAP_TRIGGERS:
            if self.pending_code is not None:
                if code == self.pending_code:
                    if val == 2:
                        return [], False
                    if val == 0:
                        elapsed = now - self.pending_down_ts
                        p_code = self.pending_code
                        self.pending_code = None
                        if elapsed < self.tap_max_sec:
                            return [], True
                        return [(p_code, 1), (p_code, 0)], False
                    if val == 1:
                        self.pending_down_ts = now
                        return [], False
                if code in ignored_codes:
                    return [(code, val)], False
                if val == 1:
                    # Chord detected (e.g. Ctrl+C, Alt+Tab): commit modifier first!
                    p_code = self.pending_code
                    self.pending_code = None
                    return [(p_code, 1), (code, 1)], False
                # Key-up / repeat from a previously rolled-over key passes through without cancelling tap
                return [(code, val)], False

            if code == trig_code and val == 1:
                if active_mod_mask != 0:
                    # Multi-modifier chord already active (e.g. Shift+Ctrl) -> pass straight through
                    return [(code, val)], False
                self.pending_code = trig_code
                self.pending_down_ts = now
                return [], False

            return [(code, val)], False

        if self.mode == 'tab':
            if code == trig_code:
                if val == 1 and active_mod_mask == 0:
                    self._swallow_up.add(code)
                    return [], True
                if val == 2 and code in self._swallow_up:
                    return [], False
            return [(code, val)], False

        # 'fn_p' combo mode
        if code == trig_code:
            if val == 1:
                self._swallow_up.add(code)
                return [], True
            return [], False
        return [(code, val)], False


def load_voice_config() -> dict:
    cfg = dict(DEFAULT_VOICE_CONFIG)
    if not VOICE_CONFIG_PATH.exists():
        save_voice_config(cfg)
        return cfg
    try:
        loaded = json.loads(VOICE_CONFIG_PATH.read_text(encoding='utf-8'))
        if isinstance(loaded, dict):
            cfg.update(loaded)
    except (OSError, json.JSONDecodeError):
        pass
    return cfg


def save_voice_config(cfg: dict) -> None:
    try:
        VOICE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        VOICE_CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.chmod(VOICE_CONFIG_PATH, 0o600)
    except OSError:
        pass


def pcm_mono_to_wav(mono_samples: list, sample_rate: int = 16000) -> bytes:
    """Normalize quiet onboard MEMS mic audio gently and pack as 16kHz mono WAV."""
    if not mono_samples:
        return b''

    # Remove DC offset
    mean = sum(mono_samples) / len(mono_samples)
    centered = [x - mean for x in mono_samples]

    peak = max((abs(x) for x in centered), default=0.0)
    # Gentle auto-gain boost if mic capture is quiet (cap at 24x to avoid amplifying pure silence)
    gain = 1.0
    if 25.0 < peak < 20000.0:
        gain = min(24.0, 22000.0 / peak)

    out_ints = [max(-32767, min(32767, int(x * gain))) for x in centered]
    pcm_bytes = struct.pack(f'<{len(out_ints)}h', *out_ints)

    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class VoiceRecorder:
    """Non-blocking PipeWire/ALSA recorder extracting ES8389 Left MEMS channel."""

    def __init__(self, sample_rate: int = 16000, max_seconds: int = 25):
        self.sample_rate = sample_rate
        self.max_seconds = max(3, min(60, int(max_seconds)))
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()
        self._samples: list = []
        self.level: float = 0.0
        self.started_at: float = 0.0
        self.recording: bool = False
        self.error: str = ''

    def start(self) -> bool:
        if self.recording:
            return True
        self.error = ''
        self._samples = []
        self.level = 0.0
        self._stop_evt.clear()

        env = os.environ.copy()
        env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')

        # Prefer PipeWire so we never conflict with APPLaunch's active ES8389 stream
        cmd = [
            '/usr/bin/pw-record',
            '--format', 's16',
            '--rate', str(self.sample_rate),
            '--channels', '2',
            '-',
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
            )
        except OSError as exc:
            self.error = f'Mic start failed: {exc}'
            return False

        self.started_at = time.monotonic()
        self.recording = True
        self._thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._thread.start()
        return True

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self.recording = False
            return

        # Skip the 44-byte WAV header that pw-record writes to stdout
        skipped = 0
        while skipped < 44 and not self._stop_evt.is_set():
            hdr = proc.stdout.read(44 - skipped)
            if not hdr:
                break
            skipped += len(hdr)

        max_samples = self.sample_rate * self.max_seconds
        chunk_bytes = 2048  # 512 stereo frames = 32 ms
        remainder = b''

        while not self._stop_evt.is_set():
            data = proc.stdout.read(chunk_bytes)
            if not data:
                break
            data = remainder + data
            usable = (len(data) // 4) * 4
            remainder = data[usable:]
            if usable == 0:
                continue
            stereo = struct.unpack(f'<{usable // 2}h', data[:usable])
            # ES8389 onboard MEMS mic is wired to the Left channel (index 0, 2, 4, ...)
            left = stereo[0::2]
            if left:
                rms = math.sqrt(sum(x * x for x in left) / len(left))
                # Responsive VU curve tuned for ES8389 onboard MEMS mic
                lvl = min(1.0, max(0.0, math.sqrt(max(0.0, rms - 6.0) / 420.0)))
                self.level = self.level * 0.4 + lvl * 0.6
                with self._lock:
                    self._samples.extend(left)
                    if len(self._samples) >= max_samples:
                        self._stop_evt.set()
                        break

        self.recording = False

    def elapsed(self) -> float:
        if not self.started_at:
            return 0.0
        return max(0.0, time.monotonic() - self.started_at)

    def stop(self) -> bytes:
        """Stop recording and return normalized 16kHz mono WAV bytes."""
        self._stop_evt.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._thread is not None:
            self._thread.join(timeout=1.2)
            self._thread = None
        self.recording = False
        self.level = 0.0

        with self._lock:
            samples = list(self._samples)
            self._samples = []

        # Require at least ~0.25s of audio
        if len(samples) < int(self.sample_rate * 0.25):
            return b''
        return pcm_mono_to_wav(samples, sample_rate=self.sample_rate)

    def cancel(self) -> None:
        self._stop_evt.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._thread is not None:
            self._thread.join(timeout=0.8)
            self._thread = None
        self.recording = False
        self.level = 0.0
        with self._lock:
            self._samples = []


def transcribe_wav(wav_bytes: bytes, cfg: dict, timeout: float = 30.0) -> str:
    """Upload WAV audio to SiliconFlow / Groq / OpenAI-compatible ASR endpoint."""
    api_key = str(cfg.get('api_key', '')).strip()
    if not api_key:
        raise RuntimeError('No ASR API key in ~/.config/cardputer-kbd/voice.json')

    url = str(cfg.get('api_url', DEFAULT_VOICE_CONFIG['api_url'])).strip()
    model = str(cfg.get('model', DEFAULT_VOICE_CONFIG['model'])).strip()
    language = str(cfg.get('language', '')).strip()

    boundary = '----CardputerKbd' + uuid.uuid4().hex
    parts = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f'{value}\r\n'.encode('utf-8')
        )

    add_field('model', model)
    if language:
        add_field('language', language)

    parts.append(
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="file"; filename="voice.wav"\r\n'
        f'Content-Type: audio/wav\r\n\r\n'.encode('utf-8')
    )
    parts.append(wav_bytes)
    parts.append(f'\r\n--{boundary}--\r\n'.encode('utf-8'))

    body = b''.join(parts)
    req = urllib.request.Request(
        url,
        data=body,
        method='POST',
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Accept': 'application/json',
            'User-Agent': 'CardputerZero-HID-Keyboard/1.0',
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            detail = exc.read().decode('utf-8', errors='replace')[:120]
        except Exception:
            pass
        if exc.code == 401:
            raise RuntimeError('ASR Key invalid (HTTP 401)') from exc
        raise RuntimeError(f'ASR HTTP {exc.code}: {detail}') from exc
    except TimeoutError as exc:
        raise RuntimeError('ASR timeout (slow network/API)') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f'Network error: {exc.reason}') from exc
    except OSError as exc:
        raise RuntimeError(f'Network error: {exc}') from exc

    try:
        data = json.loads(raw)
        if isinstance(data, dict) and 'text' in data:
            return str(data['text'])
        return raw.strip()
    except json.JSONDecodeError:
        return raw.strip()
