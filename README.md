# Arduino-KVM: remote PC debugging by an AI, built from an Arduino Uno R3

🌐 **Website:** <https://egkrb.github.io/arduino-kvm/> · 🇫🇷 [Lire en français](README.fr.md) · [⬇ Latest release](https://github.com/EGKrb/arduino-kvm/releases/latest)

A homemade IP KVM in the spirit of PiKVM. A **clean PC** drives it with `kvm.py`, a command-line
tool that an AI agent such as Claude Code can use:

| Feature | How |
|---|---|
| See the screen (BSOD, BIOS, WinRE) | HDMI→USB capture dongle + `kvm.py snap` |
| Keyboard, including BIOS/UEFI | the Uno's 16U2 reprogrammed as a USB *boot* keyboard |
| Absolute mouse (click at a position) | 16U2 = USB absolute mouse |
| Power / reset button, forced power-off | optocouplers on the motherboard front-panel header |
| On / off / sleep, disk activity | optocouplers on the POWER and HDD LEDs |
| "Is the OS still responding?" | `kvm.py alive` (toggles Num Lock and reads back the LED the OS sends) |
| Virtual USB drive | **no** (the 16U2 is too small): use a real Ventoy USB stick + a network share |
| Kernel debugging | alongside: KDNET (network) or a null-modem serial cable, with `kd` |

