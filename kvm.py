#!/usr/bin/env python3
"""kvm.py - pilote l'Arduino-KVM depuis le PC propre (outil en ligne de commande pour une IA).

Matériel : Arduino Uno R3 (328P + 16U2 reprogrammé) relié par un adaptateur USB-série,
dongle de capture HDMI pour l'écran. Voir README.md.
Ou, sans Arduino : Intel AMT (PC vPro) avec --amt <IP> (écran, clavier, souris, alimentation,
console série par le réseau). Voir amt.py.

Exemples :
  kvm.py ping
  kvm.py snap                         # capture d'écran -> affiche le chemin du JPEG
  kvm.py key F8 --repeat 15 --interval 0.3
  kvm.py key ctrl+alt+del
  kvm.py type "bcdedit /set {default} safeboot minimal" --enter
  kvm.py click 960 540 --then-snap 1
  kvm.py power on | off | press | force-off
  kvm.py alive                        # l'OS répond-il encore ? (bascule Verr. Num.)

Configuration (variables d'environnement ou options) :
  KVM_PORT    port série de l'adaptateur (auto, COMx, ou "mock" pour tester sans matériel)
  KVM_VIDEO   nom DirectShow du dongle de capture (auto par défaut)
  KVM_LAYOUT  disposition clavier de la cible : fr (défaut) ou us (BIOS/UEFI = us)
  KVM_SNAPDIR dossier des captures (défaut : %TEMP%\\kvm)
  KVM_AMT_HOST, KVM_AMT_USER (admin), KVM_AMT_PASS, KVM_AMT_TLS=1, KVM_AMT_VNC_PASS : Intel AMT
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOST_BAUD = 38400
PROTO_MAX = 32767  # coordonnées absolues du protocole

# ---------------------------------------------------------------------------
# Codes d'usage HID (page clavier)
# ---------------------------------------------------------------------------
MOD_BITS = {  # bit du masque de modificateurs
    "lctrl": 0x01, "lshift": 0x02, "lalt": 0x04, "lgui": 0x08,
    "rctrl": 0x10, "rshift": 0x20, "ralt": 0x40, "rgui": 0x80,
}
MOD_ALIASES = {
    "ctrl": "lctrl", "control": "lctrl", "shift": "lshift", "alt": "lalt",
    "altgr": "ralt", "win": "lgui", "gui": "lgui", "meta": "lgui", "super": "lgui", "cmd": "lgui",
}
CTRL, SHIFT, ALTGR = 0x01, 0x02, 0x40

NAMED_KEYS = {
    "enter": 0x28, "return": 0x28, "esc": 0x29, "escape": 0x29, "backspace": 0x2A, "bksp": 0x2A,
    "tab": 0x2B, "space": 0x2C, "capslock": 0x39, "printscreen": 0x46, "prtsc": 0x46,
    "scrolllock": 0x47, "pause": 0x48, "break": 0x48, "insert": 0x49, "ins": 0x49, "home": 0x4A,
    "pageup": 0x4B, "pgup": 0x4B, "delete": 0x4C, "del": 0x4C, "end": 0x4D, "pagedown": 0x4E,
    "pgdn": 0x4E, "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52, "numlock": 0x53,
    "kp/": 0x54, "kp*": 0x55, "kp-": 0x56, "kp+": 0x57, "kpenter": 0x58, "kp.": 0x63,
    "menu": 0x65, "app": 0x65, "iso<": 0x64, "power": 0x66,
}
for _i in range(12):
    NAMED_KEYS[f"f{_i + 1}"] = 0x3A + _i
for _i in range(12):
    NAMED_KEYS[f"f{_i + 13}"] = 0x68 + _i
for _i in range(1, 10):
    NAMED_KEYS[f"kp{_i}"] = 0x58 + _i
NAMED_KEYS["kp0"] = 0x62
for _name, _bit in MOD_BITS.items():  # un modificateur seul est aussi une touche
    NAMED_KEYS[_name] = 0xE0 + _bit.bit_length() - 1

LETTER = {chr(ord("a") + i): 0x04 + i for i in range(26)}  # positions physiques US
DIGIT = {str((i + 1) % 10): 0x1E + i for i in range(10)}    # 1..9, 0


def _build_us() -> dict[str, list[tuple[int, int]]]:
    m: dict[str, list[tuple[int, int]]] = {}
    for ch, code in LETTER.items():
        m[ch] = [(0, code)]
        m[ch.upper()] = [(SHIFT, code)]
    for ch, code in DIGIT.items():
        m[ch] = [(0, code)]
    for plain, shifted, code in [
        ("-", "_", 0x2D), ("=", "+", 0x2E), ("[", "{", 0x2F), ("]", "}", 0x30), ("\\", "|", 0x31),
        (";", ":", 0x33), ("'", '"', 0x34), ("`", "~", 0x35), (",", "<", 0x36), (".", ">", 0x37),
        ("/", "?", 0x38),
    ]:
        m[plain] = [(0, code)]
        m[shifted] = [(SHIFT, code)]
    for ch, s in zip("!@#$%^&*()", "1234567890"):
        m[ch] = [(SHIFT, DIGIT[s])]
    return m


def _build_fr() -> dict[str, list[tuple[int, int]]]:
    """AZERTY français (Windows fr-FR). Les touches mortes sont suivies d'un espace."""
    m: dict[str, list[tuple[int, int]]] = {}
    swap = {"a": "q", "q": "a", "z": "w", "w": "z"}
    for ch in "abcdefghijklnopqrstuvwxyz":  # m est ailleurs en AZERTY
        code = LETTER[swap.get(ch, ch)]
        m[ch] = [(0, code)]
        m[ch.upper()] = [(SHIFT, code)]
    m["m"], m["M"] = [(0, 0x33)], [(SHIFT, 0x33)]
    # rangée des chiffres : (non majuscule, AltGr) ; les chiffres sont en majuscule
    row = ["&", "é", '"', "'", "(", "-", "è", "_", "ç", "à"]
    altgr = [None, "~*", "#", "{", "[", "|", "`*", "\\", "^", "@"]  # * = touche morte
    for i, (plain, ag) in enumerate(zip(row, altgr)):
        code = 0x1E + i
        m[plain] = [(0, code)]
        m[str((i + 1) % 10)] = [(SHIFT, code)]
        if ag:
            seq = [(ALTGR, code)]
            if ag.endswith("*"):
                seq.append((0, 0x2C))
            m[ag[0]] = seq
    for ch, seq in {
        ")": [(0, 0x2D)], "°": [(SHIFT, 0x2D)], "]": [(ALTGR, 0x2D)],
        "=": [(0, 0x2E)], "+": [(SHIFT, 0x2E)], "}": [(ALTGR, 0x2E)],
        "$": [(0, 0x30)], "£": [(SHIFT, 0x30)], "¤": [(ALTGR, 0x30)],
        "ù": [(0, 0x34)], "%": [(SHIFT, 0x34)],
        "*": [(0, 0x31)], "µ": [(SHIFT, 0x31)],
        "<": [(0, 0x64)], ">": [(SHIFT, 0x64)],
        ",": [(0, 0x10)], "?": [(SHIFT, 0x10)],
        ";": [(0, 0x36)], ".": [(SHIFT, 0x36)],
        ":": [(0, 0x37)], "/": [(SHIFT, 0x37)],
        "!": [(0, 0x38)], "§": [(SHIFT, 0x38)],
        "²": [(0, 0x35)], "€": [(ALTGR, 0x08)],
    }.items():
        m[ch] = seq
    # accents par touches mortes : ^ (0x2F) et ¨ (Maj+0x2F)
    for base, circ, trema in [("a", "â", "ä"), ("e", "ê", "ë"), ("i", "î", "ï"),
                              ("o", "ô", "ö"), ("u", "û", "ü")]:
        m[circ] = [(0, 0x2F)] + m[base]
        m[trema] = [(SHIFT, 0x2F)] + m[base]
        m[circ.upper()] = [(0, 0x2F)] + m[base.upper()]
        m[trema.upper()] = [(SHIFT, 0x2F)] + m[base.upper()]
    m["ÿ"] = [(SHIFT, 0x2F)] + m["y"]
    return m


