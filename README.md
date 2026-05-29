# Foto Tekrar Bulucu

Bu proje, aynı veya benzer fotoğrafları bulup gruplar halinde gösteren bir Streamlit uygulamasıdır.
Kullanıcı her grupta bir dosya seçer, diğerleri silinmez; karantina klasörüne taşınır.

HEIC/HEIF dosyaları da desteklenir (pillow-heif ile).

## Kurulum

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Çalıştırma

```bash
streamlit run app.py
```

## TimeBased Organizer (ayri sayfa)

- Sol menuden `TimeBased Organizer` sayfasina gecin.
- Kaynak klasor ve `TimeBased` hedef klasorunu secin.
- Plan olusturup onizleyin.
- Uygularsaniz dosyalar `TimeBased/<tarih_kaynagi>/<YYYYMM>` klasorlerine tasinir.
- Isterseniz tasima sonrasinda `scan_cache` icindeki `file_path` alanlari da otomatik guncellenir.

Resim zamani bulma sirasi:

1. EXIF tarih alanlari (`DateTimeOriginal`, `DateTimeDigitized`, `DateTime`)
2. PNG metadata tarih alanlari (`creation_time`, `date:create`, vb.)
3. Dosya sistemindeki `mtime` (son degisiklik zamani) fallback

## Video Tekrar Bulucu (ayri sayfa)

- Sol menuden `Video Duplicate Finder` sayfasina gecin.
- Video klasoru ve karantina klasorunu secin.
- `Videolari Tara` ile benzer veya birebir ayni videolari gruplar halinde bulun.
- Her grup icin bir videoyu birakip digerlerini karantinada `YYYYMM/<zaman-damgasi>` altina tasiyabilirsiniz.

Video benzerligi nasil hesaplanir:

1. Dosya bazli birebir eslesme icin SHA-256 hash
2. Her videodan ornek kareler alinir
3. Karelerin pHash degerleri cogunluk-bit yontemiyle tek bir video imzasina indirgenir
4. Hamming mesafesi ile benzer gruplar bulunur

Video zamani bulma sirasi:

1. ffprobe metadata alanlari (`creation_time`, `com.apple.quicktime.creationdate`, `date`, `date_utc`)
2. Dosya sistemindeki `mtime` (son degisiklik zamani) fallback

Video sayfasinda da `PostgreSQL cache kullan` secenegi vardir:

- Daha once taranmis ve degismemis videolar tekrar analiz edilmez.
- Yari da kalan taramalar sonraki calistirmada hizli sekilde devam eder.
- Karantinaya tasinan videolarin DB kayitlari `quarantined` olarak guncellenir.

## Video TimeBased Organizer (ayri sayfa)

- Sol menuden `Video TimeBased Organizer` sayfasina gecin.
- Kaynak video klasoru ve `TimeBasedVideo` hedef klasorunu secin.
- Plan olusturup onizleyin.
- Uygularsaniz videolar `TimeBasedVideo/<tarih_kaynagi>/<YYYYMM>` klasorlerine tasinir.
- Isterseniz tasima sonrasinda `scan_cache` icindeki `file_path` alanlari da otomatik guncellenir.
- DB kapaliyken tasima olduysa, ayni sayfadaki `TimeBasedVideo ile DB'yi senkronize et` bolumunden sonradan eslestirme yapip DB path'lerini guncelleyebilirsiniz.

## Media Gallery (ayri sayfa)

- Sol menuden `Media Gallery` sayfasina gecin.
- Resim ve video icin ayri sekmelerden `TimeBased` / `TimeBasedVideo` klasorlerini yil-ay filtresi ile gezebilirsiniz.
- `Metadata kaynaklilari goster` ve `Mtime kaynaklilari goster` checkbox'lari ile gorunumu ayirabilirsiniz.
- Mtime kaynakli dosyalarda ay/yil tahmini yapip secili dosyalari `metadata_manual/<YYYYMM>` altina yeniden tasiyabilirsiniz.

## Appsettings benzeri ayar dosyasi

- Uygulama ayarlari `appsettings.json` dosyasinda saklanir.
- Fotoğraf klasörü, karantina klasörü ve PostgreSQL DSN uygulama açılışında otomatik yüklenir.
- `Taramayı Başlat` dediğinizde güncel alanlar otomatik kaydedilir.

## PostgreSQL cache (kaldığı yerden devam)

Uygulama içinde `PostgreSQL cache kullan` seçeneğini açıp bir `PostgreSQL DSN` girin.

Örnek DSN:

```text
postgresql://postgres:postgres@localhost:5432/photo_archive
```

Bu açıkken:

- Daha önce taranmış ve değişmemiş dosyalar tekrar hashlenmez.
- Sonuçlar `scan_cache` tablosuna yazılır.
- Program yarıda kalırsa aynı klasörü tekrar başlattığınızda kaldığı yerden devam eder.
- `scan_cache klasör özeti` panelinde seçili klasör ve son taranan klasörler için özet metrikler görünür.

## Nasıl çalışır?

- Birebir aynı dosyalar: SHA-256 içerik hash ile bulunur.
- Benzer dosyalar: perceptual hash (pHash) + Hamming mesafesi ile gruplanır.
- Seçilmeyen dosyalar: zaman damgalı alt klasörle karantinaya taşınır.
- Tarama sırasında canlı ilerleme görünür; Duraklat / Devam Et / Taramayı Durdur kontrolleri vardır.
- Performans modu ile paralel tarama (worker sayısı ayarlanabilir), klasör cache ön yükleme ve toplu DB yazma yapılır.

## Güvenlik önerisi

İlk kullanımda küçük bir klasörle test edin. Karantina klasörünü yedek diskte tutmanız önerilir.
