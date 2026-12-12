/*
  kvm_16u2 : côté USB de l'Arduino-KVM (ATmega16U2 de l'Uno R3, flashé par DFU).

  Le 16U2 se présente au PC à déboguer comme :
    - un clavier "boot" (BootKeyboard) : fonctionne dans le BIOS/UEFI et sous l'OS ;
    - une souris absolue (AbsoluteMouse) : clic à des coordonnées exactes.
  Il reçoit ses ordres du 328P par Serial1 (pistes de la carte, broches 0/1 du 328P).

  À compiler AVEC -DCDC_DISABLED (voir build.ps1) : le 16U2 n'a que 4 endpoints en plus
  de l'EP0 ; le port série USB (3 endpoints) + clavier boot + souris n'y tiennent pas.
  Pour le reflasher : build.ps1 dfu-16u2 (passage en DFU automatique, voir plus bas).

  Protocole (une ligne ASCII par commande, nombres décimaux, réponse "OK ..." ou "ERR ...") :
    P                    état : usb configuré, suspendu, LEDs clavier, protocole boot/report
    K <mods> <code> [ms] appui bref : modificateurs (masque E0..E7) + touche (usage HID, 0 = aucune)
    D <code>             maintenir une touche (E0..E7 = modificateurs)
    U <code>             relâcher une touche
    R                    tout relâcher (clavier + souris)
    M <x> <y>            souris absolue, x/y de 0 à 32767 (coin haut-gauche -> bas-droit)
    B <masque>           boutons maintenus (1 gauche, 2 droit, 4 milieu ; 0 = relâcher)
    C <masque> <n>       n clics
    W <delta>            molette (-127..127, positif = vers le haut)
    Z                    réveiller l'hôte (remote wakeup) s'il est en veille
    J                    passer en mode DFU (mise à jour du 16U2 par l'USB)

  Mode DFU sans toucher la carte : depuis le PC où l'Uno est branché, basculer Verr. Défil.
  (Scroll Lock) au moins 8 fois en moins de 3 s (build.ps1 le fait) -> le 16U2 saute dans son
  bootloader DFU d'usine (0x3000), qui n'est jamais effacé : on peut toujours revenir en arrière.
*/
#include <HID-Project.h>
#include <util/delay.h>

#define LINK_BAUD 57600
#define LINE_MAX 40

static char line[LINE_MAX];
static uint8_t lineLen = 0;
static bool lineOverflow = false;
static int16_t mouseX = 0, mouseY = 0;  // dernière position (repère de l'API : -32768..32767)

void setup() {
  Serial1.begin(LINK_BAUD);
  BootKeyboard.begin();
  AbsoluteMouse.begin();
}

// Lit un entier décimal signé ; renvoie false s'il n'y en a pas.
static bool readNum(char *&p, long &out) {
  while (*p == ' ') p++;
  bool neg = false;
  if (*p == '-') { neg = true; p++; }
  if (*p < '0' || *p > '9') return false;
  long v = 0;
  while (*p >= '0' && *p <= '9') { v = v * 10 + (*p - '0'); p++; }
  out = neg ? -v : v;
  return true;
}

static void ok() { Serial1.print(F("OK\n")); }
static void err(const __FlashStringHelper *msg) {
  Serial1.print(F("ERR "));
  Serial1.print(msg);
  Serial1.print('\n');
}

static bool usbReady() {
  if (!USBDevice.configured()) { err(F("usb non configure (cible eteinte ?)")); return false; }
  return true;
}

static void pressMods(uint8_t mods) {
  for (uint8_t i = 0; i < 8; i++)
    if (mods & (1 << i)) BootKeyboard.press(KeyboardKeycode(KEY_LEFT_CTRL + i));
}

// Saute dans le bootloader DFU d'usine du 16U2 (secteur de boot de 4 Ko à 0x3000).
static void jumpToDfu() {
  cli();
  UDCON |= (1 << DETACH);    // l'hôte voit une déconnexion
  USBCON &= ~(1 << USBE);    // contrôleur USB coupé (le bootloader le réinitialise)
  PLLCSR = 0;
  UCSR1B = 0;                // Serial1
  TIMSK0 = 0; TCCR0A = 0; TCCR0B = 0;  // timer de millis()
  EIMSK = 0;
  _delay_ms(250);
  asm volatile("jmp 0x3000");
}