LAYOUTS = {"us": _build_us(), "fr": _build_fr()}
for _lay in LAYOUTS.values():
    _lay.update({" ": [(0, 0x2C)], "\n": [(0, 0x28)], "\t": [(0, 0x2B)]})


def text_to_taps(text: str, layout: str) -> list[tuple[int, int]]:
    table = LAYOUTS[layout]
    missing = sorted({c for c in text if c not in table})
    if missing:
        raise KvmError(f"caractères impossibles à taper en disposition {layout} : {''.join(missing)!r}")
    return [tap for c in text for tap in table[c]]


def parse_combo(combo: str, layout: str) -> tuple[int, int]:
    """'ctrl+alt+del' -> (masque, code). Une lettre seule suit la disposition de la cible."""
    parts = [p for p in re.split(r"\+(?!$)", combo.strip()) if p]
    if not parts:
        raise KvmError("combinaison vide")
    mods, code = 0, 0
    for i, raw in enumerate(parts):
        p = raw.lower()
        p = MOD_ALIASES.get(p, p)
        last = i == len(parts) - 1
        if p in MOD_BITS and not (last and len(parts) == 1):
            mods |= MOD_BITS[p]
            continue
        if not last:
            raise KvmError(f"'{raw}' n'est pas un modificateur (ctrl, shift, alt, altgr, win)")
        if p in NAMED_KEYS:
            code = NAMED_KEYS[p]
        elif re.fullmatch(r"0x[0-9a-f]{1,2}", p):
            code = int(p, 16)
        elif len(raw) == 1 and raw.lower() in LAYOUTS[layout]:
            m, code = LAYOUTS[layout][raw.lower()][0]  # [0] : touche morte éventuelle
            if not raw.isalpha():
                mods |= m
        else:
            raise KvmError(f"touche inconnue : {raw}")
    return mods, code


