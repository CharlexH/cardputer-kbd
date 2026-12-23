"""On-demand local web configuration server for CardputerZero HID Keyboard voice settings.

Runs ONLY while the user opens 'FN+H -> Voice Setup (Web)' on CardputerZero, allowing
zero-SSH phone setup via QR code (SiliconFlow free SenseVoiceSmall recommended, or any
OpenAI-compatible ASR endpoint). Stops immediately when the modal closes.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import socket
import struct
import threading
import time
from typing import Callable, Optional
import wave

from voice import (
    DEFAULT_VOICE_CONFIG,
    VOICE_TRIGGERS,
    load_voice_config,
    save_voice_config,
    transcribe_wav,
)


def detect_lan_ip() -> str:
    """Detect local LAN IPv4 address without sending network traffic."""
    for target in (('223.5.5.5', 80), ('8.8.8.8', 80), ('1.1.1.1', 80)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.3)
            s.connect(target)
            ip = s.getsockname()[0]
            if ip and not ip.startswith('127.'):
                return ip
        except OSError:
            pass
        finally:
            s.close()
    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith('127.'):
                return ip
    except OSError:
        pass
    return ''


def _mask_key(key: str) -> str:
    k = key.strip()
    if not k:
        return ''
    if len(k) <= 8:
        return '•' * len(k)
    return f'{k[:4]}••••{k[-4:]}'


def _make_probe_wav() -> bytes:
    """Tiny 0.35s 440Hz mono 16kHz WAV used to verify ASR endpoint connectivity & key."""
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        samples = [int(4000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(5600)]
        wf.writeframes(struct.pack(f'<{len(samples)}h', *samples))
    return buf.getvalue()


SETUP_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>Pocket Keyboard · 语音配置</title>
<style>
  :root {
    --bg: #0b0e14; --card: #121824; --inset: #0e131d; --border: #263147;
    --text: #f1f5f9; --sub: #94a3b8; --cyan: #38bdf8; --green: #22c55e;
    --amber: #f59e0b; --red: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 16px; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", sans-serif;
    line-height: 1.5;
  }
  .wrap { max-width: 520px; margin: 0 auto; }
  .hdr { display: flex; align-items: center; justify-content: space-between; margin-bottom: 14px; }
  .hdr h1 { font-size: 19px; margin: 0; letter-spacing: -0.01em; }
  .badge { font-size: 12px; padding: 3px 9px; border-radius: 999px; border: 1px solid var(--border); color: var(--cyan); background: #0e2c3e; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 15px; margin-bottom: 12px;
  }
  .tip {
    background: rgba(56,189,248,0.08); border: 1px solid rgba(56,189,248,0.28);
    border-radius: 10px; padding: 12px; font-size: 13px; color: var(--sub);
  }
  .tip strong { color: var(--text); }
  .tip a { color: var(--cyan); text-decoration: none; font-weight: 600; }
  .presets { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }
  .preset {
    background: var(--inset); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 9px 10px; font-size: 13px; font-weight: 600;
    cursor: pointer; text-align: left;
  }
  .preset small { display: block; font-weight: 400; font-size: 11px; color: var(--sub); margin-top: 2px; }
  .preset.rec { border-color: rgba(34,197,94,0.6); background: rgba(34,197,94,0.10); }
  label { display: block; font-size: 13px; color: var(--sub); margin: 12px 0 5px; font-weight: 500; }
  input[type=text], input[type=password], input[type=number], select {
    width: 100%; padding: 10px 11px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--inset); color: var(--text); font-size: 14px; outline: none;
  }
  input:focus, select:focus { border-color: var(--cyan); }
  .row-toggle {
    display: flex; align-items: center; justify-content: space-between;
    padding: 9px 0; border-bottom: 1px solid rgba(38,49,71,0.55);
  }
  .row-toggle:last-child { border-bottom: none; }
  .row-toggle span { font-size: 14px; }
  .row-toggle small { display: block; font-size: 12px; color: var(--sub); }
  input[type=checkbox] { width: 20px; height: 20px; accent-color: var(--cyan); }
  .actions { display: grid; grid-template-columns: 1fr 1.3fr; gap: 10px; margin-top: 14px; }
  button.btn {
    border: none; border-radius: 10px; padding: 12px 14px; font-size: 15px; font-weight: 600;
    cursor: pointer;
  }
  .btn-test { background: #1e293b; color: var(--text); border: 1px solid var(--border); }
  .btn-save { background: var(--cyan); color: #06131f; }
  .btn-clear { background: transparent; color: var(--red); border: 1px solid rgba(239,68,68,0.4); font-size: 12px; padding: 6px 10px; border-radius: 7px; margin-top: 8px; cursor: pointer; }
  #msg {
    margin-top: 12px; padding: 10px 12px; border-radius: 9px; font-size: 13px;
    display: none; word-break: break-word;
  }
  #msg.ok { display: block; background: rgba(34,197,94,0.14); border: 1px solid var(--green); color: #86efac; }
  #msg.err { display: block; background: rgba(239,68,68,0.14); border: 1px solid var(--red); color: #fca5a5; }
  #msg.info { display: block; background: rgba(56,189,248,0.12); border: 1px solid var(--cyan); color: #bae6fd; }
  .key-state { font-size: 12px; color: var(--green); margin-top: 4px; }
  .foot { text-align: center; font-size: 12px; color: var(--sub); margin-top: 14px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="hdr">
    <h1>CardputerZero 语音配置</h1>
    <span class="badge">纯 HID 零客户端</span>
  </div>

  <div class="card tip">
    <strong>推荐免费语音接口：硅基流动 SiliconFlow</strong><br>
    内置模型 <code>FunAudioLLM/SenseVoiceSmall</code> 免费开放，中英文混合识别准确率高。<br>
    1. 前往 <a href="https://cloud.siliconflow.cn" target="_blank" rel="noopener">cloud.siliconflow.cn</a> 注册/登录<br>
    2. 左侧「API 密钥」新建并复制一个 Key（免费模型无需充值）<br>
    3. 粘贴到下方并点击「保存」，关闭页面即刻生效
    <div class="presets">
      <button type="button" class="preset rec" onclick="applyPreset('sf')">
        硅基流动 SenseVoice
        <small>免费推荐 · 中文最优</small>
      </button>
      <button type="button" class="preset" onclick="applyPreset('groq')">
        Groq Whisper Turbo
        <small>免费额度 · 极速多语</small>
      </button>
    </div>
  </div>

  <div class="card">
    <label for="api_key">API Key（仅保存在 CardputerZero 本地，权限 0600）</label>
    <input id="api_key" type="password" autocomplete="off" placeholder="粘贴 API Key（留空则保留已保存的 Key）">
    <div id="key_state" class="key-state"></div>

    <label for="api_url">ASR 接口地址 (OpenAI 兼容)</label>
    <input id="api_url" type="text" placeholder="https://api.siliconflow.cn/v1/audio/transcriptions">

    <label for="model">模型名称</label>
    <input id="model" type="text" placeholder="FunAudioLLM/SenseVoiceSmall">

    <label for="trigger_key">语音触发快捷键</label>
    <select id="trigger_key">
      <option value="ctrl">单点 CTRL（默认 · 按住仍可 Ctrl+C/V 零冲突）</option>
      <option value="alt">单点 ALT（按住仍可 Alt/Cmd 组合）</option>
      <option value="tab">单键 TAB（长按 TAB 3s 仍可锁屏）</option>
      <option value="fn_p">组合键 FN + P</option>
    </select>

    <div style="margin-top: 8px;">
      <div class="row-toggle">
        <div>
          <span>中文自动空格上屏</span>
          <small>输入拼音后自动按空格选中第 1 候选词</small>
        </div>
        <input id="auto_space" type="checkbox" checked>
      </div>
      <div class="row-toggle">
        <div>
          <span>去除句末标点</span>
          <small>搜车机/电视关键词时更干净</small>
        </div>
        <input id="strip_trailing_punct" type="checkbox" checked>
      </div>
    </div>

    <label for="max_seconds">单次最长录音（秒）</label>
    <input id="max_seconds" type="number" min="5" max="60" value="25">

    <div class="actions">
      <button type="button" class="btn btn-test" onclick="testApi()">测试连接</button>
      <button type="button" class="btn btn-save" onclick="saveCfg()">保存配置</button>
    </div>
    <button type="button" class="btn-clear" id="btn_clear" style="display:none" onclick="clearKey()">清除已保存的 API Key</button>
    <div id="msg"></div>
  </div>

  <div class="foot">配置仅走局域网本地保存 · 按 CardputerZero 上的 ESC 即可关闭本服务</div>
</div>

<script>
const PRESETS = {
  sf: {
    api_url: 'https://api.siliconflow.cn/v1/audio/transcriptions',
    model: 'FunAudioLLM/SenseVoiceSmall',
  },
  groq: {
    api_url: 'https://api.groq.com/openai/v1/audio/transcriptions',
    model: 'whisper-large-v3-turbo',
  },
};

function showMsg(kind, text) {
  const el = document.getElementById('msg');
  el.className = kind;
  el.textContent = text;
}

function applyPreset(name) {
  const p = PRESETS[name];
  if (!p) return;
  document.getElementById('api_url').value = p.api_url;
  document.getElementById('model').value = p.model;
  showMsg('info', '已填入预设：' + p.model);
}

function gatherPayload(extra) {
  return Object.assign({
    api_key: document.getElementById('api_key').value.trim(),
    api_url: document.getElementById('api_url').value.trim(),
    model: document.getElementById('model').value.trim(),
    trigger_key: document.getElementById('trigger_key').value,
    auto_space: document.getElementById('auto_space').checked,
    strip_trailing_punct: document.getElementById('strip_trailing_punct').checked,
    max_seconds: parseInt(document.getElementById('max_seconds').value || '25', 10),
  }, extra || {});
}

async function loadCfg() {
  try {
    const r = await fetch('/api/config');
    const d = await r.json();
    document.getElementById('api_url').value = d.api_url || '';
    document.getElementById('model').value = d.model || '';
    document.getElementById('trigger_key').value = d.trigger_key || 'ctrl';
    document.getElementById('auto_space').checked = !!d.auto_space;
    document.getElementById('strip_trailing_punct').checked = !!d.strip_trailing_punct;
    document.getElementById('max_seconds').value = d.max_seconds || 25;
    const ks = document.getElementById('key_state');
    const bc = document.getElementById('btn_clear');
    if (d.has_key) {
      ks.textContent = '✓ 已配置 API Key（' + d.masked_key + '）';
      ks.style.color = '#22c55e';
      bc.style.display = 'inline-block';
    } else {
      ks.textContent = '尚未配置 API Key（未配置时键盘/蓝牙/锁屏功能仍完全可用）';
      ks.style.color = '#f59e0b';
      bc.style.display = 'none';
    }
  } catch (e) {
    showMsg('err', '加载配置失败: ' + e);
  }
}

async function testApi() {
  showMsg('info', '正在从 CardputerZero 测试连接（最长等待约 20 秒）...');
  try {
    const r = await fetch('/api/test', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(gatherPayload()),
    });
    const d = await r.json();
    if (d.ok) {
      showMsg('ok', '✓ 接口连接成功！耗时 ' + d.elapsed + 's，可以直接点击「保存配置」。');
    } else {
      showMsg('err', '✗ 测试失败：' + (d.error || '未知错误'));
    }
  } catch (e) {
    showMsg('err', '✗ 请求失败：' + e);
  }
}

async function saveCfg() {
  showMsg('info', '正在保存...');
  try {
    const r = await fetch('/api/save', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(gatherPayload()),
    });
    const d = await r.json();
    if (d.ok) {
      document.getElementById('api_key').value = '';
      showMsg('ok', '✓ 已保存到 CardputerZero 并实时生效！按设备上的 ESC 即可返回使用。');
      loadCfg();
    } else {
      showMsg('err', '保存失败：' + (d.error || '未知错误'));
    }
  } catch (e) {
    showMsg('err', '保存请求失败：' + e);
  }
}

async function clearKey() {
  if (!confirm('确认清除已保存的语音 API Key？')) return;
  try {
    const r = await fetch('/api/save', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(gatherPayload({clear_key: true})),
    });
    const d = await r.json();
    if (d.ok) {
      showMsg('info', '已清除 API Key');
      loadCfg();
    }
  } catch (e) {
    showMsg('err', '操作失败：' + e);
  }
}

loadCfg();
</script>
</body>
</html>
"""


