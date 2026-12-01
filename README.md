# CoolMesh RTOS — Sistem Monitoring & Kontrol Ruang Pendingin Berbasis ESP32

Proyek Final Project IoT **Kelompok 15** yang mengimplementasikan arsitektur **Dual-Node ESP32** berbasis **FreeRTOS Dual-Core**, **BLE GATT**, **painlessMesh**, **OLED I2C**, **Blynk Cloud**, dan **MQTT** untuk pemantauan suhu, kelembaban, status pintu ruang pendingin, serta kontrol aktuator otomatis dan manual.

## Anggota Kelompok 15

| Nama | NPM |
| --- | --- |
| Ferdyano | 2406353723 |
| Nicholas Edmund Tanaka | 2406352986 |
| David Alexander | 2406351592 |
| Tubagus Daffa | - |

---

## Arsitektur Sistem

![Arsitektur Sistem CoolMesh RTOS](docs/images/arsitektur_sistem.png)

Sistem terdiri dari dua node ESP32 (`board = esp32dev`, framework Arduino):

1. **Node 1 — Edge Sensor & BLE Configuration (`src/edge.cpp`, `EDGE_01`)**
   - Membaca sensor suhu & kelembaban **DHT22** (`GPIO 4`) dan sensor pintu magnetik **MC-38 NC** (`GPIO 33`, `INPUT_PULLUP`).
   - Menyediakan **BLE GATT Server** (`CoolMesh-Node1`) agar batas suhu maksimal (`maxTempLimit`, default `28.0 °C`) dapat diubah secara dinamis via aplikasi nRF Connect dengan format `MAX:<nilai>` (contoh: `MAX:26.5`).
   - Mengirim payload telemetry JSON melalui jaringan mesh **painlessMesh** (`CoolMeshNet`, port `5555`).
   - Menerapkan manajemen daya **CPU Frequency Scaling** (`80 MHz` saat kondisi aman dan `240 MHz` saat darurat) serta konfigurasi `esp_sleep_enable_ext0_wakeup(GPIO_NUM_33, 1)`.

2. **Node 2 — Gateway, Display, Aktuator & Cloud Bridge (`src/gateway.cpp`)**
   - Menerima data JSON dari `EDGE_01` via `painlessMesh` pada channel Wi-Fi yang sama dengan router/hotspot.
   - Menampilkan status suhu, batas suhu, kelembaban, pintu, relay, dan status `AMAN` / `[!] DARURAT` pada **OLED SSD1306 128x64 I2C** (`GPIO 21` SDA, `GPIO 22` SCL, alamat `0x3C`).
   - Mengendalikan **Relay Kipas** (`GPIO 26`), **Buzzer Alarm** (`GPIO 27`), dan **Tombol Mute/Ack** (`GPIO 14`, Active LOW).
   - Menggunakan **One-Shot Software Timer** (`10 detik`) untuk memicu alarm apabila pintu dibiarkan terbuka lebih dari 10 detik.
   - Meneruskan data ke **Blynk Cloud** (`V0` suhu, `V1` kelembaban, `V2` status pintu, `V3` manual override kipas) dan **MQTT** (`broker.hivemq.com:1883`, topic `coolmesh/ui/telemetry`).

---

## Pembagian Task FreeRTOS & Sinkronisasi

![Pembagian Task Dual-Core FreeRTOS](docs/images/rtos_dual_core.png)

### Node 1 (`src/edge.cpp`)
- **Core 1 — `SensorTask`** (Prioritas `3`, Stack `4096`, periodik `3000 ms` via `vTaskDelayUntil`): membaca DHT22 & MC-38, mengirim `SensorData_t` ke `sensorQueue`, serta mengatur frekuensi CPU (`80 MHz` / `240 MHz`).
- **Core 0 — `MeshCommTask`** (Prioritas `2`, Stack `6144`): menjalankan `mesh.update()`, mengambil data dari `sensorQueue`, dan melakukan `mesh.sendBroadcast()` dalam format JSON.
- **Sinkronisasi & Timer:** `sensorQueue` (kapasitas `5`), `configMutex` (melindungi `maxTempLimit`), dan `heartbeatTimer` (periodik `1000 ms` pada `GPIO 2`).