# ---------------------------------------------------------------------------
# Liaison série
# ---------------------------------------------------------------------------
class KvmError(Exception):
    pass


class MockLink:
    """Simule la carte : permet de tester kvm.py sans matériel (KVM_PORT=mock)."""

    def __init__(self):
        self.sent: list[str] = []
        self.leds = 1
        self.power = True

    def command(self, line: str, timeout: float = 3.0) -> str:
        self.sent.append(line)
        if line.startswith("K 0 83"):  # Verr. Num.
            self.leds ^= 1
        if line.startswith("PWR "):
            ms = int(line.split()[1])
            self.power = False if ms >= 4000 else not self.power
        if line in ("PING", "STATE", "P"):
            u2 = f"OK u2 usb={int(self.power)} susp=0 leds={self.leds} proto=1"
            if line == "PING":
                return f"OK kvm328 mock | {u2}"
            if line == "STATE":
                return f"OK power={'on' if self.power else 'off'} hdd_idle_ms=120 | {u2}"
            return u2
        return "OK"

    def close(self):
        pass


class SerialLink:
    def __init__(self, port: str):
        import serial  # pyserial
        self.ser = serial.Serial(port, HOST_BAUD, timeout=0.1, dsrdtr=False, rtscts=False)
        self.ser.reset_input_buffer()

    def command(self, line: str, timeout: float = 3.0) -> str:
        self.ser.reset_input_buffer()
        self.ser.write((line + "\n").encode("ascii"))
        buf = b""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            buf += self.ser.read(256)
            if b"\n" in buf:
                return buf.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
        raise KvmError(f"pas de réponse de l'Arduino à « {line} » ({self.ser.port}) : câblage TX/RX, "
                       "GND commun, alimentation, ou mauvais port ?")

    def close(self):
        self.ser.close()


def probe_arduino():
    """Avec AMT : utilise aussi l'Arduino s'il est branché et répond (KVM_AMT_ARDUINO=no pour l'ignorer)."""
    if os.environ.get("KVM_AMT_ARDUINO", "auto").lower() in ("no", "non", "0", "false"):
        return None
    try:
        link = SerialLink(find_port())
    except Exception:  # pas d'adaptateur, plusieurs, pyserial absent, port occupé
        return None
    try:
        if link.command("PING", timeout=1.0).startswith("OK kvm328"):
            return link
    except Exception:
        pass
    link.close()
    return None


def find_port() -> str:
    from serial.tools import list_ports
    known = {0x10C4: "CP210x", 0x1A86: "CH340", 0x0403: "FTDI", 0x067B: "PL2303"}
    ports = [p for p in list_ports.comports() if p.vid in known]
    if len(ports) == 1:
        return ports[0].device
    if not ports:
        raise KvmError("aucun adaptateur USB-série (CP210x/CH340/FTDI/PL2303) trouvé ; "
                       "précise --port COMx ou KVM_PORT")
    raise KvmError("plusieurs adaptateurs : " + ", ".join(p.device for p in ports) + " ; précise --port")


class HybridLink:
    """Arduino pour le clavier et la souris, AMT pour l'alimentation (--port et --amt ensemble)."""

    def __init__(self, serial_link, amt_link):
        self.serial, self.amt = serial_link, amt_link

    def command(self, line: str, timeout: float = 3.0) -> str:
        op = line.split()[0].upper() if line.strip() else ""
        if op in ("PWR", "RST", "NMI"):
            return self.amt.command(line, timeout)
        if op == "STATE":
            st = self.amt.command("STATE", timeout)
            return st.split(" | ")[0] + " | " + self.serial.command("P", timeout) if st.startswith("OK") else st
        if op == "PING":
            return self.serial.command(line, timeout) + " | " + self.amt.command("PING", timeout)
        return self.serial.command(line, timeout)

    def snapshot(self):
        return self.amt.snapshot()

    def close(self):
        self.serial.close()
        self.amt.close()


