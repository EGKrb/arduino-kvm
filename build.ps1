<#
.SYNOPSIS
  Compile et flashe l'Arduino-KVM (Uno R3 : 328P + 16U2 sous HoodLoader2).

.EXAMPLE
  .\build.ps1 compile                          # compile les deux firmwares dans build\
  .\build.ps1 install-hoodloader -Port COM3    # étape 1 : flashe le programmeur dans le 328P (câblage ISP requis)
  .\build.ps1 flash-328p -Port COM7            # étape 2 : firmware du 328P (16U2 en mode bootloader HoodLoader2)
  .\build.ps1 flash-16u2 -Port COM7            # étape 3 : firmware du 16U2 (même port, toujours en bootloader)
  .\build.ps1 restore-original -Port COM3      # remet le 16U2 d'origine (câblage ISP requis)
#>
param(
  [Parameter(Mandatory)][ValidateSet('setup', 'compile', 'install-hoodloader', 'flash-328p', 'flash-16u2', 'restore-original',
    'dfu-16u2', 'dfu-restore')]
  [string]$Action,
  [string]$Port
)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$out = Join-Path $root 'build'
$hl2Url = 'https://raw.githubusercontent.com/NicoHood/HoodLoader2/master/package_NicoHood_HoodLoader2_index.json'
$fqbn328 = 'arduino:avr:uno'
$fqbn16u2 = 'HoodLoader2:avr:HoodLoader2atmega16u2:board=uno'

function Invoke-Cli { & arduino-cli @args; if ($LASTEXITCODE) { throw "arduino-cli $($args[0]) a échoué ($LASTEXITCODE)" } }
function Need-Port { if (-not $Port) { throw "Précise -Port COMx (voir : arduino-cli board list)" } }

function Get-NewAvrGcc {
  # Le avr-gcc 4.8.1 exigé par HoodLoader2 plante sous Windows (liblto_plugin) : on prend le 7.3 d'arduino:avr.
  $dir = Join-Path $env:LOCALAPPDATA 'Arduino15\packages\arduino\tools\avr-gcc'
  $v = Get-ChildItem $dir -Directory | Where-Object Name -NotLike '4.8*' | Sort-Object Name | Select-Object -Last 1
  if (-not $v) { throw "avr-gcc récent introuvable : lance .\build.ps1 setup" }
  $v.FullName
}

