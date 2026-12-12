# RaiPanel.exe'yi derler. .NET Framework 4.8 içindeki csc.exe yeterli; SDK gerekmez.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$csc = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$icon = Join-Path (Split-Path $here) 'rai.ico'
$iconArg = if (Test-Path $icon) { "/win32icon:$icon" } else { '' }
Push-Location $here
try {
    & $csc /nologo /target:winexe /platform:x64 /optimize+ /codepage:65001 $iconArg /out:RaiPanel.exe `
        /r:System.Windows.Forms.dll /r:System.Drawing.dll `
        /r:Microsoft.Web.WebView2.Core.dll /r:Microsoft.Web.WebView2.WinForms.dll RaiPanel.cs
    if ($LASTEXITCODE -ne 0) { throw "derleme başarısız" }
} finally { Pop-Location }