class Kvm:
    def __init__(self, port: str | None, layout: str, verbose: bool = False,
                 power_sense: str = "led", reset_mode: str = "button", amt_cfg=None):
        explicit = port or os.environ.get("KVM_PORT")
        port = explicit or "auto"
        self.layout = layout
        self.verbose = verbose
        self.power_sense = power_sense  # led : optocoupleur sur PWR_LED ; usb : déduit de l'état USB
        self.reset_mode = reset_mode    # button : optocoupleur sur RESET_SW ; cycle : extinction forcée + rallumage
        if amt_cfg is not None:
            import amt
            self.power_sense, self.reset_mode = "led", "button"  # AMT connaît l'état et sait faire reset
            amt_link = amt.AmtLink(amt_cfg, verbose)
            if explicit:  # Arduino + AMT
                serial = MockLink() if port == "mock" else SerialLink(find_port() if port == "auto" else port)
            else:
                serial = probe_arduino()
            # Arduino présent : vrai clavier USB (BIOS, touche < >, LEDs pour alive) ; AMT : alimentation
            self.link = HybridLink(serial, amt_link) if serial else amt_link
        elif port == "mock":
            self.link = MockLink()
        else:
            self.link = SerialLink(find_port() if port == "auto" else port)

    def cmd(self, line: str, timeout: float = 3.0) -> str:
        reply = self.link.command(line, timeout)
        if self.verbose:
            print(f"> {line}\n< {reply}", file=sys.stderr)
        if not reply.startswith("OK"):
            raise KvmError(f"{line} -> {reply}")
        return reply

    # clavier
    def tap(self, mods: int, code: int, hold_ms: int = 20):
        self.cmd(f"K {mods} {code} {hold_ms}", timeout=6)

    def type_text(self, text: str, delay: float = 0.0):
        for mods, code in text_to_taps(text, self.layout):
            self.tap(mods, code)
            if delay:
                time.sleep(delay)

    # souris
    def move(self, x: int, y: int):
        self.cmd(f"M {x} {y}")

    def leds(self) -> int:
        m = re.search(r"leds=(\d+)", self.cmd("P"))
        return int(m.group(1)) if m else -1

    def state(self) -> dict:
        reply = self.cmd("STATE")
        st = {k: v for k, v in re.findall(r"(\w+)=(\S+)", reply)}
        if self.power_sense == "usb":
            # Sans LED câblée : clavier énuméré = allumée, USB suspendu = veille, sinon éteinte.
            # (Ambigu pendant quelques secondes au démarrage, avant que le BIOS n'initialise l'USB.)
            st["power_led"] = st.get("power", "-")
            if st.get("usb") == "1":
                st["power"] = "sleep" if st.get("susp") == "1" else "on"
            else:
                st["power"] = "off"
        return st

    def close(self):
        self.link.close()


# ---------------------------------------------------------------------------
# Capture vidéo (ffmpeg + DirectShow)
# ---------------------------------------------------------------------------
def snap_dir() -> Path:
    d = Path(os.environ.get("KVM_SNAPDIR") or Path(tempfile.gettempdir()) / "kvm")
    d.mkdir(parents=True, exist_ok=True)
    return d


def list_video_devices() -> list[str]:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return re.findall(r'"([^"]+)"\s+\(video\)', r.stderr)


def pick_video(name: str | None) -> str:
    name = name or os.environ.get("KVM_VIDEO")
    if name:
        return name
    devs = list_video_devices()
    capture = [d for d in devs if re.search(r"usb video|capture|hdmi|ms210|ms2130|cam link", d, re.I)]
    if capture:
        return capture[0]
    raise KvmError("dongle de capture introuvable ; périphériques vidéo : "
                   + (", ".join(devs) or "aucun") + " ; précise --video ou KVM_VIDEO")


def snap(video: str | None, out: str | None, max_width: int, size: str | None, mock: bool = False) -> Path:
    if mock and not (video or os.environ.get("KVM_VIDEO")):  # mire de test, sans dongle
        src = ["-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=10"]
    else:
        src = ["-f", "dshow", "-rtbufsize", "64M"]
        if size or os.environ.get("KVM_VIDEO_SIZE"):
            src += ["-video_size", size or os.environ["KVM_VIDEO_SIZE"]]
        src += ["-i", f"video={pick_video(video)}"]
    path = snap_path(out)
    # On jette les premières images : à l'ouverture, les dongles envoient souvent du noir/vert.
    vf = "select=gte(n\\,8)"
    if max_width:
        vf += f",scale='min({max_width},iw)':-2"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *src,
           "-vf", vf, "-frames:v", "1", "-q:v", "3", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0 or not path.exists():
        raise KvmError("capture échouée : " + (r.stderr.strip() or f"code {r.returncode}"))
    return remember_snap(path)


