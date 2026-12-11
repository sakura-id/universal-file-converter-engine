# Universal File Converter Engine

Engine converter file universal: menerima **semua jenis file kecuali audio
dan video**, dan mengonversinya ke format file lain — bukan hanya pasangan
format tertentu. Format yang belum dikenal pun tetap diterima dan
dikonversi lewat fallback generik (arsip, base64/hex, dokumen metadata),
jadi tidak ada file yang ditolak hanya karena formatnya asing. Satu-satunya
yang ditolak adalah audio dan video, baik sebagai sumber maupun target.

## Arsitektur: 6 engine × 5 worker × 30 pekerjaan

```
                 ┌─ engine-1 ─ worker-1..5 ─┐
                 ├─ engine-2 ─ worker-1..5 ─┤
  request ──► FIFO queue ─ engine-3 ─ worker-1..5 ─┤  30 job/engine
                 ├─ engine-4 ─ worker-1..5 ─┤  = 180 job bersamaan
                 ├─ engine-5 ─ worker-1..5 ─┤
                 └─ engine-6 ─ worker-1..5 ─┘
```

- **6 engine** berjalan sekaligus.
- Setiap engine punya **5 worker**.
- Setiap engine menerima **30 pekerjaan sekaligus** (6 job per worker),
  total **180 pekerjaan bersamaan**.
- Pekerjaan berikutnya **mengantri FIFO** dan otomatis diambil worker yang
  bebas — client tidak perlu retry.
- Setiap job mencatat engine + worker yang menanganinya; `GET /stats`
  menampilkan keadaan live semua engine dan worker.

## Format yang didukung

| Kategori | Contoh format | Mesin konversi |
|---|---|---|
| Dokumen | pdf, doc, docx, odt, rtf, epub, mobi, azw3, fb2, djvu, xps, ps, eps | LibreOffice, Pandoc, Calibre, reader/writer bawaan |
| Spreadsheet | xls, xlsx, ods, csv, tsv, numbers, dbf | LibreOffice, reader/writer xlsx bawaan |
| Presentasi | ppt, pptx, odp, key | LibreOffice, ekstraksi teks bawaan |
| Gambar | png, jpg, webp, gif, bmp, tif, ico, avif, heic, svg, psd, raw… | Pillow, rsvg/inkscape/cairosvg |
| Data | json, jsonl, yaml, toml, ini, env, xml, csv, tsv | parser/emitter bawaan (field-by-field) |
| Teks & kode | txt, md, rst, tex, html, log, semua source code | bawaan + Pandoc |
| Arsip | zip, tar, tar.gz, tar.bz2, tar.xz, gz, bz2, xz, 7z, rar, jar, apk, iso… | bawaan + py7zr/7z/unrar |
| Font | ttf, otf, woff, woff2 | fontTools |
| Model 3D/CAD | stl, obj, ply, gltf, glb, dxf, dwg, step | trimesh (opsional) |
| Encoding | b64, base64, hex, bin, dat | bawaan |
| **Format apa pun lainnya** | ekstensi tak dikenal sekalipun | fallback generik |
| ~~Audio / Video~~ | ~~mp3, wav, flac, mp4, mkv, webm…~~ | **ditolak** |

Catatan jujur soal "semua ke semua": konversi semantik antar format yang
tidak berhubungan (mis. `.exe` → `.docx` yang bermakna) memang tidak ada di
converter mana pun. Engine ini menangani semua pasangan yang punya makna
lewat converter di atas, dan untuk sisanya tetap menghasilkan file target
yang valid berisi konten sumber (dokumen metadata + base64, arsip, atau
passthrough byte) — strategi yang dipakai selalu dilaporkan di hasil job,
tidak pernah sekadar ganti ekstensi diam-diam.

## Menjalankan

### Docker (disarankan — semua tool eksternal ikut terpasang)

```bash
docker compose up --build
# API di http://localhost:8080
```

### Python langsung (inti engine hanya butuh standard library)

```bash
pip install -r requirements.txt   # opsional: Pillow, PyYAML, fontTools, py7zr, pypdf
python app.py                     # atau: python -m converter_engine serve --port 8080
```

LibreOffice/Pandoc dipakai otomatis bila terpasang di sistem.

## API

```bash
# Sinkron: upload → tunggu (mengantri bila 180 slot penuh) → unduh hasil
curl -F file=@laporan.docx -F to=pdf http://localhost:8080/convert -o laporan.pdf

# Raw body juga bisa
curl --data-binary @data.csv "http://localhost:8080/convert?filename=data.csv&to=xlsx" -o data.xlsx

# Asinkron: dapat job id, pantau status + posisi antrian
curl -F file=@foto.png -F to=webp http://localhost:8080/jobs
curl http://localhost:8080/jobs/<id>
curl http://localhost:8080/jobs/<id>/download -o foto.webp

# Info
curl http://localhost:8080/health    # ringkasan topologi
curl http://localhost:8080/stats     # 6 engine, 30 worker, aktif/antri/selesai
curl http://localhost:8080/formats   # daftar format + audio/video yang diblokir
```

## CLI

```bash
python -m converter_engine convert laporan.docx --to pdf
python -m converter_engine convert data.json data.yaml
python -m converter_engine formats
```

## Konfigurasi (environment)

| Variabel | Default | Keterangan |
|---|---|---|
| `ENGINE_COUNT` | `6` | jumlah engine |
| `WORKERS_PER_ENGINE` | `5` | worker per engine |
| `JOBS_PER_ENGINE` | `30` | job bersamaan per engine |
| `PORT` / `HOST` | `8080` / `0.0.0.0` | alamat API |
| `MAX_UPLOAD_MB` | `100` | batas ukuran upload |
| `API_KEY` | _(kosong)_ | bila diisi, wajib header `X-API-Key` |
| `DATA_DIR` | `data` | folder penyimpanan job |

## Struktur kode

```
converter_engine/
├── formats.py     # registry format + blokir audio/video
├── converters.py  # strategi konversi: semantik dulu, fallback generik terakhir
├── engine.py      # pool 6 engine × 5 worker × 30 job + antrian FIFO
├── server.py      # HTTP API (standard library saja)
└── cli.py         # CLI convert/serve/formats
tests/             # unit test converter + topologi/antrian engine
Dockerfile         # Python + LibreOffice + Pandoc + tool pendukung
docker-compose.yml
```

## Test

```bash
python -m unittest discover -s tests -v
```

Test mencakup: penolakan audio/video dua arah, dokumen/data/arsip/gambar,
format tak dikenal, topologi persis 6×5×30=180, dan perilaku antrian saat
job melebihi kapasitas (termasuk 200 job ke pool ukuran penuh).
