# RaiEdition.exe'yi üretir (PyInstaller, tek klasör). Sonuç köprü klasörüne kopyalanır:
#   RaiEdition.exe + _internal\   (ayarlar.json, ui\, panel\ olduğu yerde kalır)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$py = "$env:LOCALAPPDATA\Python\pythoncore-3.15-64\python.exe"
$work = Join-Path $env:TEMP 'raiedition-paket'
Push-Location $root
try {
    $ErrorActionPreference = 'Continue'  # PyInstaller bilgi satırlarını stderr'e yazar
    & $py -m PyInstaller --noconfirm --clean --windowed --name RaiEdition `
        --icon "$root\rai.ico" --version-file "$root\araclar\surum.txt" `
        --add-data "$root\ui\index.html;ui" --add-data "$root\ui\fonts;ui\fonts" --hidden-import mini `
        --add-data "$(& $py -c 'import certifi; print(certifi.where())');." `
        --exclude-module PIL --exclude-module numpy --exclude-module decimal --exclude-module _decimal --exclude-module compression.zstd --exclude-module _zstd --exclude-module xml --exclude-module pyexpat --exclude-module bz2 --exclude-module _bz2 --exclude-module certifi --exclude-module pydoc --exclude-module unittest `
        --distpath "$work\dist" --workpath "$work\build" --specpath "$work" "$root\kopru.py"
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller başarısız' }
    $ErrorActionPreference = 'Stop'
    if (Test-Path "$root\_internal") { Remove-Item -Recurse -Force "$root\_internal" }
    Copy-Item -Recurse "$work\dist\RaiEdition\_internal" "$root\_internal"
    Copy-Item -Force "$work\dist\RaiEdition\RaiEdition.exe" "$root\RaiEdition.exe"
} finally { Pop-Location }