def snap_path(out: str | None) -> Path:
    return Path(out) if out else snap_dir() / time.strftime("snap-%Y%m%d-%H%M%S.jpg")


def snap_auto(link, a, out: str | None, mock: bool) -> Path:
    """Dongle HDMI si --video/KVM_VIDEO ; sinon KVM d'AMT, avec repli sur le dongle s'il est branché quand
    AMT n'a pas d'image (écran sur une carte graphique dédiée, que le KVM d'AMT ne voit pas)."""
    size = getattr(a, "size", None)
    if a.video or os.environ.get("KVM_VIDEO") or not hasattr(link, "snapshot"):
        return snap(a.video, out, a.max_width, size, mock)
    try:
        w, h, raw = link.snapshot()
        problem = None if any(raw) else "image entièrement noire"
    except Exception as e:  # amt.AmtError
        if type(e).__name__ != "AmtError":
            raise
        problem, raw = str(e), None
    if problem:
        try:
            dev = pick_video(None)
        except KvmError:
            if raw is None:
                raise KvmError(problem) from None
            print("ATTENTION : image AMT entièrement noire (écran en veille, cible qui démarre, ou affichage "
                  "sur une carte graphique dédiée : brancher le dongle HDMI dessus)", file=sys.stderr)
            return snap_amt(link, out, a.max_width, (w, h, raw))
        print(f"KVM AMT : {problem} ; capture par le dongle « {dev} »", file=sys.stderr)
        return snap(dev, out, a.max_width, size, mock)
    return snap_amt(link, out, a.max_width, (w, h, raw))


def snap_amt(link, out: str | None, max_width: int, shot=None) -> Path:
    """Capture par le KVM d'AMT (image RGB565 brute convertie en JPEG par ffmpeg)."""
    w, h, raw = shot or link.snapshot()
    path = snap_path(out)
    vf = f"scale='min({max_width},iw)':-2" if max_width else "null"
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo",
                        "-pix_fmt", "rgb565le", "-s", f"{w}x{h}", "-i", "-", "-vf", vf,
                        "-frames:v", "1", "-q:v", "3", str(path)], input=raw, capture_output=True, timeout=30)
    if r.returncode != 0 or not path.exists():
        raise KvmError("conversion de la capture AMT échouée : "
                       + (r.stderr.decode("utf-8", "replace").strip() or f"code {r.returncode}"))
    return remember_snap(path)


def remember_snap(path: Path) -> Path:
    # Mémorise la taille de l'image : un clic en pixels de cette image est converti en fraction
    # de l'écran, donc la réduction (--max-width) ne fausse pas les coordonnées.
    w, h = probe_size(path)
    meta = {"image": str(path), "width": w, "height": h}
    (snap_dir() / "last.json").write_text(json.dumps(meta), encoding="utf-8")
    return path


def probe_size(path: Path) -> tuple[int, int]:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    try:
        w, h = r.stdout.strip().split(",")[:2]
        return int(w), int(h)
    except ValueError:
        return 0, 0


def to_proto(x: str, y: str, screen: str | None) -> tuple[int, int]:
    """Pixels (de la dernière capture, ou --screen LxH) ou pourcentages -> 0..32767."""
    if screen:
        w, h = (int(v) for v in screen.lower().split("x"))
    else:
        last = snap_dir() / "last.json"
        meta = json.loads(last.read_text(encoding="utf-8")) if last.exists() else {}
        w, h = meta.get("width") or 1920, meta.get("height") or 1080

    def conv(v: str, size: int) -> int:
        if v.endswith("%"):
            f = float(v[:-1]) / 100
        else:
            f = float(v) / max(size - 1, 1)
        return max(0, min(PROTO_MAX, round(f * PROTO_MAX)))

    return conv(x, w), conv(y, h)


