# RaiEdition Köprü

Discord ve Roblox'un DNS ve SNI (DPI) engelini aşmak için Windows'ta çalışan yerel bir köprü. VPN değildir: trafik başka bir sunucuya gitmez, yalnızca kendi bilgisayarında çalışır.

![Genel](docs/ekran/genel.jpg)

| Servisler | Siteler | Ayarlar |
|---|---|---|
| ![Servisler](docs/ekran/servis.jpg) | ![Siteler](docs/ekran/site.jpg) | ![Ayarlar](docs/ekran/ayar.jpg) |

## Nasıl çalışır

- **DNS:** Zehirlenmiş sistem DNS'i yerine adresleri DNS-over-HTTPS ile (1.1.1.1 / 8.8.8.8) çözer.
- **SNI bölme:** TLS ClientHello'yu SNI alanının içinden böler, böylece DPI hedef alan adını göremez. Beş strateji var (`tlsrec`, `snibasi`, `coklu`, `tcpseg`, `disorder`). Strateji bulucu hattında çalışanı seçer.
- **Proxy:** `127.0.0.1:8881` adresinde bir HTTP CONNECT proxy açar. Bunu yalnızca köprünün başlattığı Discord ve Roblox kullanır; tarayıcılar için PAC isteğe bağlıdır.
- **Panel:** Arayüz `127.0.0.1:8880` adresinde açılır, WebView2 penceresinde gösterilir. Paneldeki sayfalar:
  - Servis durumu
  - Uygulamalar
  - Engelli siteler
  - Günlük
  - Sorun giderme

Yalnızca Python standart kütüphanesiyle yazıldı; harici paket gerekmez.

## Kurulum

[Releases](../../releases) sayfasından `RaiEdition.exe`'yi indirip çalıştır. Kurulum köprüyü `%LOCALAPPDATA%\RaiEdition` klasörüne kurar, hattına uyan stratejiyi seçer ve Windows açılışına ekler.

## Kaynaktan çalıştırma

```powershell
python kopru.py
```

Python 3.12 veya üstü gerekir.

## Derleme

| Çıktı | Komut | Gerekenler |
|---|---|---|
| `RaiEdition.exe` (köprü) | `araclar\paketle.ps1` | PyInstaller |
| `paylasim\RaiEdition.exe` (tek dosyalık kurulum) | `araclar\paylasim.ps1 [-Marka Isim]` | PyInstaller |
| `panel\RaiPanel.exe` (panel penceresi) | `panel\derle.ps1` | .NET Framework 4.8 `csc` |

Panel penceresini derlemek için `Microsoft.Web.WebView2` NuGet paketindeki `Microsoft.Web.WebView2.Core.dll`, `Microsoft.Web.WebView2.WinForms.dll` ve `WebView2Loader.dll` dosyaları `panel\` klasöründe olmalı.

## Lisans

Kod [MIT](LICENSE) lisanslıdır. Projeyle birlikte gelen üçüncü taraf dosyalarının kendi lisansları var:

- `ui/fonts/GreatVibes-Regular.ttf`: SIL Open Font License 1.1 (`ui/fonts/OFL.txt`)
- `pyyama/cacert.pem`: Mozilla CA sertifika paketi, MPL 2.0
