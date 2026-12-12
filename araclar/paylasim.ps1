# Arkadaşlara gönderilecek tek dosyayı üretir: paylasim\RaiEdition.exe
# İçinde: köprü (RaiEdition.exe + _internal), panel penceresi, arayüz, imza fontu ve kurulum ekranı.
# Kişisel hiçbir şey girmez (ayarlar.json, kopru.log, istatistik, site listesi, pyyama).
# Çalışan köprüne dokunmaz; her şey geçici klasörde derlenir.
#   -Marka SYCES  → imza yazısı arkadaşa özel olur; çıktı paylasim\RaiEdition-SYCES.exe
param([string]$Marka = '')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$py = "$env:LOCALAPPDATA\Python\pythoncore-3.15-64\python.exe"
$work = Join-Path $env:TEMP 'raiedition-paylasim'
if (Test-Path $work) { Remove-Item -Recurse -Force $work }
New-Item -ItemType Directory -Force $work | Out-Null
$certifi = & $py -c 'import certifi; print(certifi.where())'

$ErrorActionPreference = 'Continue'  # PyInstaller bilgi satırlarını stderr'e yazar
# 1) köprü (tek klasör)
& $py -m PyInstaller --noconfirm --clean --windowed --name RaiEdition `
    --icon "$root\rai.ico" --version-file "$root\araclar\surum.txt" `
    --add-data "$root\ui\index.html;ui" --add-data "$root\ui\fonts;ui\fonts" --add-data "$certifi;." `
    --hidden-import mini --exclude-module PIL --exclude-module numpy --exclude-module decimal --exclude-module _decimal --exclude-module compression.zstd --exclude-module _zstd --exclude-module xml --exclude-module pyexpat --exclude-module bz2 --exclude-module _bz2 --exclude-module certifi --exclude-module pydoc --exclude-module unittest `
    --distpath "$work\kopru-dist" --workpath "$work\kopru-build" --specpath "$work" "$root\kopru.py" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'köprü derlenemedi' }

# 2) yük: kurulumun açacağı dosyalar
$zip = @"
import zipfile, pathlib, sys
root, dist, out = map(pathlib.Path, sys.argv[1:4])
files = [(p, p.relative_to(dist)) for p in dist.rglob('*') if p.is_file()]
files += [(root / 'ui' / 'index.html', pathlib.Path('ui/index.html')), (root / 'rai.ico', pathlib.Path('rai.ico'))]
files += [(p, pathlib.Path('ui/fonts') / p.name) for p in (root / 'ui' / 'fonts').iterdir() if p.is_file()]
for n in ('RaiPanel.exe', 'Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.WinForms.dll', 'WebView2Loader.dll'):
    files.append((root / 'panel' / n, pathlib.Path('panel') / n))
with zipfile.ZipFile(out, 'w', zipfile.ZIP_LZMA) as z:
    for src, arc in files:
        z.write(src, arc.as_posix())
print(len(files), 'dosya')
"@
& $py -c $zip "$root" "$work\kopru-dist\RaiEdition" "$work\payload.zip"

# 3) kurulum ekranı (tek exe), yük içine gömülü
$name = 'RaiEdition'
$extra = @()
if ($Marka) {
    [IO.File]::WriteAllText("$work\marka.txt", $Marka, (New-Object Text.UTF8Encoding $false))
    $extra = @('--add-data', "$work\marka.txt;.")
    $name = "RaiEdition-$Marka"
}
& $py -m PyInstaller --noconfirm --clean --windowed --onefile --name $name `
    --icon "$root\rai.ico" --version-file "$root\araclar\surum.txt" `
    --add-data "$work\payload.zip;." --add-data "$root\ui\fonts\GreatVibes-Regular.ttf;." --add-data "$root\rai.ico;." @extra `
    --exclude-module PIL --exclude-module numpy --exclude-module decimal --exclude-module _decimal --exclude-module compression.zstd --exclude-module _zstd --exclude-module xml --exclude-module pyexpat --exclude-module bz2 --exclude-module _bz2 --exclude-module certifi --exclude-module pydoc --exclude-module unittest `
    --distpath "$root\paylasim" --workpath "$work\kur-build" --specpath "$work" "$root\kurulum.py" 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'kurulum derlenemedi' }
$ErrorActionPreference = 'Stop'
Get-Item "$root\paylasim\$name.exe" | Select-Object FullName, @{n='MB';e={[math]::Round($_.Length/1MB,1)}}