# ---------------------------------------------------------------------------
# Commandes
# ---------------------------------------------------------------------------
BUTTONS = {"left": 1, "right": 2, "middle": 4}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Pilote l'Arduino-KVM (clavier, souris, alimentation, écran).")
    ap.add_argument("--port", help="port série de l'adaptateur (défaut : KVM_PORT ou auto ; 'mock' = simulation)")
    ap.add_argument("--layout", choices=sorted(LAYOUTS), default=os.environ.get("KVM_LAYOUT", "fr"),
                    help="disposition clavier de la cible (BIOS/UEFI : us)")
    ap.add_argument("--video", help="nom DirectShow du dongle de capture (défaut : KVM_VIDEO ou auto)")
    ap.add_argument("--then-snap", type=float, metavar="S",
                    help="après l'action, attendre S secondes puis faire une capture")
    ap.add_argument("--max-width", type=int, default=1280, help="largeur max des captures (0 = native)")
    ap.add_argument("--power-sense", choices=["led", "usb"], default=os.environ.get("KVM_POWER_SENSE", "led"),
                    help="état allumé/éteint : LED d'alim câblée (led) ou déduit de l'USB (usb)")
    ap.add_argument("--reset-mode", choices=["button", "cycle"], default=os.environ.get("KVM_RESET", "button"),
                    help="reset : bouton câblé (button) ou extinction forcée + rallumage (cycle)")
    ap.add_argument("--amt", metavar="IP", default=os.environ.get("KVM_AMT_HOST"),
                    help="Intel AMT de la cible (PC vPro) au lieu de l'Arduino ; avec --port : Arduino pour "
                         "clavier/souris, AMT pour l'alimentation")
    ap.add_argument("--amt-user", default=os.environ.get("KVM_AMT_USER", "admin"))
    ap.add_argument("--amt-pass", default=os.environ.get("KVM_AMT_PASS"),
                    help="mot de passe AMT (préférer la variable KVM_AMT_PASS)")
    ap.add_argument("--amt-tls", action="store_true",
                    default=os.environ.get("KVM_AMT_TLS", "").lower() in ("1", "true", "yes", "oui"),
                    help="ports TLS 16993/16995")
    ap.add_argument("--amt-vnc-pass", default=os.environ.get("KVM_AMT_VNC_PASS"),
                    help="KVM par le port VNC 5900 avec ce mot de passe (défaut : redirection 16994)")
    ap.add_argument("-v", "--verbose", action="store_true", help="affiche les échanges série")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ping", help="vérifie la liaison 328P et 16U2")
    sub.add_parser("state", help="alimentation, activité disque, état USB/LEDs clavier")
    sub.add_parser("devices", help="liste ports série et périphériques vidéo")
    p = sub.add_parser("snap", help="capture d'écran (affiche le chemin du JPEG)")
    p.add_argument("-o", "--out")
    p.add_argument("--size", help="résolution demandée au dongle, ex. 1920x1080")

    p = sub.add_parser("key", help="appuie sur des touches/combinaisons, ex. ctrl+alt+del F8 win+r")
    p.add_argument("combos", nargs="+")
    p.add_argument("--repeat", type=int, default=1, help="répéter la séquence (ex. F8 au démarrage)")
    p.add_argument("--interval", type=float, default=0.2, help="pause entre répétitions (s)")
    p.add_argument("--hold", type=int, default=20, help="durée d'appui (ms)")

    p = sub.add_parser("type", help="tape du texte selon la disposition de la cible")
    p.add_argument("text")
    p.add_argument("--enter", action="store_true", help="appuie sur Entrée à la fin")
    p.add_argument("--delay", type=float, default=0.0, help="pause entre caractères (s)")

    p = sub.add_parser("down", help="maintient une touche ou un modificateur (ex. shift)")
    p.add_argument("key")
    p = sub.add_parser("up", help="relâche une touche")
    p.add_argument("key")
    sub.add_parser("release", help="relâche tout (clavier + souris)")

    for name, hlp in [("move", "déplace la souris"), ("click", "clique à une position")]:
        p = sub.add_parser(name, help=hlp + " (pixels de la dernière capture, ou pourcentages '50%%')")
        p.add_argument("x")
        p.add_argument("y")
        p.add_argument("--screen", help="taille de référence LxH au lieu de la dernière capture")
        if name == "click":
            p.add_argument("--button", choices=sorted(BUTTONS), default="left")
            p.add_argument("--double", action="store_true")
    p = sub.add_parser("scroll", help="molette (positif = vers le haut)")
    p.add_argument("delta", type=int)

    p = sub.add_parser("power", help="bouton d'alimentation")
    p.add_argument("action", choices=["on", "off", "press", "force-off"],
                   help="on/off : seulement si nécessaire ; press : appui bref ; force-off : appui de 6 s")
    p.add_argument("--wait", type=float, default=40.0, help="attente max du changement d'état (s)")
    sub.add_parser("reset", help="bouton reset (redémarrage à froid)")
    p = sub.add_parser("wait-power", help="attend que la machine soit on/off")
    p.add_argument("target", choices=["on", "off"])
    p.add_argument("--timeout", type=float, default=60.0)
    p = sub.add_parser("alive", help="l'OS répond-il ? (LED Verr. Num. ; avec AMT seul : réseau, curseur, SAC)")
    p.add_argument("--host", help="avec AMT : IP de Windows si elle diffère de celle d'AMT")
    sub.add_parser("wake", help="réveille la cible en veille (remote wakeup USB)")
    sub.add_parser("dfu", help="met le 16U2 en mode DFU pour le reflasher (build.ps1 dfu-16u2)")
    p = sub.add_parser("raw", help="envoie une ligne brute du protocole")
    p.add_argument("line")

    p = sub.add_parser("amt", help="Intel AMT : infos, activation du KVM, consentement, console série, NMI")
    asub = p.add_subparsers(dest="amt_cmd", required=True)
    asub.add_parser("info", help="version, alimentation, mode, état du KVM et de la redirection")
    q = asub.add_parser("setup-kvm", help="active KVM + SOL, désactive le consentement (si mode ACM)")
    q.add_argument("--vnc-pass", dest="setup_vnc_pass",
                   help="active aussi le port VNC 5900 (8 caractères exactement : maj, min, chiffre, symbole)")
    q.add_argument("--keep-consent", action="store_true", help="laisse le consentement utilisateur actif")
    q = asub.add_parser("consent", help="sans code : affiche un code sur la cible ; avec code : le valide")
    q.add_argument("code", nargs="?")
    q = asub.add_parser("sol", help="console série par le réseau : pont TCP (défaut) ou lecture")
    q.add_argument("--tcp", default="127.0.0.1:2323", help="adresse du pont pour WinDbg/PuTTY (défaut %(default)s)")
    q.add_argument("--read", type=float, metavar="S", help="lit la console pendant S secondes puis affiche")
    q.add_argument("--send", help="texte à envoyer d'abord (avec --read ; \\r = Entrée)")
    q.add_argument("--raw", action="store_true", help="garde les séquences d'échappement VT100")
    asub.add_parser("nmi", help="interruption NMI : écran bleu + dump si NMICrashDump est activé")

    # --then-snap accepté aussi après la commande (kvm.py click 960 540 --then-snap 1)
    for name, sp in sub.choices.items():
        if name not in ("devices", "snap", "amt"):
            sp.add_argument("--then-snap", type=float, metavar="S", default=argparse.SUPPRESS,
                            help="après l'action, attendre S secondes puis faire une capture")

    return ap


