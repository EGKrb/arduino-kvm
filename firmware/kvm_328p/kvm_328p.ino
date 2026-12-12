/*
  kvm_328p : contrôleur de l'Arduino-KVM (ATmega328P de l'Uno R3).

  - Reçoit les commandes du PC propre par un adaptateur USB-série (AltSoftSerial : RX = D8, TX = D9).
  - Pilote les optocoupleurs POWER (D4) et RESET (D5) branchés sur le connecteur façade de la carte mère.
  - Lit la LED d'alimentation (D2) et la LED disque (D3) via optocoupleurs (entrée à LOW = LED allumée).
  - Transmet les commandes clavier/souris au 16U2 par le port série matériel (broches 0/1, déjà câblées
    sur la carte) et renvoie sa réponse.

  Protocole hôte (38400 bauds, une ligne ASCII par commande, réponse "OK ..." ou "ERR ...") :
    PING             version + état du 16U2
    STATE            alim (on/off/blink), inactivité disque, état USB du 16U2
    PWR <ms>         appui sur le bouton power pendant ms (50..15000)
    RST <ms>         appui sur le bouton reset pendant ms (50..5000)
    HELP             liste des commandes
    K|D|U|R|M|B|C|W|Z|J|P ... transmis tels quels au 16U2 (voir kvm_16u2.ino)
*/
#include <AltSoftSerial.h>

#define VERSION "1.0"
#define HOST_BAUD 38400
#define LINK_BAUD 57600
#define LINE_MAX 64
#define U2_TIMEOUT_MS 5000

const uint8_t PIN_PWR_SW = 4;   // -> optocoupleur -> PWR_SW de la carte mère
const uint8_t PIN_RST_SW = 5;   // -> optocoupleur -> RESET_SW
const uint8_t PIN_PWR_LED = 2;  // <- optocoupleur <- PWR_LED (LOW = allumée)
const uint8_t PIN_HDD_LED = 3;  // <- optocoupleur <- HDD_LED (LOW = activité)
const uint8_t PIN_ACT = LED_BUILTIN;

AltSoftSerial host;

static char line[LINE_MAX];
static uint8_t lineLen = 0;
static bool lineOverflow = false;
static char reply[LINE_MAX];

static unsigned long lastPwrOn = 0, lastPwrOff = 0, lastHdd = 0;
static bool seenPwrOn = false, seenPwrOff = false, seenHdd = false;

void setup() {
  digitalWrite(PIN_PWR_SW, LOW);
  digitalWrite(PIN_RST_SW, LOW);
  pinMode(PIN_PWR_SW, OUTPUT);
  pinMode(PIN_RST_SW, OUTPUT);
  pinMode(PIN_PWR_LED, INPUT_PULLUP);
  pinMode(PIN_HDD_LED, INPUT_PULLUP);
  pinMode(PIN_ACT, OUTPUT);
  host.begin(HOST_BAUD);
  Serial.begin(LINK_BAUD);
}

static void sampleLeds() {
  unsigned long now = millis();
  if (digitalRead(PIN_PWR_LED) == LOW) { lastPwrOn = now; seenPwrOn = true; }
  else { lastPwrOff = now; seenPwrOff = true; }
  if (digitalRead(PIN_HDD_LED) == LOW) { lastHdd = now; seenHdd = true; }
}

static void hostPrint(const __FlashStringHelper *s) { host.print(s); }

static long parseNum(const char *p, bool &ok) {
  while (*p == ' ') p++;
  ok = (*p >= '0' && *p <= '9');
  long v = 0;
  while (*p >= '0' && *p <= '9') { v = v * 10 + (*p - '0'); p++; }
  return v;
}

// Envoie une ligne au 16U2 et lit sa réponse dans reply[]. Renvoie false si pas de réponse.
static bool askU2(const char *cmd) {
  while (Serial.available()) Serial.read();  // purge d'éventuels restes
  Serial.print(cmd);
  Serial.print('\n');
  uint8_t n = 0;
  unsigned long t0 = millis();
  while (millis() - t0 < U2_TIMEOUT_MS) {
    sampleLeds();
    if (!Serial.available()) continue;
    char ch = Serial.read();
    if (ch == '\r') continue;
    if (ch == '\n') { reply[n] = 0; return true; }
    if (n < LINE_MAX - 1) reply[n++] = ch;
  }
  reply[0] = 0;
  return false;
}

static void pulse(uint8_t pin, long ms) {
  digitalWrite(PIN_ACT, HIGH);
  digitalWrite(pin, HIGH);
  unsigned long t0 = millis();
  while ((long)(millis() - t0) < ms) sampleLeds();
  digitalWrite(pin, LOW);
  digitalWrite(PIN_ACT, LOW);
}

static void printState() {
  unsigned long now = millis();
  bool on = seenPwrOn && now - lastPwrOn < 1500;
  bool off = seenPwrOff && now - lastPwrOff < 1500;
  hostPrint(F("OK power="));
  hostPrint(on && off ? F("blink") : on ? F("on") : F("off"));
  hostPrint(F(" hdd_idle_ms="));
  if (seenHdd) host.print(now - lastHdd);
  else hostPrint(F("-1"));
  hostPrint(F(" | "));
  if (askU2("P")) host.print(reply);
  else hostPrint(F("u2 absent"));
  host.print('\n');
}

static void handle(char *s) {
  bool ok;
  if (!strcmp(s, "PING")) {
    hostPrint(F("OK kvm328 " VERSION " | "));
    if (askU2("P")) host.print(reply);
    else hostPrint(F("u2 absent"));
    host.print('\n');
  } else if (!strcmp(s, "STATE")) {
    printState();
  } else if (!strncmp(s, "PWR ", 4) || !strncmp(s, "RST ", 4)) {
    bool isPwr = s[0] == 'P';
    long ms = parseNum(s + 4, ok);
    if (!ok) { hostPrint(F("ERR usage: PWR|RST ms\n")); return; }
    long maxMs = isPwr ? 15000 : 5000;
    if (ms < 50) ms = 50;
    if (ms > maxMs) ms = maxMs;
    pulse(isPwr ? PIN_PWR_SW : PIN_RST_SW, ms);
    hostPrint(F("OK\n"));
  } else if (!strcmp(s, "HELP")) {
    hostPrint(F("OK PING STATE PWR<ms> RST<ms> | 16U2: P K D U R M B C W Z J\n"));
  } else if (s[0] && strchr("PKDURMBCWZJ", s[0]) && (s[1] == 0 || s[1] == ' ')) {
    digitalWrite(PIN_ACT, HIGH);
    if (askU2(s)) { host.print(reply); host.print('\n'); }
    else hostPrint(F("ERR u2 ne repond pas (16U2 en DFU ou firmware d origine ?)\n"));
    digitalWrite(PIN_ACT, LOW);
  } else {
    hostPrint(F("ERR commande inconnue (HELP)\n"));
  }
}

void loop() {
  sampleLeds();
  while (host.available()) {
    char ch = host.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      if (lineOverflow) hostPrint(F("ERR ligne trop longue\n"));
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