### Node 2 (`src/gateway.cpp`)
- **Core 0 — `CloudMeshTask`** (Prioritas `2`, Stack `6144`): menjalankan `mesh.update()`, `Blynk.run()`, reconnect & loop MQTT (`broker.hivemq.com`), serta publish telemetry tiap `3000 ms`.
- **Core 1 — `ActuatorTask`** (Prioritas `3`, Stack `3072`, periodik `100 ms`): membaca tombol mute (`GPIO 14`), mengaktifkan relay kipas (`overheat || fanManualOverride`), dan mengaktifkan buzzer (`(overheat || doorAlarmTriggered) && !buzzerMuted`).
- **Core 1 — `DisplayTask`** (Prioritas `1`, Stack `4096`, periodik `500 ms`): memperbarui tampilan OLED dengan pengamanan `i2cMutex` dan flag `oledReady`.
- **Sinkronisasi & Timer:** `stateMutex`, `i2cMutex`, `alarmBinarySem`, dan `doorGraceTimer` (One-Shot `10000 ms`).

---

## Konfigurasi Pinout Hardware

![Konfigurasi Pinout Hardware ESP32](docs/images/wiring_pinout.png)

| Node | Komponen | Pin ESP32 | Keterangan |
| --- | --- | --- | --- |
| Node 1 (`edge.cpp`) | Sensor DHT22 | `GPIO 4` | Pembacaan suhu (°C) dan kelembaban (%) |
| Node 1 (`edge.cpp`) | Sensor Pintu MC-38 (NC) | `GPIO 33` | `INPUT_PULLUP` (`LOW` tertutup, `HIGH` terbuka) + `ext0` wakeup |
| Node 1 (`edge.cpp`) | LED Built-in | `GPIO 2` | Indikator heartbeat `1000 ms` |
| Node 2 (`gateway.cpp`) | OLED SSD1306 (SDA / SCL) | `GPIO 21` / `GPIO 22` | Bus I2C alamat `0x3C` |
| Node 2 (`gateway.cpp`) | Modul Relay Kipas | `GPIO 26` | Aktif saat `temp > limit` atau `V3 == 1` |
| Node 2 (`gateway.cpp`) | Buzzer Alarm | `GPIO 27` | Aktif saat darurat dan belum di-mute |
| Node 2 (`gateway.cpp`) | Tombol Mute/Ack | `GPIO 14` | `INPUT_PULLUP`, Active `LOW` |

---

## Cara Build & Upload (PlatformIO)

1. Lengkapi kredensial pada [src/gateway.cpp](src/gateway.cpp):
   - `BLYNK_TEMPLATE_ID`, `BLYNK_AUTH_TOKEN`
   - `WIFI_SSID`, `WIFI_PASS` (pastikan jaringan Wi-Fi **2.4 GHz**; jika bukan channel `1`, samakan channel pada `src/edge.cpp`).
2. Build semua environment:
   ```bash
   pio run
   ```
   *(Environment `edge` menggunakan `board_build.partitions = huge_app.csv` di [platformio.ini](platformio.ini) agar gabungan library Wi-Fi dan BLE muat pada flash ESP32.)*
3. Upload ke masing-masing board ESP32:
   ```bash
   pio run -e edge -t upload
   pio run -e gateway -t upload
   ```

---

## Dokumentasi & Materi Presentasi

- Laporan Word: [docs/Laporan_Finpro_CoolMesh_Kelompok15.docx](docs/Laporan_Finpro_CoolMesh_Kelompok15.docx)
- Slide Presentasi: [docs/Presentasi_Finpro_CoolMesh_Kelompok15.pptx](docs/Presentasi_Finpro_CoolMesh_Kelompok15.pptx)
- Naskah Presentasi: [docs/Naskah_Presentasi_Kelompok15.md](docs/Naskah_Presentasi_Kelompok15.md)