function Compile-16u2([string]$sketch, [string]$dest) {
  $flags = '{build.usb_flags} -DMAGIC_KEY_POS=(RAMEND-1) -DUSB_EP_SIZE=16 -DCDC_DISABLED'
  Invoke-Cli compile -b $fqbn16u2 --build-property "runtime.tools.avr-gcc.path=$(Get-NewAvrGcc)" `
    --build-property "build.extra_flags=$flags" --output-dir $dest $sketch
}

function Test-Usb([string]$vidPid) {
  [bool](Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | Where-Object InstanceId -Match "VID_$vidPid")
}

function Enter-Dfu {
  # 16U2 déjà en DFU (03EB:2FEF) ? Sinon, si notre firmware KVM tourne (2341:484C), on lui envoie
  # le signal logiciel : 8 bascules de Verr. Défil. (Windows recopie l'état des LEDs sur tous les claviers).
  if (Test-Usb '03EB&PID_2FEF') { return }
  if (-not (Test-Usb '2341&PID_484C')) {
    throw ("16U2 ni en DFU ni sous le firmware KVM. Première fois : relie un instant RESET et GND " +
      "de l'ICSP du 16U2 (les 2 broches les plus proches du port USB), puis relance.")
  }
  Write-Host "Passage du 16U2 en DFU par Verr. Défil. x8..."
  $sh = New-Object -ComObject WScript.Shell
  1..8 | ForEach-Object { $sh.SendKeys('{SCROLLLOCK}'); Start-Sleep -Milliseconds 150 }
  foreach ($i in 1..40) { if (Test-Usb '03EB&PID_2FEF') { Start-Sleep 1; return }; Start-Sleep -Milliseconds 250 }
  throw "Le 16U2 n'est pas passé en DFU (10 s). Relie un instant RESET et GND de son ICSP, puis relance."
}

function Write-Dfu([string]$hex) {
  Enter-Dfu
  & dfu-programmer atmega16u2 erase --force
  if ($LASTEXITCODE) { throw "dfu-programmer ne trouve pas le 16U2 : pilote WinUSB à installer avec Zadig (03EB:2FEF)" }
  & dfu-programmer atmega16u2 flash $hex; if ($LASTEXITCODE) { throw "écriture DFU échouée" }
  & dfu-programmer atmega16u2 reset
}

function Installer-Sketch([int]$hexfile) {
  # Copie de l'Installation_Sketch de HoodLoader2 avec le firmware à écrire dans le 16U2.
  $src = Join-Path $env:LOCALAPPDATA 'Arduino15\packages\HoodLoader2\hardware\avr'
  $src = Get-ChildItem $src -Directory | Sort-Object Name | Select-Object -Last 1
  $src = Join-Path $src.FullName 'examples\Installation_Sketch'
  $dst = Join-Path $out 'Installation_Sketch'
  if (Test-Path $dst) { Remove-Item $dst -Recurse -Force }
  Copy-Item $src $dst -Recurse
  $ino = Join-Path $dst 'Installation_Sketch.ino'
  (Get-Content $ino -Raw) -replace '(?m)^#define HEXFILE HEXFILE_\w+', "#define HEXFILE $hexfile" |
    Set-Content $ino -NoNewline
  $dst
}

switch ($Action) {
  'setup' {
    $urls = (arduino-cli config get board_manager.additional_urls) -join ' '
    if ($urls -notmatch 'HoodLoader2') { Invoke-Cli config add board_manager.additional_urls $hl2Url }
    Invoke-Cli core update-index
    Invoke-Cli core install arduino:avr HoodLoader2:avr
    Invoke-Cli lib install HID-Project AltSoftSerial
  }
  'compile' {
    Invoke-Cli compile -b $fqbn328 --output-dir (Join-Path $out 'kvm_328p') (Join-Path $root 'firmware\kvm_328p')
    Compile-16u2 (Join-Path $root 'firmware\kvm_16u2') (Join-Path $out 'kvm_16u2')
    Get-ChildItem $out -Recurse -Filter *.hex | Where-Object Name -NotLike '*bootloader*' | Select-Object FullName, Length
  }
  'install-hoodloader' {
    Need-Port
    $s = Installer-Sketch 3   # HEXFILE_HoodLoader2_0_5_Uno_atmega16u2_hex
    Invoke-Cli compile -b $fqbn328 -u -p $Port $s
    Write-Host "Téléversé. Débranche l'USB, mets le condensateur 100 nF entre RESET (328P) et GND, rebranche :"
    Write-Host "LED L lente 10 s puis rapide (100 ms) = réussi ; clignotement 1 s = échec (nouvel essai auto)."
  }
  'restore-original' {
    Need-Port
    $s = Installer-Sketch 201  # Arduino-COMBINED-dfu-usbserial-atmega16u2-Uno-Rev3 (firmware d'usine)
    Invoke-Cli compile -b $fqbn328 -u -p $Port $s
    Write-Host "Même procédure que l'installation (condensateur, rebrancher, LED rapide = réussi)."
  }
  'flash-328p' {
    Need-Port
    Invoke-Cli compile -b $fqbn328 -u -p $Port (Join-Path $root 'firmware\kvm_328p')
  }
  # --- Méthode DFU (sans HoodLoader2 ni câblage) : le bootloader DFU d'usine du 16U2 reste en place.
  # Entrer en DFU : la 1re fois, relier un instant RESET et GND de l'ICSP du 16U2 (broches 5 et 6) ;
  # ensuite c'est automatique (Verr. Défil. x8, voir Enter-Dfu).
  'dfu-16u2' {
    $dest = Join-Path $out 'kvm_16u2'
    Compile-16u2 (Join-Path $root 'firmware\kvm_16u2') $dest
    $hex = Join-Path $dest 'kvm_16u2.ino.hex'
    Write-Dfu $hex
    Write-Host "Flashé. Débranche/rebranche l'USB : l'Uno est maintenant clavier+souris (plus de port COM)."
  }
  'dfu-restore' {
    # Remet le convertisseur USB-série d'origine (pour reprogrammer le 328P par l'USB).
    $hex = Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Arduino15\packages\arduino\hardware\avr') -Recurse `
      -Filter 'Arduino-usbserial-atmega16u2-Uno-Rev3.hex' | Select-Object -First 1
    if (-not $hex) { throw "Arduino-usbserial-atmega16u2-Uno-Rev3.hex introuvable (.\build.ps1 setup)" }
    Write-Dfu $hex.FullName
    Write-Host "Firmware USB-série d'origine remis. Débranche/rebranche : le port COM revient."
  }
  'flash-16u2' {
    Need-Port
    $dest = Join-Path $out 'kvm_16u2'
    Compile-16u2 (Join-Path $root 'firmware\kvm_16u2') $dest
    Invoke-Cli upload -b $fqbn16u2 -p $Port --input-dir $dest
    Write-Host "Le 16U2 est maintenant clavier+souris (plus de port COM). Pour le reflasher :"
    Write-Host "court-circuite DEUX FOIS sa broche RESET avec GND (connecteur ICSP du 16U2)."
  }
}