If the target is a **vPro PC** (Intel AMT), `kvm.py --amt <IP>` does all of this **without an
Arduino or a dongle**, over the network, and adds a serial console and an NMI: see
[section 8](#8-without-an-arduino-intel-amt-vpro-pcs).

```
                         ┌──────────── Clean PC (AI) ──────────────┐
                         │  python kvm.py ...                       │
                         └───┬────────────────────────┬─────────────┘
                 USB-serial adapter (CP2102)     HDMI→USB dongle (MS2109)
                             │ D8/D9/GND               │
                    ┌────────▼────────┐                │
                    │  Arduino Uno R3 │ D4,D5 ─► PC817 ─► PWR_SW / RESET_SW  (front panel)
                    │  328P  ◄─► 16U2 │ D2,D3 ◄─ PC817 ◄─ PWR_LED / HDD_LED
                    └────────┬────────┘                │
                       USB (keyboard + mouse)          │ HDMI
                             └──────► PC to debug ─────┘
```

## 1. Shopping list (about €25)

| Item | Purpose |
|---|---|
| "MS2109" HDMI→USB capture dongle (about €10) | target screen to the clean PC |
| **CP2102** USB-serial adapter (or a CH340 set to 5 V) | control link from the clean PC to the 328P |
| 3 or 4 **PC817** optocouplers (or 4N35) | power, reset, power LED (+ disk LED); 2 are enough, see the 4N35 variant |
| 2 × 330 Ω + 2 × 1 kΩ resistors | optocoupler inputs |
| Male-female Dupont wires, small breadboard | wiring |
| **7–12 V power supply, 5.5×2.1 mm jack, centre positive** (recommended) | keeps the Arduino powered while the target is off; a 9 V battery only lasts a few hours |
| USB stick with [Ventoy](https://www.ventoy.net) (WinPE, live Linux, Windows ISO) | replaces PiKVM's virtual drive |
| (optional) HDMI splitter | keep a monitor on the target |

> **Power**: if the Uno is powered only by the target's USB, it turns off with the target when the
> BIOS cuts USB power in S5, and then it can no longer turn the target back on. With a 9 V supply on
> the jack, the Uno R3 switches away from USB power by itself and always stays on.
> Otherwise, enable "USB power in S5" (or disable ErP) in the target's BIOS.

## 2. Installing the tools

```powershell
scoop install arduino-cli ffmpeg
python -m pip install pyserial
.\build.ps1 setup      # arduino:avr + HoodLoader2 platforms, HID-Project + AltSoftSerial libraries
.\build.ps1 compile    # checks that both firmwares compile
```

## 3. Flashing

The Uno has two microcontrollers: the **328P** (the "real" Arduino) and the **16U2** (the USB chip
next to the USB port, normally a plain USB-serial converter). We replace the 16U2 firmware with
ours (keyboard + mouse) using its **factory DFU bootloader**, which is never erased: you can always
go back to the original firmware. No wiring is needed.

1. **328P firmware first**, while the 16U2 is still a USB-serial converter:
   ```powershell
   .\build.ps1 flash-328p -Port COM3
   ```
2. **First time only**: with the board plugged in, briefly (about 1 s) short the RESET and GND pins
   of the 16U2's ICSP header: they are the two pins of the same row **closest to the USB port**. An
   unfolded paper clip or a small flat screwdriver laid across them is enough. It is the same as
   pressing a reset button: harmless. The Uno comes back as "ATmega16U2 DFU".
   If `dfu-programmer` cannot find it, install the WinUSB driver once with Zadig (03EB:2FEF).
3. **16U2 firmware**:
   ```powershell
   .\build.ps1 dfu-16u2
   ```
   Unplug and replug: the Uno is now a **USB keyboard + mouse** (no more COM port).

**Next times, no need to touch the board**: `dfu-16u2` and `dfu-restore` put the 16U2 back into DFU
themselves by toggling Scroll Lock 8 times on the PC it is plugged into (the firmware watches for
this sequence; `kvm.py dfu` does the same over the serial link).

**Without compiling**: each [release](https://github.com/EGKrb/arduino-kvm/releases) ships both
firmwares prebuilt (`kvm_328p.hex`, `kvm_16u2.hex`). Write the 328P with `avrdude`
(`-p m328p -c arduino -P COM3 -b 115200 -U flash:w:kvm_328p.hex:i`), and the 16U2 in DFU mode with
`dfu-programmer atmega16u2 erase --force`, `flash kvm_16u2.hex`, `reset`.

To reprogram the 328P later: `.\build.ps1 dfu-restore` (the COM port comes back),
`.\build.ps1 flash-328p -Port COMx`, then `.\build.ps1 dfu-16u2`.

> Alternative: `install-hoodloader`, `flash-16u2` and `restore-original` install HoodLoader2
> instead of using DFU. That method needs 4 male-female wires and a capacitor; it has no advantage
> here.

## 4. Final wiring

```
CP2102 adapter              Uno
  TXD ───────────────────── D8   (AltSoftSerial RX)
  RXD ───────────────────── D9   (AltSoftSerial TX)
  GND ───────────────────── GND
  (do NOT connect 3V3/5V)

PC817 top view:        1 anode    • ┌──┐ 4 collector
                       2 cathode    └──┘ 3 emitter

POWER button:  D4 ─ 330 Ω ─ PC817#1 pin 1 ; pin 2 ─ Uno GND
               PC817#1 pin 4 ─ PWR_SW+  (motherboard)   pin 3 ─ PWR_SW−
RESET button:  same with D5 and PC817#2 on RESET_SW+ / RESET_SW−
POWER LED:     PWR_LED+ (motherboard) ─ 1 kΩ ─ PC817#3 pin 1 ; pin 2 ─ PWR_LED−
               PC817#3 pin 4 ─ Uno D2 ; pin 3 ─ Uno GND
DISK LED:      same with HDD_LED+/− and PC817#4 → D3 (optional)
```

### Variant with two 4N35 (instead of PC817)

The 4N35 does the same job in a 6-pin package instead of 4:

```
4N35 top view:        1 anode    • ┌──┐ 6 base (leave unconnected)
                      2 cathode    │  │ 5 collector
                      3 (n.c.)     └──┘ 4 emitter

#1 POWER button:  D4 ─ 330 Ω to 1 kΩ ─ pin 1 ; pin 2 ─ Uno GND
                  pin 5 ─ PWR_SW+   pin 4 ─ PWR_SW−
#2 POWER LED:     PWR_LED+ ─ 1 kΩ ─ pin 1 ; pin 2 ─ PWR_LED−
                  pin 5 ─ Uno D2    pin 4 ─ Uno GND
```

With only two optocouplers, wire **POWER + POWER LED** and replace the reset button with a forced
power-off followed by a power-on (about 10 s longer): `set KVM_RESET=cycle` (or
`--reset-mode cycle`). If you would rather wire POWER + RESET, the power state is then inferred from
USB: `set KVM_POWER_SENSE=usb` (keyboard enumerated = on; ambiguous for a few seconds at boot).
**Never keep `led` if the LED is not wired**: the machine would always look off and `power on`
would turn it off.

**A resistor is mandatory on the Arduino side** (330 Ω to 1 kΩ): without it, pin D4 and the
4N35's LED burn out.

- The **+** of PWR_SW/RESET_SW is the pin that reads about 3.3 to 5 V relative to − when the PC is
  plugged in. If the button does not react, swap pins 3 and 4 of the optocoupler.
- The case buttons can stay connected in parallel (Y Dupont wires). The case's power LED can be
  placed **in series** with the optocoupler.
- The optocouplers electrically isolate the Arduino from the motherboard.
- Uno USB → PC to debug. Target HDMI → dongle → clean PC. Adapter → clean PC.

Test: `python kvm.py ping` should answer `OK kvm328 1.0 | OK u2 usb=1 ...`
(`usb=0` = the target is off or has not enumerated the keyboard yet).

## 5. Preparing the PC to debug (once)

- Disable automatic restart after a BSOD, so it can be read on screen:
  `reg add HKLM\SYSTEM\CurrentControlSet\Control\CrashControl /v AutoReboot /t REG_DWORD /d 0 /f`
  (as admin), or Advanced system settings → Startup and Recovery.
- Dump type: "Automatic memory dump" or "Kernel memory dump" (`C:\Windows\MEMORY.DMP` and `Minidump\`).
- (Optional) KDNET for real kernel debugging from the clean PC:
  `bcdedit /debug on` then `bcdedit /dbgsettings net hostip:<clean PC IP> port:50000`.
  The key it prints is used with `kd -k net:port=50000,key=<key>` on the clean PC.
  If both PCs have a real COM port, a null-modem cable is enough:
  `bcdedit /dbgsettings serial debugport:1 baudrate:115200`.
- Plug in the Ventoy stick.

## 6. Usage (`kvm.py`)

```
python kvm.py ping | state | devices
python kvm.py snap                               # capture → JPEG path (1280 px wide by default)
python kvm.py key F8 --repeat 20 --interval 0.25 # during boot
python kvm.py key ctrl+alt+del
python kvm.py key win+r --then-snap 1            # action, then a capture 1 s later
python kvm.py type "cmd" --enter
python kvm.py --layout us type "exit" --enter   # BIOS / UEFI shell = US QWERTY
python kvm.py click 640 360                      # pixels of the last capture (or "50%" "50%")
python kvm.py click 640 360 --button right --double
python kvm.py down shift ; python kvm.py click 900 700 ; python kvm.py up shift
python kvm.py power on | off | press | force-off
python kvm.py reset
python kvm.py wait-power off --timeout 120
python kvm.py alive                              # does the target still answer the keyboard?
python kvm.py -v raw "K 0 58 20"                 # raw protocol (here F1)
```

Environment variables: `KVM_PORT` (COMx, `auto` by default, `mock` to simulate without hardware),
`KVM_VIDEO` (DirectShow name of the dongle, see `kvm.py devices`), `KVM_VIDEO_SIZE` (e.g.
`1920x1080`), `KVM_LAYOUT` (`fr` by default, `us`), `KVM_SNAPDIR`.

**The default layout is `fr` (French AZERTY)**: set `KVM_LAYOUT=us` for a US-QWERTY target. The `fr`
layout can type all of ASCII, the common accents (é è à ç ù, plus â ê î ô û and ä ë ï ö ü through
dead keys), € £ § µ ².

### Work loop for an AI

1. `kvm.py state`: is the machine on? Is the keyboard enumerated (`usb=1`)?
2. `kvm.py snap`, then read the image: where are we (BSOD, BIOS, desktop, black screen)?
3. Act (`key`, `type`, `click`, `power`, `reset`) with `--then-snap 1` to see the result.
4. Frozen screen? `kvm.py alive`. No answer: `power force-off`, then `power on`.
5. Collect the dumps: boot the Ventoy stick (boot-menu key repeated with `key F12 --repeat 20`),
   then copy `MEMORY.DMP` or `Minidump\*.dmp` to a network share on the clean PC and analyse them
   with `kd -z <dump> -c "!analyze -v; q"`.

## 7. Limits compared with PiKVM V4 Plus

- No virtual USB drive (the 16U2 only has 16 KB of flash): you need a real Ventoy stick and a
  network share.
- No remote access over the Internet: the clean PC is the controller and must be next to the target.
- In some BIOSes the mouse does not work (keyboard-only menus); the boot keyboard does.
- A capture takes 1 to 2 s: ffmpeg opens the dongle every time.
- The absolute mouse covers the whole desktop of the target. With several monitors, coordinates map
  to the whole virtual desktop.

## 8. Without an Arduino: Intel AMT (vPro PCs)

On a **vPro** business PC (Dell OptiPlex 7050/7060/7070, HP EliteDesk 800 G3 to G5, Lenovo
ThinkCentre M910/M920, with a Core i5 or i7 vPro), the motherboard's Intel management engine is
itself a network KVM. `kvm.py` drives it with the Python standard library only ([amt.py](amt.py)).

| Feature | Through AMT |
|---|---|
| Screen, keyboard, mouse (BIOS included) | AMT's KVM (built-in VNC server); `snap`, `key`, `type`, `click`… unchanged |
| Power on, power off (graceful or forced), reset | WS-Management: `power`, `reset` |
| On / sleep / off state | read directly: `state`, `wait-power` |
| Serial console over the network (SOL) | `amt sol`: Windows SAC, or serial kernel debugging |
| Force a blue screen on a frozen PC | `amt nmi` (NMI) |

**AMT hardware limits, and how `kvm.py` works around them**:
- **Dedicated graphics card**: AMT's KVM only sees the motherboard's video output.
  - If the AMT image is blank and an HDMI capture card is connected to the graphics card, `snap`
    switches to the capture card by itself. Keyboard, mouse and power stay on AMT.
  - Alternatively, keep the integrated GPU enabled in the BIOS and plug the monitor into the
    motherboard.
- **`alive` without LEDs**: AMT does not report the keyboard LEDs. `alive` then combines three signals:
  - network ports opened by Windows (445, 3389, 135, 5985, 22; AMT opens none of them);
  - the on-screen cursor following the mouse (Windows draws it; when frozen, it no longer moves);
  - the kernel's SAC console over the serial console, if enabled.

  This check is reliable with file sharing or SAC enabled (`--host` if Windows has a different IP
  from AMT).
- **`< >` key on AZERTY**: AMT receives US keys and this key does not exist on a US keyboard.
  `kvm.py` types `<` and `>` with Alt+060 and Alt+062 (Windows, with Num Lock on). `KVM_AMT_ISO=keysym`
  tries another method, still to be validated on real hardware. In the BIOS the layout is always US
  QWERTY (`--layout us`): `<` is Shift+comma there and works fine.
- **Arduino plugged in as well**: it is detected automatically (`KVM_AMT_ARDUINO=no` to ignore it).
  It becomes the keyboard and mouse: a real USB keyboard, every key, LEDs read back for `alive`. AMT
  keeps power and screen. The three limits above then disappear.
- The network cable must be on the motherboard's **Intel network card**: AMT does not work over
  Wi-Fi once Windows has crashed.
- A red or yellow frame is shown on the target's screen during a KVM session.

### Preparing the target (once, in front of the PC)

1. BIOS: enable Intel AMT (Dell: "Intel AMT Capability"; HP: "AMT"; Lenovo: "Intel Manageability").
2. At boot, **Ctrl+P** opens the MEBx. The initial password is `admin`; replace it with a strong one
   (8 characters or more, with uppercase, lowercase, digit and symbol).
3. In the MEBx:
   - *Intel AMT Configuration → Network Setup*: DHCP;
   - *Activate Network Access*;
   - *User Consent*: **None**, otherwise every KVM session asks for a code shown on the target;
   - *SOL/Storage Redirection* and *KVM*: enabled.

   Configured by hand like this, AMT is in admin control mode (ACM).
4. Note the target's IP address (the Intel network card's, the same as under Windows).

### Usage

```
set KVM_AMT_HOST=192.168.1.50
set KVM_AMT_PASS=<MEBx password>
python kvm.py amt info            # version, power, mode, KVM, redirection, consent
python kvm.py amt setup-kvm       # enables KVM + SOL and removes consent (once)
python kvm.py ping                # OK amt ... power=on | OK kvm 1920x1080
python kvm.py snap                # capture through AMT (no HDMI dongle needed)
python kvm.py key ctrl+alt+del
python kvm.py power force-off
```

With `KVM_AMT_HOST` set, every command goes through AMT. With `--port COMx` **and** `--amt`, the
Arduino handles keyboard and mouse and AMT handles power. With `--video`, captures go through the
HDMI dongle.

By default the KVM uses AMT's redirection port (16994) with the AMT credentials. For the standard
VNC port 5900, run `amt setup-kvm --vnc-pass 'Kvm#2026'`, then set `KVM_AMT_VNC_PASS=Kvm#2026`. This
password must be exactly 8 characters long. Add `KVM_AMT_TLS=1` if AMT is configured for TLS
(ports 16993/16995).

If AMT is in client control mode (CCM, consent enforced), run `kvm.py amt consent`. A code then
appears on the target's screen: read it with the HDMI dongle, then run `kvm.py amt consent <code>`.

**Keyboard**: AMT receives "US" keys and translates them back into physical keys. The target layout
(`KVM_LAYOUT`) therefore applies as usual, except for the `< >` key (see above).

### Serial console (SOL) and debugging

AMT adds a virtual COM port to the target, "Intel(R) Active Management Technology - SOL (COMx)" in
Device Manager.

- **Special Administration Console (SAC)**: it stays usable when the desktop is frozen.
  To enable it on the target (as admin):

  ```
  bcdedit /ems on
  bcdedit /emssettings EMSPORT:<x> EMSBAUDRATE:115200
  ```

  Then from the clean PC:
  `python kvm.py amt sol --read 3 --send "\r"` (reads the console for 3 s after an Enter), or
  `python kvm.py amt sol --read 5 --send "cmd\r"`.
- **TCP bridge**: `python kvm.py amt sol` opens `127.0.0.1:2323`. Use it with PuTTY (Raw mode), or
  with the kernel debugger on that COM port (`bcdedit /dbgsettings serial debugport:<x> baudrate:115200`,
  then `kd -k com:port=127.0.0.1,ipport=2323`). Depending on the model, the serial debugger does not
  always work on this PCI COM port: KDNET remains the safe route, and it works on the same network
  card as AMT.
- **Frozen PC without a blue screen**: with `NMICrashDump` set to 1 on the target:

  ```
  reg add HKLM\SYSTEM\CurrentControlSet\Control\CrashControl /v NMICrashDump /t REG_DWORD /d 1 /f
  ```

  `python kvm.py amt nmi` triggers a 0x80 blue screen with a memory dump you can analyse.

### Test status

- VNC client (authentication, capture, keyboard, mouse): checked against QEMU's VNC server
  (iPXE shell: text, uppercase, symbols, Enter).
- WS-Management (Digest), redirection protocol, SOL and KVM over redirection: tested against fake
  servers reproducing the AMT protocol (`tests/test_amt.py`), **not yet against a real vPro PC**.
  On the first real run, `kvm.py -v` and `kvm.py amt info` will help fix any mismatch.

## Files

- `firmware/kvm_328p/`: controller (host link, buttons, LEDs, relay to the 16U2)
- `firmware/kvm_16u2/`: USB boot keyboard + absolute mouse (flashed through DFU, CDC disabled)
- `kvm.py`: command-line tool; `tests/`: `python -m unittest discover -s tests`
- `amt.py`: Intel AMT (WS-Management, KVM/VNC, Serial-over-LAN), used by `kvm.py --amt`
- `build.ps1`: setup, build, flashing (DFU or HoodLoader2), return to the original firmware

Messages printed by `kvm.py` and `amt.py` are in French.

## License

MIT (see `LICENSE`).
