# Arduino-KVM : déboguer un PC à distance avec une IA, à partir d'un Arduino Uno R3

🌐 **Site :** <https://egkrb.github.io/arduino-kvm/fr/> · 🇬🇧 [English](README.md) · [⬇ Dernière release](https://github.com/EGKrb/arduino-kvm/releases/latest)

Un KVM IP « fait maison », dans l'esprit du PiKVM, piloté depuis un **PC propre** par `kvm.py`
(utilisable par une IA comme Claude Code) :

| Fonction | Comment |
|---|---|
| Voir l'écran (BSOD, BIOS, WinRE) | dongle de capture HDMI→USB + `kvm.py snap` |
| Clavier, y compris BIOS/UEFI | 16U2 de l'Uno reprogrammé = clavier *boot* USB |
| Souris absolue (clic à une position) | 16U2 = souris absolue USB |
| Bouton power / reset, extinction forcée | optocoupleurs sur le connecteur façade de la carte mère |
| Allumée / éteinte / en veille, activité disque | optocoupleurs sur les LED POWER et HDD |
| « L'OS répond-il encore ? » | `kvm.py alive` (bascule Verr. Num. et lit la LED renvoyée par l'OS) |
| Clé USB virtuelle | **non** (16U2 trop petit) → vraie clé Ventoy + partage réseau |
| Débogage noyau | à côté : KDNET (réseau) ou câble série null-modem, avec `kd` |