def amt_config(a):
    if not a.amt:
        return None
    import amt
    if not a.amt_pass:
        raise KvmError("mot de passe AMT manquant : variable KVM_AMT_PASS ou --amt-pass")
    host, _, port = a.amt.partition(":")  # hôte:port_http (tests)
    cfg = amt.AmtConfig(host, a.amt_user, a.amt_pass, a.amt_tls, a.amt_vnc_pass)
    cfg.iso_key = os.environ.get("KVM_AMT_ISO", "altcode")
    if port:
        cfg.http_port = int(port)
    return cfg


def run_amt(cfg, a) -> str:
    import amt
    if a.amt_cmd == "info":
        return "\n".join(amt.info(cfg))
    if a.amt_cmd == "setup-kvm":
        return "\n".join(amt.setup_kvm(cfg, a.setup_vnc_pass, a.keep_consent))
    if a.amt_cmd == "consent":
        return amt.consent(cfg, a.code)
    if a.amt_cmd == "nmi":
        amt.power_change_checked(amt.WsMan(cfg), amt.P_NMI, "NMI")
        return "OK NMI envoyée"
    if a.amt_cmd == "sol":
        if a.read is None:
            amt.sol_bridge(cfg, a.tcp, log=lambda m: print(m, file=sys.stderr, flush=True))
            return ""
        send = a.send.replace("\\r", "\r").replace("\\n", "\n").encode("utf-8") if a.send else None
        text = amt.sol_capture(cfg, a.read, send).decode("utf-8", "replace")
        return text if a.raw else amt.ANSI_RE.sub("", text)
    raise KvmError(f"commande AMT non gérée : {a.amt_cmd}")


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    mock = (a.port or os.environ.get("KVM_PORT")) == "mock"
    cfg = amt_config(a)
    amt_video = cfg is not None and not (a.video or os.environ.get("KVM_VIDEO"))

    if a.cmd == "amt":
        if cfg is None:
            raise KvmError("précise l'adresse AMT de la cible : --amt <IP> ou KVM_AMT_HOST")
        out = run_amt(cfg, a)
        if out:
            print(out)
        return 0

    if a.cmd == "devices":
        try:
            from serial.tools import list_ports
            for pt in list_ports.comports():
                vid = f"{pt.vid:04X}:{pt.pid:04X}" if pt.vid else "-"
                print(f"série  {pt.device:6} {vid}  {pt.description}")
        except ImportError:
            print("pyserial absent : pip install pyserial")
        for d in list_video_devices():
            print(f"vidéo  {d}")
        return 0
    if a.cmd == "snap" and not amt_video:
        print(snap(a.video, a.out, a.max_width, a.size, mock))
        return 0

    kvm = Kvm(a.port, a.layout, a.verbose, a.power_sense, a.reset_mode, cfg)
    try:
        if a.cmd == "snap":
            print(snap_auto(kvm.link, a, a.out, mock))
            return 0
        out = run(kvm, a)
        if out:
            print(out)
        if a.then_snap is not None:
            time.sleep(a.then_snap)
            print(snap_auto(kvm.link if cfg else None, a, None, mock))
    finally:
        kvm.close()
    return 0


