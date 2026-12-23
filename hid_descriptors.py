"""Standard USB HID and BLE HOGP report descriptors for CardputerZero HID Keyboard.

USB uses two separate interfaces for maximum cross-platform compatibility
(macOS, iOS/iPadOS, Windows, Linux, Android, BIOS):
  - hid.usb0: Standard 8-byte Boot Protocol Keyboard (HID 1.11 Appendix B.1, no Report ID)
  - hid.usb1: 2-byte Consumer Control (Media / Volume / Brightness keys, no Report ID)

BLE HOGP (UUID 0x1812) uses a single combined Report Map with:
  - Report ID 1: 8-byte Keyboard Input + 1-byte LED Output
  - Report ID 2: 2-byte Consumer Control Input
Per Bluetooth HOGP 1.0, BLE GATT 0x2A4D payloads omit the leading Report ID byte
because the 0x2908 Report Reference Descriptor carries (report_id, report_type).
"""

# Exact USB HID 1.11 Appendix B.1 Boot Keyboard Report Descriptor (63 bytes)
USB_KEYBOARD_REPORT_DESC = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x06,  # Usage (Keyboard)
    0xA1, 0x01,  # Collection (Application)
    # Modifier byte (8 bits: LCtrl..RGUI)
    0x05, 0x07,  #   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,  #   Usage Minimum (224 - Left Control)
    0x29, 0xE7,  #   Usage Maximum (231 - Right GUI)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x01,  #   Logical Maximum (1)
    0x75, 0x01,  #   Report Size (1)
    0x95, 0x08,  #   Report Count (8)
    0x81, 0x02,  #   Input (Data, Variable, Absolute)
    # Reserved byte
    0x95, 0x01,  #   Report Count (1)
    0x75, 0x08,  #   Report Size (8)
    0x81, 0x01,  #   Input (Constant)
    # LED Output Report (5 bits LED + 3 bits padding = 1 byte)
    0x95, 0x05,  #   Report Count (5)
    0x75, 0x01,  #   Report Size (1)
    0x05, 0x08,  #   Usage Page (LEDs)
    0x19, 0x01,  #   Usage Minimum (Num Lock)
    0x29, 0x05,  #   Usage Maximum (Kana)
    0x91, 0x02,  #   Output (Data, Variable, Absolute)
    0x95, 0x01,  #   Report Count (1)
    0x75, 0x03,  #   Report Size (3)
    0x91, 0x01,  #   Output (Constant)
    # 6-Key Rollover Array (6 bytes)
    0x95, 0x06,  #   Report Count (6)
    0x75, 0x08,  #   Report Size (8)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x65,  #   Logical Maximum (101)
    0x05, 0x07,  #   Usage Page (Keyboard/Keypad)
    0x19, 0x00,  #   Usage Minimum (0)
    0x29, 0x65,  #   Usage Maximum (101)
    0x81, 0x00,  #   Input (Data, Array)
    0xC0,        # End Collection
])

# 16-bit Consumer Control Array Report Descriptor (22 bytes, 2-byte report)
USB_CONSUMER_REPORT_DESC = bytes([
    0x05, 0x0C,        # Usage Page (Consumer)
    0x09, 0x01,        # Usage (Consumer Control)
    0xA1, 0x01,        # Collection (Application)
    0x15, 0x00,        #   Logical Minimum (0)
    0x26, 0xFF, 0x03,  #   Logical Maximum (0x03FF)
    0x19, 0x00,        #   Usage Minimum (0x0000)
    0x2A, 0xFF, 0x03,  #   Usage Maximum (0x03FF)
    0x75, 0x10,        #   Report Size (16)
    0x95, 0x01,        #   Report Count (1)
    0x81, 0x00,        #   Input (Data, Array, Absolute)
    0xC0,              # End Collection
])

# Combined BLE HOGP Report Map (Report ID 1: Keyboard + LEDs, Report ID 2: Consumer)
BLE_REPORT_MAP = bytes([
    # --- Report ID 1: Standard Keyboard (8-byte Input, 1-byte LED Output) ---
    0x05, 0x01,        # Usage Page (Generic Desktop)
    0x09, 0x06,        # Usage (Keyboard)
    0xA1, 0x01,        # Collection (Application)
    0x85, 0x01,        #   Report ID (1)
    0x05, 0x07,        #   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,        #   Usage Minimum (224)
    0x29, 0xE7,        #   Usage Maximum (231)
    0x15, 0x00,        #   Logical Minimum (0)
    0x25, 0x01,        #   Logical Maximum (1)
    0x75, 0x01,        #   Report Size (1)
    0x95, 0x08,        #   Report Count (8)
    0x81, 0x02,        #   Input (Data, Var, Abs)
    0x95, 0x01,        #   Report Count (1)
    0x75, 0x08,        #   Report Size (8)
    0x81, 0x01,        #   Input (Const)
    0x95, 0x05,        #   Report Count (5)
    0x75, 0x01,        #   Report Size (1)
    0x05, 0x08,        #   Usage Page (LEDs)
    0x19, 0x01,        #   Usage Minimum (Num Lock)
    0x29, 0x05,        #   Usage Maximum (Kana)
    0x91, 0x02,        #   Output (Data, Var, Abs)
    0x95, 0x01,        #   Report Count (1)
    0x75, 0x03,        #   Report Size (3)
    0x91, 0x01,        #   Output (Const)
    0x95, 0x06,        #   Report Count (6)
    0x75, 0x08,        #   Report Size (8)
    0x15, 0x00,        #   Logical Minimum (0)
    0x25, 0x65,        #   Logical Maximum (101)
    0x05, 0x07,        #   Usage Page (Keyboard/Keypad)
    0x19, 0x00,        #   Usage Minimum (0)
    0x29, 0x65,        #   Usage Maximum (101)
    0x81, 0x00,        #   Input (Data, Array)
    0xC0,              # End Collection

    # --- Report ID 2: Consumer Control (2-byte 16-bit Usage Input) ---
    0x05, 0x0C,        # Usage Page (Consumer)
    0x09, 0x01,        # Usage (Consumer Control)
    0xA1, 0x01,        # Collection (Application)
    0x85, 0x02,        #   Report ID (2)
    0x15, 0x00,        #   Logical Minimum (0)
    0x26, 0xFF, 0x03,  #   Logical Maximum (0x03FF)
    0x19, 0x00,        #   Usage Minimum (0x0000)
    0x2A, 0xFF, 0x03,  #   Usage Maximum (0x03FF)
    0x75, 0x10,        #   Report Size (16)
    0x95, 0x01,        #   Report Count (1)
    0x81, 0x00,        #   Input (Data, Array, Abs)
    0xC0,              # End Collection
])

EMPTY_KEYBOARD_REPORT = b'\x00' * 8
EMPTY_CONSUMER_REPORT = b'\x00\x00'