Si la cible est un **PC vPro** (Intel AMT), `kvm.py --amt <IP>` fait tout cela **sans Arduino ni
dongle**, par le réseau, et ajoute une console série et une NMI : voir la [section 8](#8-sans-arduino--intel-amt-pc-vpro).

```
                         ┌──────────── PC propre (IA) ─────────────┐
                         │  python kvm.py ...                       │
                         └───┬────────────────────────┬─────────────┘
                 adaptateur USB-série (CP2102)   dongle HDMI→USB (MS2109)
                             │ D8/D9/GND               │
                    ┌────────▼────────┐                │
                    │  Arduino Uno R3 │ D4,D5 ─► PC817 ─► PWR_SW / RESET_SW  (façade carte mère)
                    │  328P  ◄─► 16U2 │ D2,D3 ◄─ PC817 ◄─ PWR_LED / HDD_LED
                    └────────┬────────┘                │
                       USB (clavier + souris)          │ HDMI
                             └──────► PC à déboguer ───┘
```

## 1. Matériel à acheter (environ 25 €)

| Article | Rôle |
|---|---|
| Dongle de capture HDMI→USB « MS2109 » (environ 10 €) | écran de la cible vers le PC propre |
| Adaptateur USB-série **CP2102** (ou CH340 réglé sur 5 V) | liaison de commande PC propre → 328P |
| 3 ou 4 optocoupleurs **PC817** (ou 4N35) | power, reset, LED power (+ LED disque) ; 2 suffisent, voir la variante 4N35 |
| 2 résistances 330 Ω + 2 résistances 1 kΩ | entrées des optocoupleurs |
| Câbles Dupont mâle-femelle, petite plaque d'essai | câblage |
| Alimentation **7 à 12 V, jack 5,5×2,1 mm, + au centre** (recommandé) | l'Arduino reste alimenté quand la cible est éteinte ; une pile 9 V ne tient que quelques heures |
| Clé USB avec [Ventoy](https://www.ventoy.net) (WinPE, Linux live, ISO Windows) | remplace la clé virtuelle du PiKVM |
| (optionnel) répartiteur HDMI | garder un écran sur la cible |

> **Alimentation** : alimenté seulement par l'USB de la cible, l'Uno s'éteint avec elle quand le
> BIOS coupe l'USB en veille (S5) et ne peut alors plus la rallumer. Avec un bloc 9 V sur le jack,
> l'Uno R3 coupe de lui-même l'alimentation venant de l'USB et reste toujours sous tension.
> Sinon, active « USB power in S5 / ErP désactivé » dans le BIOS de la cible.

## 2. Installation des outils

```powershell
scoop install arduino-cli ffmpeg
python -m pip install pyserial
.\build.ps1 setup      # plateformes arduino:avr + HoodLoader2, bibliothèques HID-Project + AltSoftSerial
.\build.ps1 compile    # vérifie que les deux firmwares compilent
```

## 3. Flashage

L'Uno a deux microcontrôleurs : le **328P** (le « vrai » Arduino) et le **16U2** (la puce USB à
côté du port USB, normalement un simple convertisseur USB-série). On remplace le firmware du 16U2
par le nôtre (clavier + souris) grâce à son **bootloader DFU d'usine**, qui n'est jamais effacé :
on peut toujours revenir au firmware d'origine. Aucun câblage n'est nécessaire.

1. **Firmware du 328P d'abord**, tant que le 16U2 est encore un convertisseur USB-série :
   ```powershell
   .\build.ps1 flash-328p -Port COM3
   ```
2. **Première fois seulement** : carte branchée, relie **un instant** (environ 1 s) les deux broches
   RESET et GND du connecteur ICSP du 16U2 : ce sont les deux broches de la même rangée **les plus
   proches du port USB**. Un trombone déplié ou un petit tournevis plat posé en travers suffit. C'est
   l'équivalent d'un appui sur un bouton reset : sans risque. L'Uno réapparaît en « ATmega16U2 DFU ».
   Si `dfu-programmer` ne le trouve pas, installe une fois le pilote WinUSB avec Zadig (03EB:2FEF).
3. **Firmware du 16U2** :
   ```powershell
   .\build.ps1 dfu-16u2
   ```
   Débranche et rebranche : l'Uno est un **clavier + souris USB** (plus de port COM).

**Les fois suivantes, pas besoin de toucher la carte** : `dfu-16u2` et `dfu-restore` remettent
eux-mêmes le 16U2 en DFU en basculant 8 fois Verr. Défil. sur le PC où il est branché (le firmware
guette cette séquence ; `kvm.py dfu` fait la même chose par la liaison série).

**Sans compiler** : chaque [release](https://github.com/EGKrb/arduino-kvm/releases) fournit les deux
firmwares déjà compilés (`kvm_328p.hex`, `kvm_16u2.hex`). Le 328P s'écrit avec `avrdude`
(`-p m328p -c arduino -P COM3 -b 115200 -U flash:w:kvm_328p.hex:i`), le 16U2 en DFU avec
`dfu-programmer atmega16u2 erase --force`, `flash kvm_16u2.hex`, `reset`.

Pour reprogrammer le 328P plus tard : `.\build.ps1 dfu-restore` (le port COM revient),
`.\build.ps1 flash-328p -Port COMx`, puis `.\build.ps1 dfu-16u2`.

> Variante : `install-hoodloader`, `flash-16u2` et `restore-original` installent HoodLoader2 à la
> place du DFU. Cette méthode demande 4 câbles mâle-femelle et un condensateur ; elle n'a pas
> d'avantage ici.

## 4. Câblage final

```
Adaptateur CP2102           Uno
  TXD ───────────────────── D8   (RX AltSoftSerial)
  RXD ───────────────────── D9   (TX AltSoftSerial)
  GND ───────────────────── GND
  (ne PAS relier 3V3/5V)

PC817 vu de dessus :   1 anode  • ┌──┐ 4 collecteur
                       2 cathode  └──┘ 3 émetteur

Bouton POWER :  D4 ─ 330 Ω ─ PC817#1 broche 1 ; broche 2 ─ GND Uno
                PC817#1 broche 4 ─ PWR_SW+  (carte mère)   broche 3 ─ PWR_SW−
Bouton RESET :  idem avec D5 et PC817#2 sur RESET_SW+ / RESET_SW−
LED POWER   :   PWR_LED+ (carte mère) ─ 1 kΩ ─ PC817#3 broche 1 ; broche 2 ─ PWR_LED−
                PC817#3 broche 4 ─ D2 Uno ; broche 3 ─ GND Uno
LED DISQUE  :   idem avec HDD_LED+/− et PC817#4 → D3 (optionnel)
```

### Variante avec deux 4N35 (au lieu des PC817)

Le 4N35 fait le même travail, dans un boîtier à 6 broches au lieu de 4 :

```
4N35 vu de dessus :   1 anode    • ┌──┐ 6 base (laisser libre)
                      2 cathode    │  │ 5 collecteur
                      3 (libre)    └──┘ 4 émetteur

#1 Bouton POWER :  D4 ─ 330 Ω à 1 kΩ ─ broche 1 ; broche 2 ─ GND Uno
                   broche 5 ─ PWR_SW+   broche 4 ─ PWR_SW−
#2 LED POWER    :  PWR_LED+ ─ 1 kΩ ─ broche 1 ; broche 2 ─ PWR_LED−
                   broche 5 ─ D2 Uno    broche 4 ─ GND Uno
```

Avec seulement deux optocoupleurs, on câble **POWER + LED POWER** et on remplace le bouton reset
par une extinction forcée suivie d'un rallumage (environ 10 s de plus) :
`set KVM_RESET=cycle` (ou `--reset-mode cycle`). Si on préfère câbler POWER + RESET, l'état est
alors déduit de l'USB : `set KVM_POWER_SENSE=usb` (clavier énuméré = allumée ; ambigu pendant
quelques secondes au démarrage). **Ne jamais laisser `led` si la LED n'est pas câblée** : la machine
paraîtrait toujours éteinte et `power on` l'éteindrait.

**Une résistance est indispensable côté Arduino** (330 Ω à 1 kΩ) : sans elle, la broche D4 et la
LED du 4N35 grillent.

- Le **+** de PWR_SW/RESET_SW est la broche qui mesure environ 3,3 à 5 V par rapport au − quand le PC
  est branché. Si le bouton ne réagit pas, inverse les broches 3 et 4 de l'optocoupleur.
- Les boutons du boîtier peuvent rester branchés en parallèle (câbles Dupont en Y). La LED POWER du
  boîtier peut être mise **en série** avec l'optocoupleur.
- Les optocoupleurs isolent électriquement l'Arduino de la carte mère.
- USB de l'Uno → PC à déboguer. HDMI de la cible → dongle → PC propre. Adaptateur → PC propre.

Test : `python kvm.py ping` doit répondre `OK kvm328 1.0 | OK u2 usb=1 ...`
(`usb=0` = la cible est éteinte ou n'a pas encore énuméré le clavier).

## 5. Préparer le PC à déboguer (une fois)

- Désactiver le redémarrage automatique après un BSOD, pour pouvoir le lire à l'écran :
  `reg add HKLM\SYSTEM\CurrentControlSet\Control\CrashControl /v AutoReboot /t REG_DWORD /d 0 /f`
  (en admin), ou Paramètres système avancés → Démarrage et récupération.
- Type de vidage : « Vidage mémoire automatique » ou « noyau » (`C:\Windows\MEMORY.DMP` et `Minidump\`).
- (Optionnel) KDNET pour un vrai débogage noyau depuis le PC propre :
  `bcdedit /debug on` puis `bcdedit /dbgsettings net hostip:<IP du PC propre> port:50000`.
  La clé affichée sert à `kd -k net:port=50000,key=<clé>` sur le PC propre.
  Si les deux PC ont un vrai port COM, un câble null-modem suffit :
  `bcdedit /dbgsettings serial debugport:1 baudrate:115200`.
- Brancher la clé Ventoy.

## 6. Utilisation (`kvm.py`)

```
python kvm.py ping | state | devices
python kvm.py snap                               # capture → chemin du JPEG (1280 px de large par défaut)
python kvm.py key F8 --repeat 20 --interval 0.25 # pendant le démarrage
python kvm.py key ctrl+alt+del
python kvm.py key win+r --then-snap 1            # action puis capture 1 s après
python kvm.py type "cmd" --enter
python kvm.py --layout us type "exit" --enter   # BIOS / shell UEFI = QWERTY
python kvm.py click 640 360                      # pixels de la dernière capture (ou "50%" "50%")
python kvm.py click 640 360 --button right --double
python kvm.py down shift ; python kvm.py click 900 700 ; python kvm.py up shift
python kvm.py power on | off | press | force-off
python kvm.py reset
python kvm.py wait-power off --timeout 120
python kvm.py alive                              # la cible répond-elle encore au clavier ?
python kvm.py -v raw "K 0 58 20"                 # protocole brut (ici F1)
```

Variables : `KVM_PORT` (COMx, `auto` par défaut, `mock` pour simuler sans matériel), `KVM_VIDEO` (nom
DirectShow du dongle, voir `kvm.py devices`), `KVM_VIDEO_SIZE` (ex. `1920x1080`), `KVM_LAYOUT`
(`fr` par défaut, `us`), `KVM_SNAPDIR`.

La disposition `fr` (AZERTY Windows) sait taper tout l'ASCII, les accents usuels (é è à ç ù, ainsi
que â ê î ô û et ä ë ï ö ü par touches mortes), € £ § µ ².

### Boucle de travail pour une IA

1. `kvm.py state` : la machine est-elle allumée ? le clavier est-il énuméré (`usb=1`) ?
2. `kvm.py snap` puis lire l'image : où en est-on (BSOD, BIOS, bureau, écran noir) ?
3. Agir (`key`, `type`, `click`, `power`, `reset`) avec `--then-snap 1` pour voir le résultat.
4. Écran figé ? `kvm.py alive`. Pas de réponse : `power force-off`, puis `power on`.
5. Récupérer les dumps : démarrer sur la clé Ventoy (touche du menu de boot répétée avec
   `key F12 --repeat 20`), puis copier `MEMORY.DMP` ou `Minidump\*.dmp` vers un partage réseau du PC
   propre et les analyser avec `kd -z <dump> -c "!analyze -v; q"`.

## 7. Limites par rapport au PiKVM V4 Plus

- Pas de clé USB virtuelle (le 16U2 n'a que 16 Ko de flash) : il faut une vraie clé Ventoy et un
  partage réseau.
- Pas d'accès à distance par Internet : le PC propre est le contrôleur, il doit être à côté.
- Dans certains BIOS la souris ne marche pas (menus au clavier seulement) ; le clavier boot, si.
- Une capture prend 1 à 2 s : ffmpeg ouvre le dongle à chaque fois.
- La souris absolue couvre tout le bureau de la cible. Avec plusieurs écrans, les coordonnées
  correspondent au bureau virtuel complet.

## 8. Sans Arduino : Intel AMT (PC vPro)

Sur un PC d'entreprise **vPro** (Dell OptiPlex 7050/7060/7070, HP EliteDesk 800 G3 à G5, Lenovo
ThinkCentre M910/M920, avec un Core i5 ou i7 vPro), le moteur de gestion Intel de la carte mère
est lui-même un KVM réseau. `kvm.py` le pilote avec la bibliothèque standard de Python ([amt.py](amt.py)).

| Fonction | Par AMT |
|---|---|
| Écran, clavier, souris (BIOS compris) | KVM d'AMT (serveur VNC intégré) ; `snap`, `key`, `type`, `click`… inchangés |
| Allumer, éteindre (propre ou forcé), reset | WS-Management : `power`, `reset` |
| État allumée / veille / éteinte | lu directement : `state`, `wait-power` |
| Console série par le réseau (SOL) | `amt sol` : SAC de Windows, ou débogage noyau série |
| Forcer un écran bleu sur un PC figé | `amt nmi` (NMI) |

**Limites matérielles d'AMT, et comment `kvm.py` les contourne** :
- **Carte graphique dédiée** : le KVM d'AMT ne voit que la sortie vidéo de la carte mère.
  - Si l'image AMT est vide et qu'une carte de capture HDMI est branchée sur la carte graphique, `snap`
    passe tout seul par la carte de capture. Clavier, souris et alimentation restent sur AMT.
  - Autre solution : dans le BIOS, garder la carte graphique intégrée active et brancher l'écran sur la
    carte mère.
- **`alive` sans LEDs** : AMT ne renvoie pas les LEDs du clavier. `alive` combine alors trois signaux :
  - des ports réseau ouverts par Windows (445, 3389, 135, 5985, 22 ; AMT n'en ouvre aucun) ;
  - le curseur qui suit la souris à l'écran (Windows le dessine ; figé, il ne bouge plus) ;
  - la console SAC du noyau par la console série, si elle est activée.

  Ce test est fiable avec le partage de fichiers ou SAC activé (`--host` si Windows a une autre IP qu'AMT).
- **Touche `< >` en AZERTY** : AMT reçoit des touches US et cette touche n'existe pas sur un clavier US.
  `kvm.py` tape `<` et `>` par Alt+060 et Alt+062 (Windows, avec Verr. Num. allumé). `KVM_AMT_ISO=keysym`
  essaie une autre méthode, à valider une fois sur le vrai PC. Dans le BIOS, la disposition est toujours
  QWERTY US (`--layout us`) : `<` y est Maj+virgule et passe sans problème.
- **Arduino branché en plus** : il est détecté automatiquement (`KVM_AMT_ARDUINO=no` pour l'ignorer). Il
  devient le clavier et la souris : vrai clavier USB, toutes les touches, LEDs lues pour `alive`. AMT garde
  l'alimentation et l'écran. Les trois limites ci-dessus disparaissent alors.
- Le câble réseau doit être sur la **carte réseau Intel** de la carte mère : AMT ne fonctionne pas en Wi-Fi
  quand Windows est planté.
- Un cadre rouge ou jaune s'affiche sur l'écran de la cible pendant une session KVM.

### Préparer la cible (une fois, devant le PC)

1. BIOS : activer Intel AMT (Dell : « Intel AMT Capability » ; HP : « AMT » ; Lenovo : « Intel Manageability »).
2. Au démarrage, **Ctrl+P** ouvre le MEBx. Mot de passe initial `admin`, à remplacer par un mot
   de passe fort (8 caractères ou plus, avec majuscule, minuscule, chiffre et symbole).
3. Dans le MEBx :
   - *Intel AMT Configuration → Network Setup* : DHCP ;
   - *Activate Network Access* ;
   - *User Consent* : **None**, sinon chaque session KVM demande un code affiché sur la cible ;
   - *SOL/Storage Redirection* et *KVM* : activés.

   Configuré ainsi à la main, AMT est en mode administrateur (ACM).
4. Noter l'adresse IP de la cible (celle de la carte réseau Intel, identique sous Windows).

### Utilisation

```
set KVM_AMT_HOST=192.168.1.50
set KVM_AMT_PASS=<mot de passe du MEBx>
python kvm.py amt info            # version, alimentation, mode, KVM, redirection, consentement
python kvm.py amt setup-kvm       # active KVM + SOL et enlève le consentement (une fois)
python kvm.py ping                # OK amt ... power=on | OK kvm 1920x1080
python kvm.py snap                # capture par AMT (plus besoin du dongle HDMI)
python kvm.py key ctrl+alt+del
python kvm.py power force-off
```

Avec `KVM_AMT_HOST` défini, toutes les commandes passent par AMT. Avec `--port COMx` **et**
`--amt`, l'Arduino gère le clavier et la souris et AMT l'alimentation. Avec `--video`, la capture
passe par le dongle HDMI.

Le KVM passe par défaut par le port de redirection d'AMT (16994) avec les identifiants AMT. Pour
le port VNC standard 5900, utiliser `amt setup-kvm --vnc-pass 'Kvm#2026'` puis
`KVM_AMT_VNC_PASS=Kvm#2026`. Ce mot de passe doit faire exactement 8 caractères. Ajouter
`KVM_AMT_TLS=1` si AMT est configuré en TLS (ports 16993/16995).

Si AMT est en mode client (CCM, consentement imposé), lancer `kvm.py amt consent`. Un code
s'affiche alors sur l'écran de la cible : le lire avec le dongle HDMI, puis lancer
`kvm.py amt consent <code>`.

**Clavier** : AMT reçoit des touches « US » qu'il retraduit en touches physiques. La disposition
de la cible (`KVM_LAYOUT`) s'applique donc normalement, sauf pour la touche `< >` (voir plus haut).

### Console série (SOL) et débogage

AMT ajoute à la cible un port COM virtuel, « Intel(R) Active Management Technology - SOL (COMx) »
dans le Gestionnaire de périphériques.

- **Console d'administration spéciale (SAC)** : elle reste utilisable quand le bureau est figé.
  Activation sur la cible (admin) :

  ```
  bcdedit /ems on
  bcdedit /emssettings EMSPORT:<x> EMSBAUDRATE:115200
  ```

  Puis depuis le PC propre :
  `python kvm.py amt sol --read 3 --send "\r"` (lit la console 3 s après un Entrée), ou
  `python kvm.py amt sol --read 5 --send "cmd\r"`.
- **Pont TCP** : `python kvm.py amt sol` ouvre `127.0.0.1:2323`. Utilisable avec PuTTY (mode Raw),
  ou avec le débogueur noyau sur ce port COM (`bcdedit /dbgsettings serial debugport:<x> baudrate:115200`,
  puis `kd -k com:port=127.0.0.1,ipport=2323`). Selon le modèle, le débogueur série ne fonctionne pas
  toujours sur ce port COM PCI : KDNET reste la voie sûre, et il fonctionne sur la même carte réseau qu'AMT.
- **PC figé sans écran bleu** : avec la valeur `NMICrashDump` mise à 1 sur la cible :

  ```
  reg add HKLM\SYSTEM\CurrentControlSet\Control\CrashControl /v NMICrashDump /t REG_DWORD /d 1 /f
  ```

  `python kvm.py amt nmi` provoque un écran bleu 0x80 avec un vidage mémoire analysable.

### État des tests

- Client VNC (authentification, capture, clavier, souris) : vérifié contre le serveur VNC de QEMU
  (shell iPXE : texte, majuscules, symboles, Entrée).
- WS-Management (Digest), protocole de redirection, SOL et KVM par la redirection : testés contre
  de faux serveurs reproduisant le protocole AMT (`tests/test_amt.py`), **pas encore contre un vrai
  PC vPro**. Au premier essai réel, `kvm.py -v` et `kvm.py amt info` aideront à corriger un éventuel écart.

## Fichiers

- `firmware/kvm_328p/` : contrôleur (liaison hôte, boutons, LED, relais vers le 16U2)
- `firmware/kvm_16u2/` : clavier boot + souris absolue USB (flashé par DFU, CDC désactivé)
- `kvm.py` : outil en ligne de commande ; `tests/` : `python -m unittest discover -s tests`
- `amt.py` : Intel AMT (WS-Management, KVM/VNC, Serial-over-LAN), utilisé par `kvm.py --amt`
- `build.ps1` : setup, compilation, flashage (DFU ou HoodLoader2), retour au firmware d'origine

## Licence

MIT (voir `LICENSE`).

