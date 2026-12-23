# Pocket Keyboard (`cardputer-kbd`)

Turn your M5Stack CardputerZero into a plug-and-play **USB HID + Bluetooth LE (HOGP) keyboard and pure-HID voice input terminal** — ideal for **car head units (车机), smart TVs (电视), game consoles (游戏机), headless Linux servers (无头设备)**, as well as Mac, iPad, iPhone, Windows, and Android, with **zero client-side companion app**.

| BLE Connected | Voice Recording | QR Web Setup | Hold-TAB Screen Lock |
|---|---|---|---|
| ![BLE Connected](screenshots/01_ble_connected.png) | ![Voice Recording](screenshots/03_voice_recording.png) | ![Voice Web Setup](screenshots/05_voice_web_setup.png) | ![Screen Locked](screenshots/06_screen_locked.png) |

---

## Features / 核心功能

- **USB Plug-and-Play (USB 即插即用)**: Dual-interface USB Composite HID Gadget (Boot Protocol 6KRO Keyboard + Consumer Media Keys). Flip the left chassis switch to `USB` and plug into the right-side `USB-C2` port. *(If `Settings -> ADB` is turned on, switch it off first so USB OTG is free for HID.)*
- **Bluetooth LE HID (蓝牙键盘)**: Advertises as `Cardputer KB` (`Appearance 0x03C1`, HID `0x1812` + real `bq27220` battery `0x180F`) with LE-only controller switching, multi-device bonding, fast auto-reconnect, and one-key host cycling (`FN + J`).
- **Pure-HID Voice Input (纯 HID 语音输入，目标端零安装)**:
  - Records from CardputerZero's onboard `ES8389` MEMS microphone via PipeWire (`pw-record`).
  - Transcribes speech via cloud ASR, converts Chinese **offline** into Pinyin (built-in 20,992-char table + common polyphone dictionary + CJK/ASCII mixed segmentation), and types directly via USB/BLE HID with automatic `Space` first-candidate commit.
  - Default **`Tap CTRL` (Mod-Tap)** trigger: quick tap & release `CTRL` (`< 0.24s`) starts voice with zero HID leak; holding `CTRL + key` (`Ctrl+C`, `Ctrl+V`, etc.) works normally with zero conflict. Switchable in `FN + H` → `Voice Key` (`Tap CTRL` / `Tap ALT` / `TAB` / `FN+P`).
- **Zero-SSH QR Web Setup (免 SSH 手机扫码配语音 Key)**:
  - Open **`FN + H` → `Voice Setup`** to start a temporary local configuration server with an on-screen QR code. Scan on your phone (same Wi-Fi) to paste your ASR API key, test connectivity live, and save — press `ESC` to stop the server immediately.
- **Native Hold-TAB 3s Screen Lock (长按 `TAB` 3 秒真锁屏)**:
  - Hold bare `TAB` for 3 seconds to turn off the LCD backlight and block accidental keypresses while keeping USB/BLE connected. Short tap `TAB` and `Alt+Tab` / `Ctrl+Tab` remain unaffected. Tap `TAB` then `Enter` (or hold `TAB` 3s) to unlock.
- **Complete 3-Layer CardputerZero Keymap + Auto Host Mode**:
  - Full Normal, 32 blue `SYM` symbols, and orange `FN` F-keys/arrows/navigation/media keys.
  - `AUTO` keymap automatically uses `MAC` (`Alt → ⌘ Cmd`) over BLE for Apple devices and `PC` (`Alt → Alt`) for USB & non-Apple hosts.

---

## Recommended Free Voice ASR API / 推荐免费语音接口

Voice input is **optional** (USB/BLE keyboard & lock screen work completely offline without any API key). To enable voice input, we recommend **SiliconFlow (硅基流动)**, which offers **`FunAudioLLM/SenseVoiceSmall`** for free with fast, accurate Chinese + English mixed recognition:

1. Register / sign in at **[https://cloud.siliconflow.cn](https://cloud.siliconflow.cn)**
2. Go to **API Keys (API 密钥)** and create a key *(no top-up required for free models)*.
3. On CardputerZero, open `HID Keyboard` → press **`FN + H`** → select **`Voice Setup`** (`Web QR >`).
4. Scan the QR code with your phone (on the same Wi-Fi), select the **SiliconFlow SenseVoice** preset, paste your API key, tap **Test (测试连接)** → **Save (保存配置)**, and press **`ESC`** on CardputerZero.

> Also compatible with **Groq (`whisper-large-v3-turbo`)**, **OpenAI Whisper**, or any OpenAI-compatible `/v1/audio/transcriptions` endpoint. Your API key is stored only locally on your device at `~/.config/cardputer-kbd/voice.json` (mode `0600`).

---

## Shortcuts / 快捷键

| Shortcut | Action |
|---|---|
| `CTRL` (quick tap) | Start voice recording (Mod-Tap: `Ctrl+C/V` unaffected); tap `CTRL` / `Enter` / `Space` to stop & send (`ESC` cancels) |
| `FN + B` | Toggle Bluetooth pairing mode (`Cardputer KB`) on / off |
| `FN + J` | Cycle to next paired Bluetooth host |
| `FN + H` | Control Menu (`Route`, `BLE Pair`, `BLE Devices`, `Alt Key`, `Voice Key`, `Voice Pinyin`, `Voice Setup`, `Exit`) |
| `TAB` (hold 3s) | Lock screen & turn off LCD backlight while keeping USB/BLE alive (`TAB` → `Enter` or hold `TAB` 3s to unlock) |
| `ESC` (hold 3s) | Return to APPLaunch home (auto-restores backlight if locked) |

---

## Build & Install `.deb` (CardputerZero AppStore Format)

```bash
# Build arm64 .deb package on CardputerZero (or any host with dpkg-deb)
python3 build_deb.py

# Install on CardputerZero
sudo dpkg -i build/cardputer-kbd_1.0.0_arm64.deb

# Uninstall cleanly
sudo dpkg -r cardputer-kbd
```

### Publish to CardputerZero AppStore
- **Web Portal**: Sign in with GitHub at [dev.cardputer.cc](https://dev.cardputer.cc) and upload `build/cardputer-kbd_1.0.0_arm64.deb` along with `app-builder.json`, `packaging/icon.png`, and `screenshots/`.
- **CLI (`czdev`)**: From this directory, run `czdev publish --deb build/cardputer-kbd_1.0.0_arm64.deb` via [CardputerZero/AppBuilder](https://github.com/CardputerZero/AppBuilder).

## License
Licensed under the **Apache License 2.0** — attribution required (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).
Copyright © 2026 CharlexH.