// Déclencheur par les LEDs clavier : 8 bascules de Verr. Défil. en moins de 3 s.
static void checkDfuTrigger() {
  static uint8_t lastScroll = 0xFF, toggles = 0;
  static unsigned long firstToggle = 0;
  uint8_t scroll = BootKeyboard.getLeds() & LED_SCROLL_LOCK;
  if (lastScroll == 0xFF) { lastScroll = scroll; return; }
  if (scroll == lastScroll) return;
  lastScroll = scroll;
  unsigned long now = millis();
  if (toggles == 0 || now - firstToggle > 3000) { toggles = 0; firstToggle = now; }
  if (++toggles >= 8) jumpToDfu();
}

static void handle(char *s) {
  char c = s[0];
  char *p = s + 1;
  long a, b, n;

  switch (c) {
    case 'P':
      Serial1.print(F("OK u2 usb="));
      Serial1.print(USBDevice.configured() ? 1 : 0);
      Serial1.print(F(" susp="));
      Serial1.print(USBDevice.isSuspended() ? 1 : 0);
      Serial1.print(F(" leds="));
      Serial1.print(BootKeyboard.getLeds());
      Serial1.print(F(" proto="));
      Serial1.print(BootKeyboard.getProtocol());  // 0 = boot (BIOS), 1 = report (OS)
      Serial1.print('\n');
      return;

    case 'Z':
      BootKeyboard.wakeupHost();
      ok();
      return;

    case 'J':
      Serial1.print(F("OK dfu\n"));
      Serial1.flush();
      jumpToDfu();
      return;

    case 'K': {
      if (!readNum(p, a) || !readNum(p, b)) { err(F("usage: K mods code [ms]")); return; }
      long hold = 20;
      readNum(p, hold);
      if (hold < 5) hold = 5;
      if (hold > 2000) hold = 2000;
      if (!usbReady()) return;
      pressMods((uint8_t)a);
      if (b > 0 && b < 256) BootKeyboard.press(KeyboardKeycode((uint8_t)b));
      delay(hold);
      BootKeyboard.releaseAll();
      delay(8);
      ok();
      return;
    }

    case 'D':
    case 'U':
      if (!readNum(p, a) || a <= 0 || a > 255) { err(F("usage: D|U code")); return; }
      if (!usbReady()) return;
      if (c == 'D') BootKeyboard.press(KeyboardKeycode((uint8_t)a));
      else BootKeyboard.release(KeyboardKeycode((uint8_t)a));
      ok();
      return;

    case 'R':
      BootKeyboard.releaseAll();
      AbsoluteMouse.releaseAll();
      ok();
      return;

    case 'M':
      if (!readNum(p, a) || !readNum(p, b)) { err(F("usage: M x y")); return; }
      if (a < 0) a = 0;
      if (a > 32767) a = 32767;
      if (b < 0) b = 0;
      if (b > 32767) b = 32767;
      if (!usbReady()) return;
      mouseX = (int16_t)(a * 2 - 32768);  // 0..32767 -> -32768..32766 (l'API recentre en 0..32767)
      mouseY = (int16_t)(b * 2 - 32768);
      AbsoluteMouse.moveTo(mouseX, mouseY);
      ok();
      return;

    case 'B':
      if (!readNum(p, a)) { err(F("usage: B masque")); return; }
      if (!usbReady()) return;
      AbsoluteMouse.release(0x07 & ~(uint8_t)a);
      if (a & 0x07) AbsoluteMouse.press((uint8_t)a & 0x07);
      ok();
      return;

    case 'C':
      if (!readNum(p, a)) { err(F("usage: C masque [n]")); return; }
      n = 1;
      readNum(p, n);
      if (n < 1) n = 1;
      if (n > 5) n = 5;
      if (!usbReady()) return;
      while (n--) {
        AbsoluteMouse.press((uint8_t)a & 0x07);
        delay(40);
        AbsoluteMouse.release((uint8_t)a & 0x07);
        if (n) delay(80);
      }
      ok();
      return;

    case 'W':
      if (!readNum(p, a)) { err(F("usage: W delta")); return; }
      if (a < -127) a = -127;
      if (a > 127) a = 127;
      if (!usbReady()) return;
      AbsoluteMouse.moveTo(mouseX, mouseY, (signed char)a);
      ok();
      return;

    default:
      err(F("commande inconnue"));
  }
}

void loop() {
  checkDfuTrigger();
  while (Serial1.available()) {
    char ch = Serial1.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      if (lineOverflow) err(F("ligne trop longue"));
      else if (lineLen) { line[lineLen] = 0; handle(line); }
      lineLen = 0;
      lineOverflow = false;
    } else if (lineLen < LINE_MAX - 1) {
      line[lineLen++] = ch;
    } else {
      lineOverflow = true;
    }
  }
}
