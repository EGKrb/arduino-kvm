"""Tests de amt.py sans matériel : faux serveurs WS-Management (Digest), redirection (SOL/KVM) et RFB.

Le client RFB a aussi été vérifié contre le serveur VNC de QEMU (mot de passe, capture, clavier).
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import struct
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import amt  # noqa: E402
import kvm  # noqa: E402

USER, PASS, VNC = "admin", "P@ssw0rd", "Kvm#2026"


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Faux WS-Management
# ---------------------------------------------------------------------------
class FakeAmt:
    def __init__(self):
        self.power = 2
        self.graceful_ok = True
        self.kvm_state = 6
        self.redir_state = 32768
        self.listener = "false"
        self.optin = 1
        self.kvm_settings = ""
        self.calls = []

    def inst(self, cls, **fields):
        ns = amt.class_uri(cls)
        return f'<h:{cls} xmlns:h="{ns}">' + "".join(f"<h:{k}>{v}</h:{k}>" for k, v in fields.items()) + f"</h:{cls}>"

    def handle(self, action, resource, selectors, body):
        cls = resource.rsplit("/", 1)[-1]
        verb = action.rsplit("/", 1)[-1]
        self.calls.append((verb, cls, selectors, body))
        txt = lambda n: amt.find_text(body, n)
        if verb == "Get":
            if cls == "CIM_AssociatedPowerManagementService":
                return self.inst(cls, PowerState=self.power)
            if cls == "IPS_HostBasedSetupService":
                return self.inst(cls, CurrentControlMode=2)
            if cls == "CIM_KVMRedirectionSAP":
                return self.inst(cls, EnabledState=self.kvm_state)
            if cls == "IPS_KVMRedirectionSettingData":
                return self.inst(cls, Is5900PortEnabled="true" if "5900PortEnabled>true" in self.kvm_settings
                                 else "false")
            if cls == "AMT_RedirectionService":
                return self.inst(cls, CreationClassName="AMT_RedirectionService", EnabledState=self.redir_state,
                                 ListenerEnabled=self.listener, Name="Intel(r) AMT Redirection Service")
            if cls == "IPS_OptInService":
                return self.inst(cls, CanModifyOptInPolicy="true", ElementName="Intel(r) AMT OptIn Service",
                                 OptInRequired=self.optin, OptInState=0)
        if verb == "Put":
            if cls == "IPS_KVMRedirectionSettingData":
                self.kvm_settings = ET.tostring(body[0], encoding="unicode")
                return ""
            if cls == "AMT_RedirectionService":
                self.listener = txt("ListenerEnabled")
                return ""
            if cls == "IPS_OptInService":
                assert txt("ElementName"), "Put doit renvoyer l'instance complète"
                self.optin = int(txt("OptInRequired"))
                return ""
        if verb == "Enumerate":
            return f'<g:EnumerateResponse xmlns:g="{amt.NS_ENUM}"><g:EnumerationContext>c1</g:EnumerationContext>' \
                   "</g:EnumerateResponse>"
        if verb == "Pull" and cls == "CIM_SoftwareIdentity":
            items = self.inst(cls, InstanceID="Flash", VersionString="1.0") + \
                self.inst(cls, InstanceID="AMT", VersionString="11.8.50")
            return f'<g:PullResponse xmlns:g="{amt.NS_ENUM}"><g:Items>{items}</g:Items><g:EndOfSequence/>' \
                   "</g:PullResponse>"
        if verb == "RequestPowerStateChange":
            assert selectors.get("Name") == "Intel(r) AMT Power Management Service"
            assert amt.find_text(body, "ResourceURI").endswith("CIM_ComputerSystem")
            st = int(txt("PowerState"))
            rv = 0
            if st == 12 and not self.graceful_ok:
                rv = 1
            elif st in (8, 12):
                self.power = 8
            elif st in (2, 10, 11):
                self.power = 2
            return self.out(cls, verb, rv)
        if verb == "RequestStateChange":
            if cls == "CIM_KVMRedirectionSAP":
                self.kvm_state = int(txt("RequestedState"))
            else:
                self.redir_state = int(txt("RequestedState"))
            return self.out(cls, verb, 0)
        if verb == "StartOptIn":
            return self.out(cls, verb, 0)
        if verb == "SendOptInCode":
            return self.out(cls, verb, 0 if txt("OptInCode") == "123456" else 2066)
        return None

    def out(self, cls, method, rv):
        return f'<g:{method}_OUTPUT xmlns:g="{amt.class_uri(cls)}"><g:ReturnValue>{rv}</g:ReturnValue>' \
               f"</g:{method}_OUTPUT>"


def make_handler(fake):
    class H(BaseHTTPRequestHandler):
        nonce = secrets.token_hex(8)

        def log_message(self, *a):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            auth = self.headers.get("Authorization", "")
            if not self.check(auth):
                self.send_response(401)
                self.send_header("WWW-Authenticate",
                                 f'Digest realm="Digest:FAKE", nonce="{self.nonce}", stale="false", qop="auth"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            root = ET.fromstring(data)
            hdr, body = root[0], root[1]
            action = amt.find_text(hdr, "Action")
            resource = amt.find_text(hdr, "ResourceURI")
            sels = {e.get("Name"): e.text for e in hdr.iter() if amt.local(e.tag) == "Selector"}
            out = fake.handle(action, resource, sels, body)
            if out is None:
                out = (f'<a:Fault xmlns:a="{amt.NS_SOAP}"><a:Reason><a:Text>non géré : '
                       f"{action}</a:Text></a:Reason></a:Fault>")
                code = 400
            else:
                code = 200
            resp = f'<a:Envelope xmlns:a="{amt.NS_SOAP}"><a:Header/><a:Body>{out}</a:Body></a:Envelope>'.encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/soap+xml;charset=UTF-8")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def check(self, auth):
            if not auth.startswith("Digest "):
                return False
            f = dict(re.findall(r'(\w+)="?([^",]*)"?', auth[7:]))
            ha1 = md5(f"{f['username']}:{f['realm']}:{PASS}")
            ha2 = md5(f"POST:{f['uri']}")
            want = md5(f"{ha1}:{f['nonce']}:{f['nc']}:{f['cnonce']}:{f['qop']}:{ha2}")
            return f["username"] == USER and f["response"] == want

    return H


# ---------------------------------------------------------------------------
# Faux RFB et redirection
# ---------------------------------------------------------------------------
def rx(c, n):
    return amt.recv_exact(c, n)


class FakeRfb:
    def __init__(self, w=64, h=48):
        self.w, self.h = w, h
        self.keys, self.pointers = [], []
        self.pixel_format = None
        self.black = False
        self.draw_cursor = False

    def frame(self):
        # RGB565 : rouge pur à gauche, bleu à droite ; curseur blanc 3x3 si l'OS « vit »
        cx, cy = self.pointers[-1][1:] if self.pointers else (-9, -9)
        px = bytearray()
        for y in range(self.h):
            for x in range(self.w):
                v = 0xF800 if x < self.w // 2 else 0x001F
                if self.black:
                    v = 0
                elif self.draw_cursor and abs(x - cx) <= 1 and abs(y - cy) <= 1:
                    v = 0xFFFF
                px += struct.pack("<H", v)
        return bytes(px)

    def serve(self, c, password=None):
        c.sendall(b"RFB 003.008\n")
        rx(c, 12)
        c.sendall(bytes([1, 2 if password else 1]))
        rx(c, 1)
        if password:
            ch = secrets.token_bytes(16)
            c.sendall(ch)
            ok = rx(c, 16) == amt.vnc_auth_response(password, ch)
            c.sendall(struct.pack(">I", 0 if ok else 1))
            if not ok:
                c.sendall(struct.pack(">I", 6) + b"refuse")
                return
        else:
            c.sendall(struct.pack(">I", 0))
        rx(c, 1)
        c.sendall(struct.pack(">HH", self.w, self.h) + bytes(16) + struct.pack(">I", 4) + b"fake")
        while True:
            try:
                t = c.recv(1)
            except OSError:
                return
            if not t:
                return
            t = t[0]
            if t == 0:
                self.pixel_format = rx(c, 19)[3:]
            elif t == 2:
                rx(c, 1)
                rx(c, 4 * struct.unpack(">H", rx(c, 2))[0])
            elif t == 3:
                rx(c, 9)
                c.sendall(struct.pack(">BxH", 0, 1) + struct.pack(">HHHHi", 0, 0, self.w, self.h, 0) + self.frame())
            elif t == 4:
                down, sym = struct.unpack(">BxxI", rx(c, 7))
                self.keys.append((sym, down))
            elif t == 5:
                self.pointers.append(struct.unpack(">BHH", rx(c, 5)))


class FakeRedir:
    def __init__(self, rfb: FakeRfb):
        self.rfb = rfb
        self.kind = None
        self.sol_out = []
        self.ended = threading.Event()

    def serve(self, c):
        try:
            start = rx(c, 8)
            self.kind = start[4:]
            c.sendall(bytes([0x11, 0, 0, 0]) + bytes(8) + bytes([0]))
            assert rx(c, 9)[0] == 0x13
            c.sendall(bytes([0x14, 0, 0, 0, 0]) + struct.pack("<I", 2) + bytes([3, 4]))
            h = rx(c, 9)
            rx(c, struct.unpack("<I", h[5:9])[0])
            realm, nonce, qop = "Digest:FAKE", secrets.token_hex(8), "auth"
            ch = b"".join(amt._lp(s) for s in (realm, nonce, qop))
            c.sendall(bytes([0x14, 1, 0, 0, 4]) + struct.pack("<I", len(ch)) + ch)
            h = rx(c, 9)
            data = rx(c, struct.unpack("<I", h[5:9])[0])
            fields, p = [], 0
            while p < len(data):
                n = data[p]
                fields.append(data[p + 1:p + 1 + n].decode())
                p += n + 1
            user, _realm, _nonce, uri, cnonce, nc, digest, qop_ = fields
            want = md5(f"{md5(f'{user}:{realm}:{PASS}')}:{nonce}:{nc}:{cnonce}:{qop_}:{md5('POST:' + uri)}")
            if digest != want:
                c.sendall(bytes([0x14, 2, 0, 0, 4]) + struct.pack("<I", 0))
                return
            c.sendall(bytes([0x14, 0, 0, 0, 4]) + struct.pack("<I", 0))
            if self.kind == b"KVMR":
                assert rx(c, 8)[0] == 0x40
                c.sendall(bytes([0x41]) + bytes(7))
                self.rfb.serve(c)
                return
            assert rx(c, 24)[0] == 0x20
            c.sendall(bytes([0x21]) + bytes(22))
            assert rx(c, 14)[0] == 0x27
            self.sol_send(c, b"\x1b[2J\x1b[1;1HSAC>")
            while True:
                t = rx(c, 1)[0]
                if t == 0x28:
                    h = rx(c, 9)
                    data = rx(c, struct.unpack("<H", h[7:9])[0])
                    self.sol_out.append(data)
                    self.sol_send(c, data.upper())
                elif t == 0x2B:
                    rx(c, 7)
                elif t == 0x12:
                    rx(c, 3)
                    self.ended.set()
                    return
        except amt.AmtError:
            pass
        finally:
            c.close()

    @staticmethod
    def sol_send(c, data):
        c.sendall(bytes([0x2A, 0, 0, 0]) + struct.pack("<I", 0) + struct.pack("<H", len(data)) + data)


def tcp_server(handler):
    srv = socket.create_server(("127.0.0.1", 0))

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            def serve(c=c):
                try:
                    handler(c)
                finally:
                    c.close()

            threading.Thread(target=serve, daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv


# ---------------------------------------------------------------------------
class AmtTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeAmt()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.fake))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.rfb = FakeRfb()
        self.redir = FakeRedir(self.rfb)
        self.redir_srv = tcp_server(self.redir.serve)
        self.vnc_srv = tcp_server(lambda c: self.rfb.serve(c, VNC))
        self.cfg = amt.AmtConfig("127.0.0.1", USER, PASS, http_port=self.http.server_port,
                                 redir_port=self.redir_srv.getsockname()[1])
        self.tmp = tempfile.mkdtemp()
        os.environ["KVM_SNAPDIR"] = self.tmp
        os.environ["KVM_AMT_ARDUINO"] = "no"  # ne pas utiliser un vrai Arduino branché pendant les tests

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.redir_srv.close()
        self.vnc_srv.close()
        os.environ.pop("KVM_SNAPDIR", None)
        os.environ.pop("KVM_AMT_ARDUINO", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def kvm(self, cfg=None):
        return kvm.Kvm(None, "fr", amt_cfg=cfg or self.cfg)

    def run_cmd(self, k, *argv):
        return kvm.run(k, kvm.build_parser().parse_args(list(argv)))

    def test_des_vectors(self):
        self.assertEqual(amt.des_encrypt_block(bytes.fromhex("133457799BBCDFF1"),
                                               bytes.fromhex("0123456789ABCDEF")).hex(), "85e813540f0ab405")
        self.assertEqual(amt.des_encrypt_block(bytes(8), bytes(8)).hex(), "8ca64de9c1b123a7")

    def test_wrong_password(self):
        cfg = amt.AmtConfig("127.0.0.1", USER, "faux", http_port=self.http.server_port)
        with self.assertRaisesRegex(amt.AmtError, "identifiants AMT refusés"):
            amt.power_state(amt.WsMan(cfg))

    def test_soap_fault(self):
        with self.assertRaisesRegex(amt.AmtError, "AMT a refusé Get AMT_GeneralSettings : non géré"):
            amt.WsMan(self.cfg).get("AMT_GeneralSettings")

    def test_unreachable(self):
        srv = socket.create_server(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.close()
        cfg = amt.AmtConfig("127.0.0.1", USER, PASS, http_port=port)
        with self.assertRaisesRegex(amt.AmtError, "injoignable"):
            amt.power_state(amt.WsMan(cfg))

    def test_power_cycle_through_kvm_commands(self):
        k = self.kvm()
        orig = kvm.time.sleep
        kvm.time.sleep = lambda s: None
        try:
            self.assertEqual(self.run_cmd(k, "power", "on"), "déjà allumée")
            self.assertIn("power=off", self.run_cmd(k, "power", "off"))       # arrêt propre (12)
            self.assertIn("power=on", self.run_cmd(k, "power", "on"))         # 2
            self.assertIn("power=off", self.run_cmd(k, "power", "force-off"))  # 8
            self.run_cmd(k, "power", "on")
            self.run_cmd(k, "reset")                                          # 10
        finally:
            kvm.time.sleep = orig
        states = [amt.find_text(b, "PowerState") for v, _c, _s, b in self.fake.calls
                  if v == "RequestPowerStateChange"]
        self.assertEqual(states, ["12", "2", "8", "2", "10"])
        st = k.state()
        self.assertEqual((st["power"], st["usb"], st["leds"]), ("on", "1", "-1"))

    def test_graceful_refused(self):
        self.fake.graceful_ok = False
        k = self.kvm()
        with self.assertRaisesRegex(kvm.KvmError, "force-off"):
            self.run_cmd(k, "power", "off")
        self.assertEqual(self.fake.power, 2)

    @staticmethod
    def closed_port():
        srv = socket.create_server(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.close()
        return port

    def test_alive_network(self):
        srv = socket.create_server(("127.0.0.1", 0))
        k = self.kvm()
        out = k.link.alive(ports=(srv.getsockname()[1], self.closed_port()), use_sol=False)
        srv.close()
        k.close()
        self.assertTrue(out.startswith("VIVANT"), out)
        self.assertIn("connexions réseau", out)

    def test_alive_cursor(self):
        self.rfb.draw_cursor = True
        k = self.kvm()
        out = k.link.alive(ports=(), use_sol=False)
        k.close()
        self.assertTrue(out.startswith("VIVANT : le curseur suit la souris"), out)

    def test_alive_sac(self):
        k = self.kvm()
        out = k.link.alive(ports=(), use_sol=True)
        k.close()
        self.assertIn("la console SAC du noyau répond", out)

    def test_alive_frozen_and_off(self):
        k = self.kvm()
        out = k.link.alive(ports=(self.closed_port(),), use_sol=False)
        self.assertTrue(out.startswith("PAS DE RÉPONSE"), out)
        self.assertIn("curseur ne bouge pas", out)
        self.fake.power = 8
        self.assertTrue(k.link.alive().startswith("ÉTEINTE"))
        k.close()

    def test_iso_key_keysym_mode(self):
        cfg = amt.AmtConfig("127.0.0.1", USER, PASS, http_port=self.http.server_port,
                            redir_port=self.redir_srv.getsockname()[1], iso_key="keysym")
        k = self.kvm(cfg)
        self.run_cmd(k, "type", "<>")
        k.close()
        self.assertEqual([s for s, d in self.rfb.keys if d], [ord("<"), 0xFFE1, ord(">")])

    def test_snap_black_fallback(self):
        self.rfb.black = True
        k = self.kvm()
        a = kvm.build_parser().parse_args(["snap"])
        calls = []
        orig_pick, orig_snap = kvm.pick_video, kvm.snap
        kvm.pick_video = lambda name: "Fake HDMI"
        kvm.snap = lambda video, out, mw, size, mock=False: calls.append(video) or Path("dongle.jpg")
        try:
            self.assertEqual(kvm.snap_auto(k.link, a, None, False), Path("dongle.jpg"))
            self.assertEqual(calls, ["Fake HDMI"])
            kvm.pick_video = lambda name: (_ for _ in ()).throw(kvm.KvmError("aucun dongle"))
            path = kvm.snap_auto(k.link, a, None, False)   # pas de dongle : image noire quand même
            self.assertTrue(path.exists())
        finally:
            kvm.pick_video, kvm.snap = orig_pick, orig_snap
            k.close()

    def test_info_setup_consent(self):
        out = "\n".join(amt.info(self.cfg))
        self.assertIn("11.8.50", out)
        self.assertIn("administrateur (ACM)", out)
        self.assertIn("activé, en attente", out)
        res = amt.setup_kvm(self.cfg, VNC, keep_consent=False)
        self.assertEqual(self.fake.kvm_state, 2)
        self.assertEqual((self.fake.redir_state, self.fake.listener), (32771, "true"))
        self.assertIn(f"RFBPassword>{VNC}<", self.fake.kvm_settings)
        self.assertIn("Is5900PortEnabled>true<", self.fake.kvm_settings)
        self.assertEqual(self.fake.optin, 0)
        self.assertIn("consentement utilisateur désactivé", res)
        out = "\n".join(amt.info(self.cfg))
        self.assertIn("port VNC 5900 : oui", out)
        self.assertIn("consentement : aucun", out)
        with self.assertRaisesRegex(amt.AmtError, "8 caractères"):
            amt.setup_kvm(self.cfg, "court", keep_consent=False)
        self.assertIn("code de consentement", amt.consent(self.cfg, None))
        self.assertIn("accordé", amt.consent(self.cfg, "123456"))
        with self.assertRaises(amt.AmtError):
            amt.consent(self.cfg, "1")

    def check_kvm_session(self, k):
        self.run_cmd(k, "key", "ctrl+alt+del")
        self.run_cmd(k, "type", "Ab1<")
        self.run_cmd(k, "click", "50%", "100%", "--button", "right")
        self.run_cmd(k, "scroll", "-2")
        path = kvm.snap_amt(k.link, None, 1280)
        k.close()
        meta = json.loads((Path(self.tmp) / "last.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["width"], meta["height"]), (64, 48))
        self.assertTrue(path.exists())
        downs = [s for s, d in self.rfb.keys if d]
        # ctrl+alt+del ; AZERTY « A » = Maj + touche Q(US) -> keysym 'Q' ; « b » ; « 1 » = Maj + '&' -> '!'
        self.assertEqual(downs[:3], [0xFFE3, 0xFFE9, 0xFFFF])
        self.assertEqual(downs[3:7], [0xFFE1, ord("Q"), ord("b"), 0xFFE1])
        self.assertEqual(downs[7], ord("!"))
        # « < » (touche ISO) -> Alt + 0 6 0 du pavé numérique
        self.assertEqual(downs[8:], [0xFFE9, 0xFFB0, 0xFFB6, 0xFFB0])
        self.assertEqual(sorted(s for s, d in self.rfb.keys if d), sorted(s for s, d in self.rfb.keys if not d))
        # clic droit (RFB bit 2) en bas au milieu, puis 2 crans de molette vers le bas (bit 4)
        self.assertIn((4, 32, 47), self.rfb.pointers)
        self.assertEqual([m for m, _x, _y in self.rfb.pointers].count(16), 2)
        self.assertEqual(self.rfb.pixel_format[:4], bytes([16, 16, 0, 1]))

    def test_kvm_over_redirection(self):
        self.check_kvm_session(self.kvm())
        self.assertEqual(self.redir.kind, b"KVMR")

    def test_kvm_over_vnc_port(self):
        cfg = amt.AmtConfig("127.0.0.1", USER, PASS, vnc_password=VNC, http_port=self.http.server_port,
                            vnc_port=self.vnc_srv.getsockname()[1])
        self.check_kvm_session(self.kvm(cfg))
        cfg.vnc_password = "Mauvais1"
        with self.assertRaisesRegex(kvm.KvmError, "mot de passe VNC refusé"):
            self.run_cmd(self.kvm(cfg), "key", "enter")

    def test_snapshot_colors(self):
        k = self.kvm()
        path = kvm.snap_amt(k.link, str(Path(self.tmp) / "s.png"), 0)
        k.close()
        import subprocess
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                             capture_output=True).stdout
        self.assertEqual(raw[:3], bytes([255, 0, 0]))           # gauche : rouge
        self.assertEqual(raw[63 * 3:64 * 3], bytes([0, 0, 255]))  # droite : bleu

    def test_sol_capture(self):
        out = amt.sol_capture(self.cfg, 0.5, b"cmd\r")
        self.assertEqual(self.redir.kind, b"SOL ")
        self.assertEqual(self.redir.sol_out, [b"cmd\r"])
        self.assertTrue(self.redir.ended.wait(2))
        text = amt.ANSI_RE.sub("", out.decode())
        self.assertEqual(text, "SAC>CMD\r")

    def test_sol_bridge(self):
        port = socket.create_server(("127.0.0.1", 0))
        addr = port.getsockname()
        port.close()
        logs = []
        threading.Thread(target=amt.sol_bridge, args=(self.cfg, f"{addr[0]}:{addr[1]}", logs.append),
                         daemon=True).start()
        for _ in range(50):
            try:
                c = socket.create_connection(addr, timeout=5)
                break
            except OSError:
                threading.Event().wait(0.05)
        got = b""
        while b"SAC>" not in got:
            got += c.recv(100)
        c.sendall(b"hello")
        while b"HELLO" not in got:
            got += c.recv(100)
        c.close()
        self.assertTrue(self.redir.ended.wait(3))
        self.assertIn(b"hello", b"".join(self.redir.sol_out))


if __name__ == "__main__":
    unittest.main()