def run(kvm: Kvm, a) -> str | None:
    if a.cmd == "ping":
        return kvm.cmd("PING")
    if a.cmd == "state":
        return kvm.cmd("STATE")
    if a.cmd == "raw":
        return kvm.link.command(a.line, timeout=20)
    if a.cmd == "key":
        combos = [parse_combo(c, kvm.layout) for c in a.combos]
        for i in range(a.repeat):
            for mods, code in combos:
                kvm.tap(mods, code, a.hold)
            if i < a.repeat - 1:
                time.sleep(a.interval)
        return "OK"
    if a.cmd == "type":
        kvm.type_text(a.text + ("\n" if a.enter else ""), a.delay)
        return "OK"
    if a.cmd in ("down", "up"):
        mods, code = parse_combo(a.key, kvm.layout)
        if mods and not code:  # modificateur seul
            code = 0xE0 + mods.bit_length() - 1
        return kvm.cmd(f"{'D' if a.cmd == 'down' else 'U'} {code}")
    if a.cmd == "release":
        return kvm.cmd("R")
    if a.cmd in ("move", "click"):
        x, y = to_proto(a.x, a.y, a.screen)
        kvm.move(x, y)
        if a.cmd == "click":
            time.sleep(0.05)
            kvm.cmd(f"C {BUTTONS[a.button]} {2 if a.double else 1}")
        return "OK"
    if a.cmd == "scroll":
        return kvm.cmd(f"W {a.delta}")
    if a.cmd == "reset":
        if kvm.reset_mode == "button":
            return kvm.cmd("RST 300", timeout=10)
        kvm.cmd("PWR 6000", timeout=11)          # extinction forcée
        wait_power(kvm, "off", 15)
        time.sleep(3)
        kvm.cmd("PWR 400", timeout=5)
        return wait_power(kvm, "on", 60) + " (reset par cycle d'alimentation)"
    if a.cmd == "wake":
        return kvm.cmd("Z")
    if a.cmd == "dfu":
        return kvm.cmd("J")
    if a.cmd == "power":
        st = kvm.state()
        before = st.get("power")
        if before == "off" and st.get("usb") == "1" and a.action in ("on", "press"):
            raise KvmError("la LED dit « éteinte » mais le clavier USB est énuméré : LED d'alim pas câblée ? "
                           "Appuyer risquerait d'éteindre la machine. Utilise --power-sense usb.")
        if a.action == "on" and before == "on":
            return "déjà allumée"
        if a.action == "off" and before == "off":
            return "déjà éteinte"
        ms = 6000 if a.action == "force-off" else 400
        kvm.cmd(f"PWR {ms}", timeout=ms / 1000 + 5)
        if a.action == "press":
            return f"OK (avant : {before})"
        want = "on" if a.action == "on" else "off"
        return wait_power(kvm, want, a.wait)
    if a.cmd == "wait-power":
        return wait_power(kvm, a.target, a.timeout)
    if a.cmd == "alive":
        before = kvm.leds()
        if before < 0 and hasattr(kvm.link, "alive"):  # AMT seul : pas de LEDs, autres signaux
            return kvm.link.alive(a.host)
        kvm.tap(0, NAMED_KEYS["numlock"])
        time.sleep(0.5)
        after = kvm.leds()
        if after != before:
            kvm.tap(0, NAMED_KEYS["numlock"])  # remet l'état initial
            return f"VIVANT : la cible a répondu (LEDs {before} -> {after})"
        return (f"PAS DE RÉPONSE : LEDs inchangées ({before}) — machine figée, BSOD en cours, "
                "éteinte, ou firmware qui ne gère pas les LEDs")
    raise KvmError(f"commande non gérée : {a.cmd}")


def wait_power(kvm: Kvm, want: str, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    while True:
        st = kvm.state().get("power")
        if st == want or (want == "on" and st in ("blink", "sleep")):
            return f"OK power={st}"
        if time.monotonic() >= deadline:
            raise KvmError(f"délai dépassé : power={st} (attendu {want}) ; "
                           + ("LED d'alim câblée ?" if kvm.power_sense == "led" else "clavier USB pas encore énuméré ?"))
        time.sleep(0.5)


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        _stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        sys.exit(main())
    except Exception as e:  # KvmError, amt.AmtError
        if type(e).__name__ not in ("KvmError", "AmtError"):
            raise
        print(f"ERREUR : {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
