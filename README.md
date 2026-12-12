# Universal File Converter Engine

Engine converter file universal: **semua jenis file bisa dikonversi ke
file lain, dan user yang menentukan file A mau dijadikan file apa** —
engine tidak mengatur atau membatasi pasangan formatnya. `docx → pdf`
bisa, `pdf → docx` juga bisa, `png → xlsx`, `csv → png`, `zip → pptx`,
sampai format asing sekalipun: semua pasangan diterima dan diproses
bolak-balik. Satu-satunya pengecualian adalah audio dan video, baik
sebagai sumber maupun target.

## Arsitektur: 6 engine × 5 worker × 20 pekerjaan per worker

```
                 ┌─ engine-1 ─ worker-1..5 ─┐
                 ├─ engine-2 ─ worker-1..5 ─┤
  request ──► FIFO queue ─ engine-3 ─ worker-1..5 ─┤  100 job/engine
                 ├─ engine-4 ─ worker-1..5 ─┤  = 600 job bersamaan
                 ├─ engine-5 ─ worker-1..5 ─┤
                 └─ engine-6 ─ worker-1..5 ─┘
```

- **6 engine** berjalan sekaligus.
- Setiap engine punya **5 worker**.
- Setiap worker mengerjakan **20 pekerjaan sekaligus**, jadi setiap
  engine menerima **100 pekerjaan bersamaan** (5 worker × 20), total
  **600 pekerjaan bersamaan**.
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

Cara engine memenuhi pasangan apa pun yang dipilih user: pasangan yang
punya converter semantik diproses dengan converter itu (LibreOffice,
Pandoc, Pillow, parser data, dan sebagainya). Pasangan lain diproses
lewat lapisan *any-to-any*: isi file sumber direduksi menjadi
representasinya (teks, data, atau metadata + konten asli), lalu ditulis
sebagai file valid persis seperti jenis yang diminta user — misalnya teks
dirender menjadi gambar, dokumen menjadi slide, data menjadi database
SQLite, dan seterusnya. Strategi yang dipakai selalu dilaporkan di hasil
job, tidak pernah sekadar ganti ekstensi diam-diam.

Contoh bolak-balik (semua teruji):

```bash
curl -F file=@laporan.docx -F to=pdf  http://localhost:8080/convert -o laporan.pdf
curl -F file=@laporan.pdf  -F to=docx http://localhost:8080/convert -o laporan.docx
curl -F file=@data.csv     -F to=png  http://localhost:8080/convert -o data.png
curl -F file=@foto.png     -F to=xlsx http://localhost:8080/convert -o foto.xlsx
```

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
# Sinkron: upload → tunggu (mengantri bila 600 slot penuh) → unduh hasil
curl -F file=@laporan.docx -F to=pdf http://localhost:8080/convert -o laporan.pdf

# Raw body juga bisa
curl --data-binary @data.csv "http://localhost:8080/convert?filename=data.csv&to=xlsx" -o data.xlsx

# Asinkron: dapat job id, pantau status + posisi antrian
curl -F file=@foto.png -F to=webp http://localhost:8080/jobs
curl http://localhost:8080/jobs/<id>
curl http://localhost:8080/jobs/<id>/download -o foto.webp

# Upload dulu, convert kemudian (ala converter umumnya):
# file tersimpan di engine, request convert hanya menyebut upload_id
curl -F file=@laporan.docx http://localhost:8080/uploads
# -> {"upload_id": "...", "filename": "laporan.docx", "size": ...}
curl -F upload_id=<id> -F to=pdf http://localhost:8080/convert -o laporan.pdf
# PDF tools juga menerima upload_ids=<id1>,<id2> sebagai pengganti file

# PDF tools (ala iLovePDF): gabung, pisah, ambil halaman, putar, hapus halaman
# Urutan file merge = urutan upload (field 'files' diulang)
curl -F files=@bab1.pdf -F files=@bab2.pdf http://localhost:8080/pdf/merge -o buku.pdf
# Pisah: tiap halaman jadi file sendiri (zip), per rentang, per N halaman,
# atau ambil halaman tertentu jadi satu PDF (mode=extract)
curl -F file=@buku.pdf -F mode=all http://localhost:8080/pdf/split -o buku-split.zip
curl -F file=@buku.pdf -F mode=ranges -F ranges=1-3,4-6 http://localhost:8080/pdf/split -o bagian.zip
curl -F file=@buku.pdf -F mode=every -F every=10 http://localhost:8080/pdf/split -o bagian.zip
curl -F file=@buku.pdf -F mode=extract -F ranges=2,5-7 http://localhost:8080/pdf/split -o pilihan.pdf
curl -F file=@buku.pdf -F degrees=90 -F pages=2 http://localhost:8080/pdf/rotate -o buku-putar.pdf
curl -F file=@buku.pdf -F pages=2,5-7 http://localhost:8080/pdf/remove-pages -o buku-bersih.pdf
curl -F file=@buku.pdf http://localhost:8080/pdf/info   # jumlah halaman + metadata
# Spesifikasi halaman 1-based: '1-3,5,7-' ; PDF berpassword: tambah -F password=...
# Nama hasil bisa diatur: -F name=hasil.pdf