class VoiceSetupServer:
    """Ephemeral on-demand local HTTP server for phone QR voice setup."""

    def __init__(self, on_saved: Optional[Callable[[dict], None]] = None):
        self.on_saved = on_saved
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.running: bool = False
        self.url: str = ''
        self.port: int = 0
        self.error: str = ''
        self.saved_count: int = 0

    def start(self, preferred_port: int = 8765) -> bool:
        if self.running:
            return True
        self.error = ''
        self.saved_count = 0
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                pass  # Quiet local server

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict:
                length = int(self.headers.get('Content-Length') or '0')
                if length <= 0 or length > 65536:
                    return {}
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode('utf-8'))
                    return data if isinstance(data, dict) else {}
                except json.JSONDecodeError:
                    return {}

            def do_GET(self):
                path = self.path.split('?', 1)[0]
                if path in ('/', '/index.html'):
                    body = SETUP_HTML.encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html; charset=utf-8')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if path == '/api/config':
                    cfg = load_voice_config()
                    raw_key = str(cfg.get('api_key', '')).strip()
                    self._send_json(200, {
                        'has_key': bool(raw_key),
                        'masked_key': _mask_key(raw_key),
                        'api_url': str(cfg.get('api_url', DEFAULT_VOICE_CONFIG['api_url'])),
                        'model': str(cfg.get('model', DEFAULT_VOICE_CONFIG['model'])),
                        'trigger_key': str(cfg.get('trigger_key', 'ctrl')),
                        'auto_space': bool(cfg.get('auto_space', True)),
                        'strip_trailing_punct': bool(cfg.get('strip_trailing_punct', True)),
                        'max_seconds': int(cfg.get('max_seconds', 25)),
                    })
                    return

                self.send_error(404)

            def do_POST(self):
                path = self.path.split('?', 1)[0]
                data = self._read_json()

                if path == '/api/save':
                    cfg = load_voice_config()
                    if data.get('clear_key'):
                        cfg['api_key'] = ''
                    elif str(data.get('api_key', '')).strip():
                        cfg['api_key'] = str(data['api_key']).strip()

                    url_v = str(data.get('api_url', '')).strip()
                    if url_v.startswith(('http://', 'https://')):
                        cfg['api_url'] = url_v
                    model_v = str(data.get('model', '')).strip()
                    if model_v:
                        cfg['model'] = model_v

                    trig = str(data.get('trigger_key', cfg.get('trigger_key', 'ctrl')))
                    if trig in VOICE_TRIGGERS:
                        cfg['trigger_key'] = trig

                    if 'auto_space' in data:
                        cfg['auto_space'] = bool(data['auto_space'])
                    if 'strip_trailing_punct' in data:
                        cfg['strip_trailing_punct'] = bool(data['strip_trailing_punct'])
                    try:
                        ms = int(data.get('max_seconds', cfg.get('max_seconds', 25)))
                        cfg['max_seconds'] = max(5, min(60, ms))
                    except (TypeError, ValueError):
                        pass

                    save_voice_config(cfg)
                    parent.saved_count += 1
                    if parent.on_saved:
                        try:
                            parent.on_saved(dict(cfg))
                        except Exception:
                            pass
                    self._send_json(200, {'ok': True})
                    return

                if path == '/api/test':
                    cfg = load_voice_config()
                    test_cfg = dict(cfg)
                    if str(data.get('api_key', '')).strip():
                        test_cfg['api_key'] = str(data['api_key']).strip()
                    if str(data.get('api_url', '')).strip():
                        test_cfg['api_url'] = str(data['api_url']).strip()
                    if str(data.get('model', '')).strip():
                        test_cfg['model'] = str(data['model']).strip()
                    if not str(test_cfg.get('api_key', '')).strip():
                        self._send_json(200, {'ok': False, 'error': '请先填入 API Key'})
                        return
                    t0 = time.monotonic()
                    try:
                        transcribe_wav(_make_probe_wav(), test_cfg, timeout=20.0)
                        elapsed = round(time.monotonic() - t0, 2)
                        self._send_json(200, {'ok': True, 'elapsed': elapsed})
                    except Exception as exc:
                        self._send_json(200, {'ok': False, 'error': str(exc)})
                    return

                self.send_error(404)

        class _ReusableHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        srv = None
        for p in (preferred_port, 8766, 8767, 0):
            try:
                srv = _ReusableHTTPServer(('0.0.0.0', p), _Handler)
                break
            except OSError:
                continue

        if srv is None:
            self.error = 'Cannot bind local HTTP port'
            return False

        self._server = srv
        self.port = srv.server_address[1]
        lan_ip = detect_lan_ip()
        if lan_ip:
            self.url = f'http://{lan_ip}:{self.port}'
        else:
            self.url = ''
            self.error = 'No WiFi IP found'

        self.running = True
        self._thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.25}, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        srv = self._server
        self._server = None
        self.running = False
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
