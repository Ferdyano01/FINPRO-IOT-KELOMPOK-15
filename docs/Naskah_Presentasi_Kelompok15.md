# Naskah Presentasi Final Project IoT — Kelompok 15
**Judul:** CoolMesh RTOS: Sistem Monitoring dan Kontrol Ruang Pendingin Berbasis ESP32 Dual-Core FreeRTOS, painlessMesh, BLE, Blynk & MQTT

---

## Slide 1 — Pembukaan & Judul
> **Pembicara (Ferdyano):**  
> Selamat pagi/siang/malam Bapak/Ibu dosen dan teman-teman sekalian. Kami dari **Kelompok 15** yang beranggotakan Ferdyano, Nicholas Edmund Tanaka, David Alexander, dan Tubagus Daffa akan mempresentasikan proyek akhir kami berjudul **CoolMesh RTOS**, yaitu sistem monitoring dan kontrol ruang pendingin berbasis ESP32 Dual-Core FreeRTOS yang terintegrasi dengan Bluetooth Low Energy, jaringan Mesh, Blynk Cloud, dan MQTT.

## Slide 2 — Latar Belakang & Tujuan Proyek
> **Pembicara (Ferdyano):**  
> Ruang pendingin (*cold storage*) membutuhkan pemantauan suhu, kelembaban, serta status pintu secara real-time. Apabila pintu dibiarkan terbuka terlalu lama atau suhu melewati ambang batas tanpa respon cepat, kualitas barang di dalamnya bisa rusak.  
> Oleh karena itu, kami merancang sistem dua node ESP32 yang mampu berkomunikasi secara lokal via jaringan mesh, mendukung ubah batas suhu lewat BLE tanpa upload ulang firmware, serta terhubung ke cloud untuk pemantauan dan kontrol jarak jauh.

## Slide 3 — Arsitektur Sistem CoolMesh RTOS
> **Pembicara (Nicholas Edmund Tanaka):**  
> Sistem dibagi menjadi dua node utama:
> 1. **Node 1 (`EDGE_01` — `src/edge.cpp`)** bertugas membaca sensor suhu/kelembaban **DHT22** dan sensor pintu magnetik **MC-38**, serta membuka **BLE GATT Server** bernama `CoolMesh-Node1` sehingga petugas dapat mengubah batas suhu maksimal secara langsung menggunakan aplikasi nRF Connect dengan format `MAX:<nilai>`.
> 2. **Node 2 (`Gateway` — `src/gateway.cpp`)** menerima data JSON dari Node 1 melalui **painlessMesh** (`CoolMeshNet`, port `5555`), menampilkannya ke **OLED SSD1306**, mengendalikan **Relay kipas** dan **Buzzer**, lalu meneruskannya ke **Blynk Cloud** serta **MQTT Broker (`broker.hivemq.com`)**.

## Slide 4 — Desain Perangkat Keras & Pinout
> **Pembicara (Nicholas Edmund Tanaka):**  
> Pada perangkat keras, **Node 1 (`edge.cpp`)** menghubungkan sensor **DHT22** ke **GPIO 4**, sensor pintu **MC-38 (NC)** ke **GPIO 33** dengan `INPUT_PULLUP` yang sekaligus berfungsi sebagai *ext0 wakeup*, dan LED built-in pada **GPIO 2** sebagai indikator *heartbeat* 1 detik.  
> Sementara itu, **Node 2 (`gateway.cpp`)** menghubungkan layar **OLED SSD1306** lewat bus I2C **GPIO 21 (SDA)** dan **GPIO 22 (SCL)** pada alamat `0x3C`, modul **Relay kipas** di **GPIO 26**, **Buzzer** di **GPIO 27**, dan tombol fisik **Mute/Ack** (Active LOW) di **GPIO 14**.

## Slide 5 — Arsitektur FreeRTOS Dual-Core & Sinkronisasi
> **Pembicara (David Alexander):**  
> Agar tugas jaringan tidak mengganggu pembacaan sensor maupun respon aktuator, kami memisahkan eksekusi pada kedua core ESP32:
> - Pada **Node 1**: `SensorTask` berjalan di **Core 1** setiap 3 detik menggunakan `vTaskDelayUntil`, sedangkan `MeshCommTask` berjalan di **Core 0**. Keduanya bertukar data melalui `sensorQueue`, sementara `maxTempLimit` dilindungi oleh `configMutex`, dan `heartbeatTimer` berjalan periodik 1 detik.
> - Pada **Node 2**: `CloudMeshTask` berjalan di **Core 0** untuk mengelola `mesh.update()`, `Blynk.run()`, dan `PubSubClient`. Di **Core 1** berjalan `ActuatorTask` setiap 100 ms dan `DisplayTask` setiap 500 ms. Sinkronisasi dijaga dengan `stateMutex`, `i2cMutex`, `alarmBinarySem`, dan `doorGraceTimer`.

## Slide 6 — Fitur Keamanan, Manajemen Daya & Build PlatformIO
> **Pembicara (David Alexander):**  
> Pada sisi kontrol, Node 2 memakai **One-Shot Software Timer (`doorGraceTimer`)** berdurasi **10 detik**. Ketika pintu terbuka, timer mulai menghitung; jika dalam 10 detik pintu belum ditutup kembali, `doorAlarmTriggered` aktif dan membunyikan buzzer. Relay kipas aktif otomatis saat suhu melewati batas atau secara manual lewat Virtual Pin `V3` di Blynk, dan petugas dapat menekan tombol Mute di GPIO 14.  
> Di Node 1, kami menerapkan CPU scaling (**80 MHz** saat aman, **240 MHz** saat darurat). Pada konfigurasi `platformio.ini`, environment `edge` memakai partisi `huge_app.csv` agar gabungan stack Wi-Fi dan BLE (~1,57 MB) muat di flash ESP32, dan kedua environment telah terverifikasi sukses di-build.

## Slide 7 — Penutup
> **Pembicara (Tubagus Daffa):**  
> Dengan arsitektur **CoolMesh RTOS**, seluruh konsep praktikum mulai dari FreeRTOS Dual-Core, Queue, Mutex, Semaphore, Software Timer, BLE GATT, Power Management, hingga konektivitas Mesh, Blynk, dan MQTT berhasil diintegrasikan ke dalam satu sistem monitoring ruang pendingin yang responsif dan andal.  
> Sekian presentasi dari Kelompok 15, terima kasih atas perhatiannya.
