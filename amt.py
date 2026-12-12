"""amt.py - Intel AMT (vPro) pour kvm.py : la carte mère de la cible sert elle-même de KVM.

  * alimentation et état (WS-Management, port 16992 / 16993 en TLS) ;
  * écran, clavier, souris (KVM d'AMT = serveur RFB/VNC), soit par le port de redirection
    16994/16995 avec les identifiants AMT, soit par le port VNC standard 5900 (mot de passe RFB) ;
  * console série par le réseau (Serial-over-LAN), avec un pont TCP pour WinDbg/PuTTY.

AmtLink parle le même protocole texte que l'Arduino (PING, STATE, PWR, RST, K, D, U, R, M, B, C, W...),
donc toutes les commandes de kvm.py fonctionnent sans changement avec --amt.
Bibliothèque standard uniquement.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import select
import socket
import ssl
import struct
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from xml.sax.saxutils import escape as xesc

PROTO_MAX = 32767


class AmtError(Exception):
    pass


@dataclass
class AmtConfig:
    host: str
    user: str = "admin"
    password: str = ""
    tls: bool = False
    vnc_password: str | None = None  # si défini : KVM par le port 5900 au lieu de la redirection
    http_port: int | None = None     # surcharges (tests)
    redir_port: int | None = None
    vnc_port: int = 5900
    iso_key: str = "altcode"         # touche < > : altcode (Alt+060/062, Windows) ou keysym (« less »)

    @property
    def wsman_url(self) -> str:
        port = self.http_port or (16993 if self.tls else 16992)
        return f"{'https' if self.tls else 'http'}://{self.host}:{port}/wsman"

    @property
    def redirection_port(self) -> int:
        return self.redir_port or (16995 if self.tls else 16994)


def _tls_context() -> ssl.SSLContext:
    # Les certificats AMT sont auto-signés : pas de vérification (réseau local de débogage).
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# ---------------------------------------------------------------------------
# WS-Management
# ---------------------------------------------------------------------------
NS_SOAP = "http://www.w3.org/2003/05/soap-envelope"
NS_WSA = "http://schemas.xmlsoap.org/ws/2004/08/addressing"
NS_WSMAN = "http://schemas.dmtf.org/wbem/wsman/1/wsman.xsd"
NS_ENUM = "http://schemas.xmlsoap.org/ws/2004/09/enumeration"
ANON = NS_WSA + "/role/anonymous"
CIM = "http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/"
AMT_NS = "http://intel.com/wbem/wscim/1/amt-schema/1/"
IPS = "http://intel.com/wbem/wscim/1/ips-schema/1/"
A_GET = "http://schemas.xmlsoap.org/ws/2004/09/transfer/Get"
A_PUT = "http://schemas.xmlsoap.org/ws/2004/09/transfer/Put"
A_ENUM = NS_ENUM + "/Enumerate"
A_PULL = NS_ENUM + "/Pull"


def class_uri(cls: str) -> str:
    if cls.startswith("CIM_"):
        return CIM + cls
    if cls.startswith("AMT_"):
        return AMT_NS + cls
    if cls.startswith("IPS_"):
        return IPS + cls
    raise ValueError(cls)


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_text(el: ET.Element | None, name: str) -> str | None:
    if el is None:
        return None
    for e in el.iter():
        if local(e.tag) == name:
            return (e.text or "").strip()
    return None


class WsMan:
    def __init__(self, cfg: AmtConfig, timeout: float = 20):
        self.cfg = cfg
        self.url = cfg.wsman_url
        self.timeout = timeout
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, self.url, cfg.user, cfg.password)
        handlers: list = [urllib.request.HTTPDigestAuthHandler(mgr)]
        if cfg.tls:
            handlers.append(urllib.request.HTTPSHandler(context=_tls_context()))
        self.opener = urllib.request.build_opener(*handlers)

    def call(self, action: str, resource: str, body: str = "",
             selectors: dict[str, str] | None = None) -> ET.Element:
        sel = ""
        if selectors:
            sel = "<w:SelectorSet>" + "".join(
                f'<w:Selector Name="{xesc(k)}">{xesc(v)}</w:Selector>' for k, v in selectors.items()
            ) + "</w:SelectorSet>"
        env = (
            f'<?xml version="1.0" encoding="utf-8"?>'
            f'<Envelope xmlns="{NS_SOAP}" xmlns:a="{NS_WSA}" xmlns:w="{NS_WSMAN}"><Header>'
            f"<a:Action>{action}</a:Action><a:To>{xesc(self.url)}</a:To>"
            f"<w:ResourceURI>{resource}</w:ResourceURI>"
            f"<a:MessageID>uuid:{uuid.uuid4()}</a:MessageID>"
            f"<a:ReplyTo><a:Address>{ANON}</a:Address></a:ReplyTo>"
            f"<w:OperationTimeout>PT60S</w:OperationTimeout>{sel}</Header>"
            f"<Body>{body}</Body></Envelope>"
        )
        req = urllib.request.Request(self.url, data=env.encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/soap+xml;charset=UTF-8"})
        what = f"{action.rsplit('/', 1)[-1]} {resource.rsplit('/', 1)[-1]}"
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            data = e.read() if e.fp else b""
            e.close()
            if e.code == 401:
                raise AmtError(f"identifiants AMT refusés par {self.cfg.host} (utilisateur {self.cfg.user!r}) ; "
                               "vérifie --amt-user/--amt-pass ou KVM_AMT_USER/KVM_AMT_PASS") from None
            if not data:
                raise AmtError(f"{what} : HTTP {e.code} {e.reason}") from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise AmtError(f"AMT injoignable ({self.url}) : {reason} ; AMT activé dans le MEBx, câble réseau "
                           "sur la carte réseau Intel de la carte mère, bonne adresse IP ?") from None
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            raise AmtError(f"{what} : réponse illisible ({data[:120]!r})") from None
        body_el = root.find(f"{{{NS_SOAP}}}Body")
        if body_el is None:
            raise AmtError(f"{what} : réponse SOAP sans corps")
        fault = body_el.find(f"{{{NS_SOAP}}}Fault")
        if fault is not None:
            text = " ".join(t.strip() for t in fault.itertext() if t.strip())
            raise AmtError(f"AMT a refusé {what} : {text}")
        return body_el

    def get(self, cls: str, selectors: dict[str, str] | None = None) -> ET.Element:
        body = self.call(A_GET, class_uri(cls), selectors=selectors)
        if not len(body):
            raise AmtError(f"Get {cls} : réponse vide")
        return body[0]

    def enumerate(self, cls: str) -> list[ET.Element]:
        uri = class_uri(cls)
        body = self.call(A_ENUM, uri, f'<Enumerate xmlns="{NS_ENUM}" />')
        ctx = find_text(body, "EnumerationContext")
        items: list[ET.Element] = []
        for _ in range(100):
            if not ctx:
                break
            body = self.call(A_PULL, uri,
                             f'<Pull xmlns="{NS_ENUM}"><EnumerationContext>{xesc(ctx)}</EnumerationContext>'
                             "<MaxElements>999</MaxElements><MaxCharacters>99999</MaxCharacters></Pull>")
            for e in body.iter():
                if local(e.tag) == "Items":
                    items.extend(list(e))
                    break
            if any(local(e.tag) == "EndOfSequence" for e in body.iter()):
                break
            ctx = find_text(body, "EnumerationContext")
        return items

    def put(self, cls: str, instance_xml: str, selectors: dict[str, str] | None = None) -> ET.Element:
        return self.call(A_PUT, class_uri(cls), instance_xml, selectors)

    def put_modified(self, cls: str, changes: dict[str, str]) -> None:
        """Get + modification de quelques champs + Put (les autres champs restent inchangés)."""
        inst = self.get(cls)
        for name, value in changes.items():
            for e in inst:
                if local(e.tag) == name:
                    e.text = value
                    break
            else:
                ns = inst.tag[1:].split("}")[0]
                new = ET.Element(f"{{{ns}}}{name}")
                new.text = value
                # schémas AMT : champs dans l'ordre alphabétique
                pos = next((i for i, e in enumerate(inst) if local(e.tag) > name), len(inst))
                inst.insert(pos, new)
        ns = inst.tag[1:].split("}")[0]
        ET.register_namespace("h", ns)
        self.put(cls, ET.tostring(inst, encoding="unicode"))

    def invoke(self, cls: str, method: str, params: str = "",
               selectors: dict[str, str] | None = None) -> tuple[int, ET.Element]:
        uri = class_uri(cls)
        body = self.call(f"{uri}/{method}", uri, f'<h:{method}_INPUT xmlns:h="{uri}">{params}</h:{method}_INPUT>',
                         selectors)
        rv = find_text(body, "ReturnValue")
        return (int(rv) if rv and rv.lstrip("-").isdigit() else 0), body


# ---------------------------------------------------------------------------
# Alimentation
# ---------------------------------------------------------------------------
# CIM_PowerManagementService.RequestPowerStateChange
P_ON, P_CYCLE, P_OFF, P_RESET, P_NMI, P_OFF_GRACEFUL = 2, 5, 8, 10, 11, 12
POWER_NAMES = {2: "on", 3: "sleep", 4: "sleep", 5: "off", 6: "off", 7: "off", 8: "off", 9: "off",
               10: "on", 12: "off", 13: "off"}  # 7 = veille prolongée (S4)
POWER_LABELS = {2: "allumée (S0)", 3: "veille (S3)", 4: "veille profonde", 6: "éteinte (arrêt forcé)",
                7: "veille prolongée (S4)", 8: "éteinte (S5)", 9: "éteinte", 13: "éteinte"}
POWER_SELECTORS = {
    "CreationClassName": "CIM_PowerManagementService",
    "Name": "Intel(r) AMT Power Management Service",
    "SystemCreationClassName": "CIM_ComputerSystem",
    "SystemName": "Intel(r) AMT",
}
RETURN_CODES = {0: "succès", 1: "non pris en charge", 2: "erreur inconnue", 3: "délai dépassé", 4: "échec",
                5: "paramètre invalide", 6: "en cours d'utilisation", 4096: "travail lancé"}


def power_state(ws: WsMan) -> int:
    try:
        inst = ws.get("CIM_AssociatedPowerManagementService")
    except AmtError:
        items = ws.enumerate("CIM_AssociatedPowerManagementService")
        inst = items[0] if items else None
    ps = find_text(inst, "PowerState")
    if not ps or not ps.isdigit():
        raise AmtError("état d'alimentation absent de la réponse AMT")
    return int(ps)


def power_change(ws: WsMan, state: int) -> int:
    params = (
        f"<h:PowerState>{state}</h:PowerState><h:ManagedElement>"
        f"<a:Address>{ANON}</a:Address><a:ReferenceParameters>"
        f"<w:ResourceURI>{CIM}CIM_ComputerSystem</w:ResourceURI><w:SelectorSet>"
        '<w:Selector Name="CreationClassName">CIM_ComputerSystem</w:Selector>'
        '<w:Selector Name="Name">ManagedSystem</w:Selector>'
        "</w:SelectorSet></a:ReferenceParameters></h:ManagedElement>"
    )
    rv, _ = ws.invoke("CIM_PowerManagementService", "RequestPowerStateChange", params, POWER_SELECTORS)
    return rv


def power_change_checked(ws: WsMan, state: int, what: str) -> None:
    rv = power_change(ws, state)
    if rv != 0:
        raise AmtError(f"{what} refusé par AMT : code {rv} ({RETURN_CODES.get(rv, '?')})")


# ---------------------------------------------------------------------------
# DES (authentification VNC uniquement : 2 blocs par connexion)
# ---------------------------------------------------------------------------
_IP = [58, 50, 42, 34, 26, 18, 10, 2, 60, 52, 44, 36, 28, 20, 12, 4, 62, 54, 46, 38, 30, 22, 14, 6,
       64, 56, 48, 40, 32, 24, 16, 8, 57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3,
       61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7]
_FP = [40, 8, 48, 16, 56, 24, 64, 32, 39, 7, 47, 15, 55, 23, 63, 31, 38, 6, 46, 14, 54, 22, 62, 30,
       37, 5, 45, 13, 53, 21, 61, 29, 36, 4, 44, 12, 52, 20, 60, 28, 35, 3, 43, 11, 51, 19, 59, 27,
       34, 2, 42, 10, 50, 18, 58, 26, 33, 1, 41, 9, 49, 17, 57, 25]
_E = [32, 1, 2, 3, 4, 5, 4, 5, 6, 7, 8, 9, 8, 9, 10, 11, 12, 13, 12, 13, 14, 15, 16, 17,
      16, 17, 18, 19, 20, 21, 20, 21, 22, 23, 24, 25, 24, 25, 26, 27, 28, 29, 28, 29, 30, 31, 32, 1]
_P = [16, 7, 20, 21, 29, 12, 28, 17, 1, 15, 23, 26, 5, 18, 31, 10,
      2, 8, 24, 14, 32, 27, 3, 9, 19, 13, 30, 6, 22, 11, 4, 25]
_PC1 = [57, 49, 41, 33, 25, 17, 9, 1, 58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35, 27, 19, 11, 3,
        60, 52, 44, 36, 63, 55, 47, 39, 31, 23, 15, 7, 62, 54, 46, 38, 30, 22, 14, 6, 61, 53, 45, 37,
        29, 21, 13, 5, 28, 20, 12, 4]
_PC2 = [14, 17, 11, 24, 1, 5, 3, 28, 15, 6, 21, 10, 23, 19, 12, 4, 26, 8, 16, 7, 27, 20, 13, 2,
        41, 52, 31, 37, 47, 55, 30, 40, 51, 45, 33, 48, 44, 49, 39, 56, 34, 53, 46, 42, 50, 36, 29, 32]
_SHIFTS = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
_SBOX = [
    [14, 4, 13, 1, 2, 15, 11, 8, 3, 10, 6, 12, 5, 9, 0, 7, 0, 15, 7, 4, 14, 2, 13, 1, 10, 6, 12, 11, 9, 5, 3, 8,
     4, 1, 14, 8, 13, 6, 2, 11, 15, 12, 9, 7, 3, 10, 5, 0, 15, 12, 8, 2, 4, 9, 1, 7, 5, 11, 3, 14, 10, 0, 6, 13],
    [15, 1, 8, 14, 6, 11, 3, 4, 9, 7, 2, 13, 12, 0, 5, 10, 3, 13, 4, 7, 15, 2, 8, 14, 12, 0, 1, 10, 6, 9, 11, 5,
     0, 14, 7, 11, 10, 4, 13, 1, 5, 8, 12, 6, 9, 3, 2, 15, 13, 8, 10, 1, 3, 15, 4, 2, 11, 6, 7, 12, 0, 5, 14, 9],
    [10, 0, 9, 14, 6, 3, 15, 5, 1, 13, 12, 7, 11, 4, 2, 8, 13, 7, 0, 9, 3, 4, 6, 10, 2, 8, 5, 14, 12, 11, 15, 1,
     13, 6, 4, 9, 8, 15, 3, 0, 11, 1, 2, 12, 5, 10, 14, 7, 1, 10, 13, 0, 6, 9, 8, 7, 4, 15, 14, 3, 11, 5, 2, 12],
    [7, 13, 14, 3, 0, 6, 9, 10, 1, 2, 8, 5, 11, 12, 4, 15, 13, 8, 11, 5, 6, 15, 0, 3, 4, 7, 2, 12, 1, 10, 14, 9,
     10, 6, 9, 0, 12, 11, 7, 13, 15, 1, 3, 14, 5, 2, 8, 4, 3, 15, 0, 6, 10, 1, 13, 8, 9, 4, 5, 11, 12, 7, 2, 14],
    [2, 12, 4, 1, 7, 10, 11, 6, 8, 5, 3, 15, 13, 0, 14, 9, 14, 11, 2, 12, 4, 7, 13, 1, 5, 0, 15, 10, 3, 9, 8, 6,
     4, 2, 1, 11, 10, 13, 7, 8, 15, 9, 12, 5, 6, 3, 0, 14, 11, 8, 12, 7, 1, 14, 2, 13, 6, 15, 0, 9, 10, 4, 5, 3],
    [12, 1, 10, 15, 9, 2, 6, 8, 0, 13, 3, 4, 14, 7, 5, 11, 10, 15, 4, 2, 7, 12, 9, 5, 6, 1, 13, 14, 0, 11, 3, 8,
     9, 14, 15, 5, 2, 8, 12, 3, 7, 0, 4, 10, 1, 13, 11, 6, 4, 3, 2, 12, 9, 5, 15, 10, 11, 14, 1, 7, 6, 0, 8, 13],
    [4, 11, 2, 14, 15, 0, 8, 13, 3, 12, 9, 7, 5, 10, 6, 1, 13, 0, 11, 7, 4, 9, 1, 10, 14, 3, 5, 12, 2, 15, 8, 6,
     1, 4, 11, 13, 12, 3, 7, 14, 10, 15, 6, 8, 0, 5, 9, 2, 6, 11, 13, 8, 1, 4, 10, 7, 9, 5, 0, 15, 14, 2, 3, 12],
    [13, 2, 8, 4, 6, 15, 11, 1, 10, 9, 3, 14, 5, 0, 12, 7, 1, 15, 13, 8, 10, 3, 7, 4, 12, 5, 6, 11, 0, 14, 9, 2,
     7, 11, 4, 1, 9, 12, 14, 2, 0, 6, 10, 13, 15, 3, 5, 8, 2, 1, 14, 7, 4, 10, 8, 13, 15, 12, 9, 0, 3, 5, 6, 11],
]


def _bits(data: bytes) -> list[int]:
    return [(b >> (7 - i)) & 1 for b in data for i in range(8)]


def _perm(bits: list[int], table: list[int]) -> list[int]:
    return [bits[i - 1] for i in table]


def des_encrypt_block(key: bytes, block: bytes) -> bytes:
    k = _perm(_bits(key), _PC1)
    c, d = k[:28], k[28:]
    subkeys = []
    for s in _SHIFTS:
        c, d = c[s:] + c[:s], d[s:] + d[:s]
        subkeys.append(_perm(c + d, _PC2))
    b = _perm(_bits(block), _IP)
    left, right = b[:32], b[32:]
    for sk in subkeys:
        x = [e ^ k_ for e, k_ in zip(_perm(right, _E), sk)]
        out: list[int] = []
        for i in range(8):
            chunk = x[6 * i:6 * i + 6]
            row = chunk[0] * 2 + chunk[5]
            col = chunk[1] * 8 + chunk[2] * 4 + chunk[3] * 2 + chunk[4]
            v = _SBOX[i][row * 16 + col]
            out += [(v >> 3) & 1, (v >> 2) & 1, (v >> 1) & 1, v & 1]
        f = _perm(out, _P)
        left, right = right, [l_ ^ f_ for l_, f_ in zip(left, f)]
    bits = _perm(right + left, _FP)
    return bytes(sum(bits[8 * i + j] << (7 - j) for j in range(8)) for i in range(8))


def vnc_auth_response(password: str, challenge: bytes) -> bytes:
    key = (password.encode("latin-1", "replace") + b"\0" * 8)[:8]
    key = bytes(int(f"{b:08b}"[::-1], 2) for b in key)  # VNC : bits de chaque octet inversés
    return des_encrypt_block(key, challenge[:8]) + des_encrypt_block(key, challenge[8:16])


# ---------------------------------------------------------------------------
# Sockets
# ---------------------------------------------------------------------------
def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        r = sock.recv_into(view[got:], n - got)
        if not r:
            raise AmtError("connexion fermée par AMT")
        got += r
    return bytes(buf)


def connect(host: str, port: int, tls: bool, timeout: float = 10) -> socket.socket:
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        raise AmtError(f"connexion à {host}:{port} impossible : {e}") from None
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if tls:
        sock = _tls_context().wrap_socket(sock, server_hostname=host)
    return sock


# ---------------------------------------------------------------------------
# Protocole de redirection AMT (SOL et KVM, ports 16994/16995)
# ---------------------------------------------------------------------------
REDIR_SOL, REDIR_KVM = b"SOL ", b"KVMR"
AUTH_URI = "/RedirectionService"


def _md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _lp(s: str) -> bytes:  # chaîne préfixée par sa longueur (1 octet)
    b = s.encode("utf-8")
    return bytes([len(b)]) + b


def redir_open(cfg: AmtConfig, kind: bytes) -> socket.socket:
    sock = connect(cfg.host, cfg.redirection_port, cfg.tls)
    try:
        sock.sendall(bytes([0x10, 0x01 if kind == REDIR_KVM else 0x00, 0, 0]) + kind)
        head = recv_exact(sock, 4)
        if head[0] != 0x11:
            raise AmtError(f"réponse de redirection inattendue (0x{head[0]:02x})")
        if head[1] != 0:
            raise AmtError(f"session {kind.decode().strip()} refusée par AMT (statut {head[1]}) : "
                           "redirection désactivée ? (kvm.py amt setup-kvm)")
        rest = recv_exact(sock, 9)
        recv_exact(sock, rest[8])  # données OEM
        sock.sendall(bytes([0x13, 0, 0, 0, 0, 0, 0, 0, 0]))  # quelles authentifications ?
        user = cfg.user
        for _ in range(4):
            h = recv_exact(sock, 9)
            if h[0] != 0x14:
                raise AmtError(f"réponse d'authentification inattendue (0x{h[0]:02x})")
            status, atype = h[1], h[4]
            data = recv_exact(sock, struct.unpack("<I", h[5:9])[0])
            if atype == 0:  # liste des méthodes proposées
                if 4 in data or 3 in data:
                    t = 4 if 4 in data else 3
                    payload = _lp(user) + b"\0\0"
                elif 1 in data:
                    t = 1
                    payload = _lp(user) + _lp(cfg.password)
                else:
                    raise AmtError(f"aucune méthode d'authentification connue proposée : {list(data)}")
                sock.sendall(bytes([0x13, 0, 0, 0, t]) + struct.pack("<I", len(payload)) + payload)
            elif atype in (3, 4) and status == 1:  # défi Digest
                fields, p = [], 0
                for _i in range(3 if atype == 4 else 2):
                    n = data[p]
                    fields.append(data[p + 1:p + 1 + n].decode("utf-8", "replace"))
                    p += n + 1
                realm, nonce = fields[0], fields[1]
                qop = fields[2] if atype == 4 else ""
                cnonce, nc = secrets.token_hex(16), "00000002"
                extra = f"{nc}:{cnonce}:{qop}:" if atype == 4 else ""
                digest = _md5(f"{_md5(f'{user}:{realm}:{cfg.password}')}:{nonce}:{extra}{_md5('POST:' + AUTH_URI)}")
                payload = b"".join(_lp(s) for s in (user, realm, nonce, AUTH_URI, cnonce, nc, digest))
                if atype == 4:
                    payload += _lp(qop)
                sock.sendall(bytes([0x13, 0, 0, 0, atype]) + struct.pack("<I", len(payload)) + payload)
            elif status == 0:
                return sock
            else:
                raise AmtError("identifiants AMT refusés par le service de redirection")
        raise AmtError("authentification de redirection : trop d'échanges")
    except BaseException:
        sock.close()
        raise


def redir_kvm(cfg: AmtConfig) -> socket.socket:
    sock = redir_open(cfg, REDIR_KVM)
    sock.sendall(bytes([0x40, 0, 0, 0, 0, 0, 0, 0]))
    r = recv_exact(sock, 8)
    if r[0] != 0x41:
        sock.close()
        raise AmtError(f"démarrage du KVM refusé (0x{r[0]:02x}) : KVM désactivé ou consentement requis ?")
    return sock  # la suite est du RFB brut


class Sol:
    """Session Serial-over-LAN : octets du port COM virtuel AMT de la cible (115200 bauds côté cible)."""

    def __init__(self, cfg: AmtConfig):
        self.sock = redir_open(cfg, REDIR_SOL)
        self.seq = 0
        self.buf = b""
        # tampon TX max, délais TX/RX (ms), battement de cœur désactivé
        self._msg(0x20, struct.pack("<HHHHHHI", 10000, 100, 0, 10000, 100, 0, 0))
        while True:
            t = recv_exact(self.sock, 1)[0]
            if t == 0x21:
                recv_exact(self.sock, 22)
                break
            self._skip(t)
        self._msg(0x27, bytes([0, 0, 0x1B, 0, 0, 0]))
        self.last_keepalive = time.monotonic()
        self.sock.settimeout(None)

    def _msg(self, t: int, payload: bytes = b"") -> None:
        self.sock.sendall(bytes([t, 0, 0, 0]) + struct.pack("<I", self.seq) + payload)
        self.seq += 1

    def _skip(self, t: int) -> None:
        sizes = {0x29: 9, 0x2B: 7, 0x21: 22}
        if t == 0x2A:
            h = recv_exact(self.sock, 9)
            recv_exact(self.sock, struct.unpack("<H", h[7:9])[0])
        elif t in sizes:
            recv_exact(self.sock, sizes[t])
        else:
            raise AmtError(f"message SOL inconnu 0x{t:02x}")

    def send(self, data: bytes) -> None:
        for i in range(0, len(data), 1000):
            chunk = data[i:i + 1000]
            self._msg(0x28, struct.pack("<H", len(chunk)) + chunk)

    def keepalive(self) -> None:
        if time.monotonic() - self.last_keepalive >= 2:
            self._msg(0x2B)
            self.last_keepalive = time.monotonic()

    def fileno(self) -> int:
        return self.sock.fileno()

    def pending(self) -> bool:  # données déjà déchiffrées par TLS (invisibles pour select)
        return hasattr(self.sock, "pending") and self.sock.pending() > 0

    def read(self) -> bytes:
        """Lit ce qui est arrivé (bloquant si rien) et renvoie les octets série."""
        chunk = self.sock.recv(65536)
        if not chunk:
            raise AmtError("session SOL fermée par AMT")
        self.buf += chunk
        out = bytearray()
        while self.buf:
            t = self.buf[0]
            if t == 0x2A:
                if len(self.buf) < 10:
                    break
                n = 10 + struct.unpack("<H", self.buf[8:10])[0]
                if len(self.buf) < n:
                    break
                out += self.buf[10:n]
            elif t in (0x29, 0x2B, 0x21):
                n = {0x29: 10, 0x2B: 8, 0x21: 23}[t]
                if len(self.buf) < n:
                    break
            else:
                raise AmtError(f"message SOL inconnu 0x{t:02x}")
            self.buf = self.buf[n:]
        return bytes(out)

    def close(self) -> None:
        try:
            self.sock.sendall(bytes([0x12, 0, 0, 0]))  # fin de session de redirection
        except OSError:
            pass
        self.sock.close()


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][0-9A-Za-z]|\x1b[=>78]")


def sol_capture(cfg: AmtConfig, seconds: float, send: bytes | None = None) -> bytes:
    sol = Sol(cfg)
    try:
        if send:
            sol.send(send)
        out = bytearray()
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            sol.keepalive()
            if sol.pending() or select.select([sol], [], [], min(left, 1.0))[0]:
                out += sol.read()
        return bytes(out)
    finally:
        sol.close()


def sol_bridge(cfg: AmtConfig, listen: str, log=print) -> None:
    """Pont TCP <-> SOL : un client à la fois (WinDbg en com:port=IP,ipport=N, PuTTY en Raw...)."""
    host, _, port = listen.rpartition(":")
    srv = socket.create_server((host or "127.0.0.1", int(port)))
    log(f"pont SOL prêt sur {host or '127.0.0.1'}:{port} (Ctrl+C pour arrêter)")
    try:
        while True:
            client, addr = srv.accept()
            log(f"client {addr[0]}:{addr[1]} connecté ; ouverture de la session SOL")
            sol = Sol(cfg)
            try:
                while True:
                    sol.keepalive()
                    ready = [sol] if sol.pending() else select.select([client, sol], [], [], 1.0)[0]
                    if sol in ready:
                        data = sol.read()
                        if data:
                            client.sendall(data)
                    if client in ready:
                        data = client.recv(4096)
                        if not data:
                            break
                        sol.send(data)
            except (OSError, AmtError) as e:
                log(f"session terminée : {e}")
            finally:
                sol.close()
                client.close()
                log("client déconnecté")
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# RFB (VNC) : écran, clavier, souris
# ---------------------------------------------------------------------------
class Rfb:
    def __init__(self, sock: socket.socket, password: str | None = None):
        self.s = sock
        ver = recv_exact(sock, 12)
        m = re.fullmatch(rb"RFB (\d{3})\.(\d{3})\n", ver)
        if not m:
            raise AmtError(f"serveur KVM inattendu : {ver!r}")
        major, minor = int(m.group(1)), int(m.group(2))
        v = 8 if (major, minor) >= (3, 8) else 7 if (major, minor) >= (3, 7) else 3
        sock.sendall(b"RFB 003.%03d\n" % v)
        if v == 3:
            types = [struct.unpack(">I", recv_exact(sock, 4))[0]]
            if types[0] == 0:
                raise AmtError("KVM refusé : " + self._reason())
        else:
            n = recv_exact(sock, 1)[0]
            if n == 0:
                raise AmtError("KVM refusé : " + self._reason())
            types = list(recv_exact(sock, n))
        if 1 in types:
            chosen = 1
        elif 2 in types:
            chosen = 2
        else:
            raise AmtError(f"sécurité RFB non gérée : {types}")
        if v != 3:
            sock.sendall(bytes([chosen]))
        if chosen == 2:
            if not password:
                raise AmtError("le KVM demande le mot de passe VNC (--amt-vnc-pass ou KVM_AMT_VNC_PASS)")
            sock.sendall(vnc_auth_response(password, recv_exact(sock, 16)))
        if chosen == 2 or v == 8:
            if struct.unpack(">I", recv_exact(sock, 4))[0] != 0:
                reason = self._reason() if v == 8 else ""
                raise AmtError("mot de passe VNC refusé" + (f" : {reason}" if reason else ""))
        sock.sendall(b"\x01")  # session partagée
        self.width, self.height = struct.unpack(">HH", recv_exact(sock, 4))
        recv_exact(sock, 16)  # format de pixel du serveur
        self.name = recv_exact(sock, struct.unpack(">I", recv_exact(sock, 4))[0]).decode("utf-8", "replace")
        # 16 bits RGB565 petit-boutiste : géré par AMT et par ffmpeg (rgb565le)
        sock.sendall(struct.pack(">B3xBBBBHHHBBB3x", 0, 16, 16, 0, 1, 31, 63, 31, 11, 5, 0))
        sock.sendall(struct.pack(">BxHi", 2, 1, 0))  # encodage Raw uniquement
        self.fb = bytearray(self.width * self.height * 2)

    def _reason(self) -> str:
        n = struct.unpack(">I", recv_exact(self.s, 4))[0]
        return recv_exact(self.s, n).decode("utf-8", "replace")

    def snapshot(self) -> bytes:
        """Image complète en RGB565 petit-boutiste (width*height*2 octets)."""
        self.s.settimeout(20)
        self.s.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, self.width, self.height))
        while True:
            t = recv_exact(self.s, 1)[0]
            if t == 0:
                recv_exact(self.s, 1)
                for _ in range(struct.unpack(">H", recv_exact(self.s, 2))[0]):
                    x, y, w, h, enc = struct.unpack(">HHHHi", recv_exact(self.s, 12))
                    if enc == -223:  # nouvelle taille d'écran
                        self.width, self.height = w, h
                        self.fb = bytearray(w * h * 2)
                        continue
                    if enc != 0:
                        raise AmtError(f"encodage RFB inattendu : {enc}")
                    data = recv_exact(self.s, w * h * 2)
                    for row in range(h):
                        o = ((y + row) * self.width + x) * 2
                        self.fb[o:o + w * 2] = data[row * w * 2:(row + 1) * w * 2]
                return bytes(self.fb)
            if t == 1:  # palette
                recv_exact(self.s, 3)
                recv_exact(self.s, 6 * struct.unpack(">H", recv_exact(self.s, 2))[0])
            elif t == 2:  # sonnerie
                pass
            elif t == 3:  # presse-papiers
                recv_exact(self.s, 3)
                recv_exact(self.s, struct.unpack(">I", recv_exact(self.s, 4))[0])
            else:
                raise AmtError(f"message RFB inattendu : {t}")

    def key(self, keysym: int, down: bool) -> None:
        self.s.sendall(struct.pack(">BBxxI", 4, int(down), keysym))

    def pointer(self, mask: int, x: int, y: int) -> None:
        self.s.sendall(struct.pack(">BBHH", 5, mask, x, y))

    def close(self) -> None:
        self.s.close()


# Usage HID -> keysym X11 de la touche sur un clavier US. AMT (comme QEMU) retraduit le keysym en
# code de touche selon une disposition US : on retrouve donc la touche physique voulue, et la
# disposition de la cible (AZERTY...) s'applique ensuite normalement.
HID_TO_KEYSYM: dict[int, int] = {0x04 + i: ord("a") + i for i in range(26)}
HID_TO_KEYSYM.update({0x1E + i: ord("1") + i for i in range(9)})
HID_TO_KEYSYM.update({
    0x27: ord("0"), 0x28: 0xFF0D, 0x29: 0xFF1B, 0x2A: 0xFF08, 0x2B: 0xFF09, 0x2C: 0x20,
    0x2D: ord("-"), 0x2E: ord("="), 0x2F: ord("["), 0x30: ord("]"), 0x31: ord("\\"), 0x32: ord("\\"),
    0x33: ord(";"), 0x34: ord("'"), 0x35: ord("`"), 0x36: ord(","), 0x37: ord("."), 0x38: ord("/"),
    0x39: 0xFFE5, 0x46: 0xFF61, 0x47: 0xFF14, 0x48: 0xFF13, 0x49: 0xFF63, 0x4A: 0xFF50, 0x4B: 0xFF55,
    0x4C: 0xFFFF, 0x4D: 0xFF57, 0x4E: 0xFF56, 0x4F: 0xFF53, 0x50: 0xFF51, 0x51: 0xFF54, 0x52: 0xFF52,
    0x53: 0xFF7F, 0x54: 0xFFAF, 0x55: 0xFFAA, 0x56: 0xFFAD, 0x57: 0xFFAB, 0x58: 0xFF8D, 0x62: 0xFFB0,
    0x63: 0xFFAE, 0x65: 0xFF67,
    0xE0: 0xFFE3, 0xE1: 0xFFE1, 0xE2: 0xFFE9, 0xE3: 0xFFEB,  # Ctrl, Maj, Alt, Win gauches
    0xE4: 0xFFE4, 0xE5: 0xFFE2, 0xE6: 0xFFEA, 0xE7: 0xFFEC,  # droits (Alt droit = AltGr)
})
HID_TO_KEYSYM.update({0x3A + i: 0xFFBE + i for i in range(12)})   # F1..F12
HID_TO_KEYSYM.update({0x68 + i: 0xFFCA + i for i in range(12)})   # F13..F24
HID_TO_KEYSYM.update({0x59 + i: 0xFFB1 + i for i in range(9)})    # pavé 1..9
# Keysym produit avec Maj sur un clavier US : les clients VNC envoient « H » et non « h » quand Maj
# est enfoncée, et les serveurs s'en servent pour synchroniser Verr. Maj (sinon « H » sort en « h »).
HID_SHIFTED: dict[int, int] = {0x04 + i: ord("A") + i for i in range(26)}
HID_SHIFTED.update({0x1E + i: ord(c) for i, c in enumerate("!@#$%^&*()")})
HID_SHIFTED.update({u: ord(c) for u, c in zip([0x2D, 0x2E, 0x2F, 0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37, 0x38],
                                               "_+{}||:\"~<>?")})
ISO_KEY = 0x64  # touche < > des claviers européens : absente d'un clavier US
HID_TO_KEYSYM[ISO_KEY], HID_SHIFTED[ISO_KEY] = ord("<"), ord(">")  # mode iso_key=keysym
OS_PORTS = (445, 3389, 135, 5985, 22)  # partage de fichiers, bureau à distance, RPC, WinRM, SSH


def tcp_probe(host: str, ports=OS_PORTS, timeout: float = 1.0) -> list[int]:
    """Ports qui acceptent une connexion (en parallèle). AMT n'écoute sur aucun : une réponse vient de l'OS."""
    import threading
    found: list[int] = []

    def one(port: int) -> None:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                found.append(port)
        except OSError:
            pass

    threads = [threading.Thread(target=one, args=(p,), daemon=True) for p in ports]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 0.5)
    return sorted(found)


def region(raw: bytes, width: int, height: int, x: int, y: int, half: int = 24) -> bytes:
    """Carré de (2*half)² pixels autour de (x, y) dans une image RGB565."""
    x0, x1 = max(0, x - half), min(width, x + half)
    return b"".join(raw[(row * width + x0) * 2:(row * width + x1) * 2]
                    for row in range(max(0, y - half), min(height, y + half)))


class AmtLink:
    """Même interface que SerialLink (command(line) -> 'OK ...' / 'ERR ...')."""

    def __init__(self, cfg: AmtConfig, verbose: bool = False):
        self.cfg = cfg
        self.ws = WsMan(cfg)
        self.verbose = verbose
        self._rfb: Rfb | None = None
        self.held: dict[int, int] = {}  # usage HID -> keysym envoyé à l'appui
        self.buttons = 0
        self.pos = (0, 0)

    # --- KVM ---
    @property
    def rfb(self) -> Rfb:
        if self._rfb is None:
            try:
                if self.cfg.vnc_password:
                    sock = connect(self.cfg.host, self.cfg.vnc_port, False)
                else:
                    sock = redir_kvm(self.cfg)
                try:
                    self._rfb = Rfb(sock, self.cfg.vnc_password)
                except BaseException:
                    sock.close()
                    raise
            except AmtError as e:
                raise AmtError(f"KVM AMT indisponible : {e} (KVM activé ? `kvm.py amt setup-kvm` ; "
                               "écran branché sur la sortie vidéo de la carte mère, pas sur une carte graphique ?)"
                               ) from None
        return self._rfb

    def snapshot(self) -> tuple[int, int, bytes]:
        rfb = self.rfb
        for attempt in range(3):
            raw = rfb.snapshot()
            if rfb.width == 0 or rfb.height == 0:
                raise AmtError("le KVM ne renvoie pas d'image (cible éteinte ?)")
            if any(raw) or attempt == 2:
                return rfb.width, rfb.height, raw
            time.sleep(0.5)  # première image parfois noire à l'ouverture de session
        raise AssertionError

    def _key(self, usage: int, down: bool) -> None:
        if down:
            sym = HID_TO_KEYSYM.get(usage)
            if sym is None:
                raise AmtError(f"touche 0x{usage:02x} impossible à envoyer par le KVM AMT")
            if (0xE1 in self.held or 0xE5 in self.held) and usage in HID_SHIFTED:
                sym = HID_SHIFTED[usage]
            self.held[usage] = sym
        else:
            sym = self.held.pop(usage, None) or HID_TO_KEYSYM.get(usage)
            if sym is None:
                return
        self.rfb.key(sym, down)

    def _tap(self, mods: int, code: int, hold_ms: int) -> None:
        if code == ISO_KEY and mods & ~0x22 == 0 and self.cfg.iso_key == "altcode":
            # Pas d'équivalent sur clavier US : code Alt Windows (Alt+060 '<', Alt+062 '>').
            self._key(0xE2, True)
            for d in "060" if not mods else "062":
                usage = 0x62 if d == "0" else 0x58 + int(d)
                self._key(usage, True)
                self._key(usage, False)
            self._key(0xE2, False)
            return
        mod_usages = [0xE0 + i for i in range(8) if mods >> i & 1]
        for u in mod_usages:
            self._key(u, True)
        if code:
            self._key(code, True)
            time.sleep(max(hold_ms, 10) / 1000)
            self._key(code, False)
        for u in reversed(mod_usages):
            self._key(u, False)

    def _to_px(self, x: int, y: int) -> tuple[int, int]:
        r = self.rfb
        return (round(x * (r.width - 1) / PROTO_MAX), round(y * (r.height - 1) / PROTO_MAX))

    def alive(self, os_host: str | None = None, ports=OS_PORTS, use_sol: bool = True) -> str:
        """« L'OS répond-il ? » sans les LEDs du clavier : réseau, curseur à l'écran, console SAC."""
        ps, name = self.power()
        if name != "on":
            return f"ÉTEINTE ou en veille : {POWER_LABELS.get(ps, ps)} (état AMT {ps})"
        found: list[str] = []
        notes: list[str] = []
        open_ports = tcp_probe(os_host or self.cfg.host, ports) if ports else []
        if open_ports:
            found.append(f"l'OS accepte des connexions réseau (port {', '.join(map(str, open_ports))})")
        elif ports:
            notes.append("aucun port réseau de l'OS ouvert (" + ", ".join(map(str, ports)) + ")")
        self_changing = False
        try:
            w, h, s1 = self.snapshot()
            time.sleep(1.0)
            s2 = self.snapshot()[2]
            self_changing = s1 != s2
            # Le curseur suit-il la souris ? (Windows le dessine : figé = il ne bouge plus)
            p1, p2 = (w // 2, h // 2), (w // 2 + w // 8, h // 2 + h // 8)
            shots = []
            for p in (p1, p2):
                self.rfb.pointer(self.buttons, *p)
                time.sleep(0.4)
                shots.append(self.snapshot()[2])
            self.pos = p2
            moved = any(region(shots[0], w, h, *p) != region(shots[1], w, h, *p) for p in (p1, p2))
            if moved:
                found.append("le curseur suit la souris")
            else:
                notes.append("le curseur ne bouge pas à l'écran")
        except AmtError as e:
            notes.append(f"écran indisponible ({e})")
        if not found and use_sol:
            try:
                text = ANSI_RE.sub("", sol_capture(self.cfg, 2.0, b"\r").decode("utf-8", "replace")).strip()
                if "SAC>" in text:
                    found.append("la console SAC du noyau répond")
                elif text:
                    found.append(f"la console série répond : {text[-60:]!r}")
                else:
                    notes.append("console série muette (SAC non activé ?)")
            except (AmtError, OSError) as e:
                notes.append(f"console série indisponible ({e})")
        if found:
            return "VIVANT : " + " ; ".join(found)
        if self_changing:
            return ("ÉCRAN ACTIF : l'image change toute seule (horloge, animation, ou progression d'un écran "
                    "bleu) mais rien ne répond : " + " ; ".join(notes))
        return ("PAS DE RÉPONSE : " + " ; ".join(notes) + " — machine figée, ou aucun signal exploitable : "
                "activer SAC (bcdedit /ems on) ou le partage de fichiers rend ce test fiable")

    @staticmethod
    def _rfb_mask(hid_mask: int) -> int:  # HID gauche/droit/milieu -> RFB gauche/milieu/droit
        return (hid_mask & 1) | (hid_mask & 4) >> 1 | (hid_mask & 2) << 1

    # --- alimentation ---
    def power(self) -> tuple[int, str]:
        ps = power_state(self.ws)
        return ps, POWER_NAMES.get(ps, "on")

    def _u2(self, name: str) -> str:
        usb = int(name in ("on", "sleep"))
        return f"OK u2 usb={usb} susp={int(name == 'sleep')} leds=-1 proto=amt"

    # --- protocole ---
    def command(self, line: str, timeout: float = 3.0) -> str:
        try:
            return self._command(line.split())
        except AmtError as e:
            return f"ERR {e}"
        except (ValueError, IndexError):
            return f"ERR syntaxe : {line}"
        except OSError as e:
            self._rfb = None
            return f"ERR liaison AMT coupée : {e}"

    def _command(self, w: list[str]) -> str:
        op, args = w[0].upper(), [int(x) for x in w[1:] if re.fullmatch(r"-?\d+", x)]
        if op == "PING":
            _, name = self.power()
            try:
                kvm = f"OK kvm {self.rfb.width}x{self.rfb.height}"
            except AmtError as e:
                kvm = f"kvm indisponible : {e}"
            return f"OK amt {self.cfg.host} power={name} | {kvm}"
        if op in ("STATE", "P"):
            ps, name = self.power()
            if op == "P":
                return self._u2(name)
            return f"OK power={name} amt_power_state={ps} hdd_idle_ms=-1 | {self._u2(name)}"
        if op == "PWR":
            ms = args[0] if args else 400
            ps, name = self.power()
            if ms >= 4000:
                power_change_checked(self.ws, P_OFF, "arrêt forcé")
            elif name == "on":
                rv = power_change(self.ws, P_OFF_GRACEFUL)
                if rv != 0:
                    return (f"ERR arrêt propre refusé par AMT (code {rv}) : il faut AMT 9+ et le pilote Intel ME "
                            "dans Windows ; sinon « power force-off »")
            else:
                power_change_checked(self.ws, P_ON, "allumage")
            return "OK"
        if op == "RST":
            power_change_checked(self.ws, P_RESET, "reset")
            return "OK"
        if op == "NMI":
            power_change_checked(self.ws, P_NMI, "NMI")
            return "OK"
        if op == "Z":
            _, name = self.power()
            if name == "sleep":
                power_change_checked(self.ws, P_ON, "réveil")
            return "OK"
        if op == "J":
            return "ERR pas de 16U2 avec AMT"
        if op == "K":
            mods, code = args[0], args[1]
            self._tap(mods, code, args[2] if len(args) > 2 else 20)
            return "OK"
        if op in ("D", "U"):
            self._key(args[0], op == "D")
            return "OK"
        if op == "R":
            for u in list(self.held):
                self._key(u, False)
            self.buttons = 0
            if self._rfb:
                self.rfb.pointer(0, *self.pos)
            return "OK"
        if op == "M":
            self.pos = self._to_px(args[0], args[1])
            self.rfb.pointer(self.buttons, *self.pos)
            return "OK"
        if op == "B":
            self.buttons = self._rfb_mask(args[0])
            self.rfb.pointer(self.buttons, *self.pos)
            return "OK"
        if op == "C":
            mask, n = self._rfb_mask(args[0]), args[1] if len(args) > 1 else 1
            for _ in range(n):
                self.rfb.pointer(self.buttons | mask, *self.pos)
                time.sleep(0.03)
                self.rfb.pointer(self.buttons, *self.pos)
                time.sleep(0.06)
            return "OK"
        if op == "W":
            bit = 8 if args[0] > 0 else 16  # boutons 4 (haut) / 5 (bas)
            for _ in range(abs(args[0])):
                self.rfb.pointer(self.buttons | bit, *self.pos)
                self.rfb.pointer(self.buttons, *self.pos)
                time.sleep(0.02)
            return "OK"
        return f"ERR commande inconnue avec AMT : {op}"

    def close(self) -> None:
        if self._rfb:
            self._rfb.close()
            self._rfb = None


# ---------------------------------------------------------------------------
# Administration (kvm.py amt ...)
# ---------------------------------------------------------------------------
KVM_STATES = {2: "activé", 3: "désactivé", 6: "activé, en attente de connexion"}
REDIR_STATES = {32768: "SOL et IDER désactivés", 32769: "IDER seul", 32770: "SOL seul", 32771: "SOL et IDER"}
OPTIN = {0: "aucun", 1: "pour le KVM", 4294967295: "pour toute redirection"}


def info(cfg: AmtConfig) -> list[str]:
    ws = WsMan(cfg)
    out = [f"AMT sur {cfg.host} ({'TLS' if cfg.tls else 'HTTP'})"]

    def attempt(label: str, fn):
        try:
            out.append(f"{label} : {fn()}")
        except AmtError as e:
            out.append(f"{label} : ? ({e})")

    def version():
        for it in ws.enumerate("CIM_SoftwareIdentity"):
            if find_text(it, "InstanceID") == "AMT":
                return find_text(it, "VersionString")
        return "?"

    def power():
        ps = power_state(ws)
        return f"{POWER_LABELS.get(ps, ps)} [{ps}]"

    def mode():
        m = find_text(ws.get("IPS_HostBasedSetupService"), "CurrentControlMode")
        return {"1": "client (CCM : consentement obligatoire pour le KVM)",
                "2": "administrateur (ACM)"}.get(m or "", m)

    def kvm():
        st = int(find_text(ws.get("CIM_KVMRedirectionSAP"), "EnabledState") or 0)
        s = ws.get("IPS_KVMRedirectionSettingData")
        return (f"{KVM_STATES.get(st, st)} ; port VNC 5900 : "
                f"{'oui' if find_text(s, 'Is5900PortEnabled') == 'true' else 'non'}")

    def redir():
        r = ws.get("AMT_RedirectionService")
        st = int(find_text(r, "EnabledState") or 0)
        return f"{REDIR_STATES.get(st, st)} ; écoute : {'oui' if find_text(r, 'ListenerEnabled') == 'true' else 'non'}"

    def consent():
        v = int(find_text(ws.get("IPS_OptInService"), "OptInRequired") or 0)
        return OPTIN.get(v, v)

    attempt("version", version)
    attempt("alimentation", power)
    attempt("mode", mode)
    attempt("KVM", kvm)
    attempt("redirection", redir)
    attempt("consentement", consent)
    return out


def setup_kvm(cfg: AmtConfig, vnc_password: str | None, keep_consent: bool) -> list[str]:
    ws = WsMan(cfg)
    out = []
    rv, _ = ws.invoke("AMT_RedirectionService", "RequestStateChange", "<h:RequestedState>32771</h:RequestedState>")
    ws.put_modified("AMT_RedirectionService", {"ListenerEnabled": "true"})
    out.append(f"redirection SOL + IDER activée (code {rv})")
    if vnc_password is not None and not re.fullmatch(r"(?=.*[a-z])(?=.*[A-Z])(?=.*\d)(?=.*[^\w\s]).{8}",
                                                     vnc_password):
        raise AmtError("le mot de passe VNC d'AMT doit faire exactement 8 caractères, avec minuscule, "
                       "majuscule, chiffre et symbole (ex. Kvm#2026)")
    s = IPS + "IPS_KVMRedirectionSettingData"
    fields = [("ElementName", "Intel(r) KVM Redirection Settings"),
              ("InstanceID", "Intel(r) KVM Redirection Settings"),
              ("Is5900PortEnabled", "true" if vnc_password else "false"),
              ("OptInPolicy", "true" if keep_consent else "false")]
    if vnc_password:
        fields.append(("RFBPassword", vnc_password))
    fields.append(("SessionTimeout", "0"))
    ws.put("IPS_KVMRedirectionSettingData",
           f'<h:IPS_KVMRedirectionSettingData xmlns:h="{s}">'
           + "".join(f"<h:{k}>{xesc(v)}</h:{k}>" for k, v in fields)
           + "</h:IPS_KVMRedirectionSettingData>")
    out.append("port VNC 5900 " + ("activé" if vnc_password else "désactivé (KVM par la redirection 16994)"))
    rv, _ = ws.invoke("CIM_KVMRedirectionSAP", "RequestStateChange", "<h:RequestedState>2</h:RequestedState>")
    out.append(f"KVM activé (code {rv})")
    if not keep_consent:
        try:
            ws.put_modified("IPS_OptInService", {"OptInRequired": "0"})
            out.append("consentement utilisateur désactivé")
        except AmtError as e:
            out.append(f"consentement toujours requis ({e}) : en mode client (CCM) c'est imposé ; "
                       "utilise `kvm.py amt consent` à chaque session")
    return out


def consent(cfg: AmtConfig, code: str | None) -> str:
    ws = WsMan(cfg)
    if code is None:
        rv, _ = ws.invoke("IPS_OptInService", "StartOptIn")
        if rv != 0:
            raise AmtError(f"demande de consentement refusée (code {rv})")
        return ("code de consentement affiché sur l'écran de la cible : lis-le (snap avec le dongle HDMI) "
                "puis `kvm.py amt consent <code>`")
    rv, _ = ws.invoke("IPS_OptInService", "SendOptInCode", f"<h:OptInCode>{int(code)}</h:OptInCode>")
    if rv != 0:
        raise AmtError(f"code refusé (code {rv})")
    return "consentement accordé : le KVM est utilisable"