# Info
curl http://localhost:8080/health    # ringkasan topologi
curl http://localhost:8080/stats     # 6 engine, 30 worker, aktif/antri/selesai
curl http://localhost:8080/formats   # daftar format + audio/video yang diblokir
```

## CLI

```bash
python -m converter_engine convert laporan.docx --to pdf
python -m converter_engine convert data.json data.yaml
python -m converter_engine merge bab1.pdf bab2.pdf -o buku.pdf
python -m converter_engine split buku.pdf --mode ranges --ranges 1-3,4-6 -o bagian/
python -m converter_engine formats
```

## Konfigurasi (environment)

| Variabel | Default | Keterangan |
|---|---|---|
| `ENGINE_COUNT` | `6` | jumlah engine |
| `WORKERS_PER_ENGINE` | `5` | worker per engine |
| `JOBS_PER_WORKER` | `20` | job bersamaan per worker |
| `JOBS_PER_ENGINE` | `100` | job bersamaan per engine |
| `PORT` / `HOST` | `8080` / `0.0.0.0` | alamat API |
| `MAX_UPLOAD_MB` | `100` | batas ukuran upload |
| `API_KEY` / `API_KEYS` | _(kosong)_ | bila diisi, wajib header `X-API-Key` (atau `Authorization: Bearer`) untuk convert/jobs/stats/pdf-tools; `API_KEYS` beberapa kunci dipisah koma untuk rotasi. Deploy publik wajib mengisi |
| `PUBLIC_API_KEYS` | _(kosong)_ | kunci terbatas untuk web publik (terlihat di JS browser): hanya convert + PDF tools, tidak bisa stats/job orang, tetap kena rate limit |
| `RATE_LIMIT_PER_MINUTE` | `60` | batas request konversi per IP per menit (0 = mati), kelebihan dijawab 429 + `Retry-After` |
| `MAX_CONCURRENT_PER_IP` | `10` | job bersamaan maksimum per IP |
| `MAX_INFLIGHT_JOBS` | `500` | job antri+jalan maksimum global sebelum 429 |
| `PDF_MAX_FILES` | `50` | file maksimum sekali merge (0 = tanpa batas) |
| `PDF_MAX_PAGES` | `2000` | halaman maksimum yang disentuh satu operasi PDF (0 = tanpa batas) |
| `CORS_ALLOW_ORIGIN` | `*` | origin browser yang diizinkan: daftar persis, wildcard satu tingkat `https://*.sbmedia.my.id`, atau `*` |
| `DATA_DIR` | `data` | folder penyimpanan job |
| `FORGEBASE_SERVICE_KEY` | _(kosong)_ | kunci service ForgeBase (`fbk_...`); bila diisi, tiap job dicatat ke tabel `conversion_jobs` dan hasil diunggah ke bucket `conversion_files` + signed URL. Rahasia server, jangan pernah masuk repo/browser |
| `FORGEBASE_URL` / `FORGEBASE_PUBLIC_URL` | `https://forgebase.sbmedia.my.id` | alamat API yang dipanggil engine / alamat publik untuk URL unduhan |
| `FORGEBASE_PROJECT_REF` / `FORGEBASE_BUCKET` | `universal-file-converter` / `conversion_files` | proyek dan bucket ForgeBase tujuan |

## Struktur kode

```
converter_engine/
├── formats.py     # registry format + blokir audio/video
├── converters.py  # strategi konversi: semantik dulu, fallback generik terakhir
├── engine.py      # pool 6 engine × 5 worker × 20 job/worker + antrian FIFO
├── pdftools.py    # merge/split/extract/rotate/remove-pages/info PDF (pypdf)
├── limits.py      # API key, CORS wildcard, rate limit + admission control
├── forgebase.py   # pencatatan job + hasil ke ForgeBase (opsional)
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
format tak dikenal, topologi persis 6×5×20=600, dan perilaku antrian saat
job melebihi kapasitas (termasuk 200 job ke pool ukuran penuh).

## Deploy & pindah VM

Seluruh engine ada di folder ini saja — pindah VM/PaaS tidak perlu
membangun ulang. Lihat [docs/DEPLOY.md](docs/DEPLOY.md) untuk checklist
deploy (termasuk PaaS), dan `./scripts/package.sh` untuk membuat tarball
portabel berisi semua kode + konfigurasi. UI converter dibangun terpisah
dan terhubung ke engine ini hanya lewat HTTP API (CORS + `API_KEY`
didukung).
