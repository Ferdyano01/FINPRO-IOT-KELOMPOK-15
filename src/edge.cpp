#include <Arduino.h>
#if __has_include(<DHT.h>)
#include <DHT.h>
#else
#include <math.h>

#ifndef DHT22
#define DHT22 22
#endif

// Built-in fallback for builds where the DHT sensor library is not installed.
// It implements the DHT22/DHT11 read API used by this node.
class DHT {
public:
    DHT(uint8_t pin, uint8_t type) : _pin(pin), _type(type) {}

    void begin() {
        pinMode(_pin, INPUT_PULLUP);
    }

    float readTemperature() {
        float temperature, humidity;
        if (!readValues(temperature, humidity)) return NAN;
        return temperature;
    }

    float readHumidity() {
        float temperature, humidity;
        if (!readValues(temperature, humidity)) return NAN;
        return humidity;
    }

private:
    uint8_t _pin;
    uint8_t _type;

    bool waitLevel(uint8_t level, uint32_t timeoutUs) {
        uint32_t start = micros();
        while (digitalRead(_pin) != level) {
            if ((uint32_t)(micros() - start) > timeoutUs) return false;
        }
        return true;
    }

    bool readValues(float &temperature, float &humidity) {
        uint8_t data[5] = {0};

        noInterrupts();
        pinMode(_pin, OUTPUT);
        digitalWrite(_pin, LOW);
        delay(1);
        digitalWrite(_pin, HIGH);
        delayMicroseconds(30);
        pinMode(_pin, INPUT_PULLUP);

        if (!waitLevel(LOW, 100) || !waitLevel(HIGH, 100) || !waitLevel(LOW, 100)) {
            interrupts();
            return false;
        }

        for (uint8_t i = 0; i < 40; i++) {
            if (!waitLevel(HIGH, 100)) {
                interrupts();
                return false;
            }
            uint32_t pulseStart = micros();
            if (!waitLevel(LOW, 100)) {
                interrupts();
                return false;
            }
            if ((uint32_t)(micros() - pulseStart) > 40)
                data[i / 8] |= (uint8_t)(1 << (7 - (i % 8)));
        }
        interrupts();

        if (data[4] != (uint8_t)(data[0] + data[1] + data[2] + data[3]))
            return false;

        humidity = ((uint16_t)data[0] << 8 | data[1]) / 10.0f;
        uint16_t tempRaw = (uint16_t)data[2] << 8 | data[3];
        temperature = (tempRaw & 0x8000 ? -(tempRaw & 0x7FFF) : tempRaw) / 10.0f;
        return true;
    }
};
#endif
#include <painlessMesh.h>
#include <ArduinoJson.h>
#include <BLEDevice.h>
#include <BLEServer.h>
#include <BLEUtils.h>
#include "esp_sleep.h"

// --- PINOUT NODE 1 ---
#define DHTPIN 4          // P4
#define DHTTYPE DHT22
#define DOOR_PIN 33       // P33 (RTC GPIO untuk ext0 wakeup)
#define LED_BUILTIN_PIN 2

// --- KONFIGURASI MESH ---
#define MESH_PREFIX "CoolMeshNet"
#define MESH_PASSWORD "coolmeshpass"
#define MESH_PORT 5555

// --- KONFIGURASI BLE (MODUL 6) ---
#define SERVICE_UUID        "4fafc201-1fb5-459e-8fcc-c5c9c331914b"
#define CHARACTERISTIC_UUID "beb5483e-36e1-4688-b7f5-ea07361b26a8"

DHT dht(DHTPIN, DHTTYPE);
Scheduler userScheduler;
painlessMesh mesh;

// --- MODUL 3: STRUCT & QUEUE ---
typedef struct {
    float temperature;
    float humidity;
    bool doorOpen;
    float maxTempThreshold;
    uint32_t freeHeap;
} SensorData_t;

QueueHandle_t sensorQueue;

// --- MODUL 4: MUTEX ---
SemaphoreHandle_t configMutex;
float maxTempLimit = 28.0; // Default batas suhu (bisa diubah via BLE)

// --- MODUL 5: SOFTWARE TIMER ---
TimerHandle_t heartbeatTimer;

void heartbeatCallback(TimerHandle_t xTimer) {
    digitalWrite(LED_BUILTIN_PIN, !digitalRead(LED_BUILTIN_PIN));
}

// Callback BLE saat HP mengirim teks misal: "MAX:26.5"
class ConfigCallbacks : public BLECharacteristicCallbacks {
    void onWrite(BLECharacteristic *pCharacteristic) {
        std::string value = pCharacteristic->getValue();
        if (value.length() > 4 && value.rfind("MAX:", 0) == 0) {
            float newLimit = atof(value.substr(4).c_str());
            if (newLimit > 0 && newLimit < 100) {
                if (xSemaphoreTake(configMutex, portMAX_DELAY)) {
                    maxTempLimit = newLimit;
                    xSemaphoreGive(configMutex);
                    Serial.printf("[BLE] Batas suhu baru diset ke: %.1f C\n", newLimit);
                }
            }
        }
    }
};

// --- MODUL 1 & 2: TASK CORE 1 (BACA SENSOR) ---
void SensorTask(void *pvParameters) {
    TickType_t xLastWakeTime = xTaskGetTickCount();
    const TickType_t xFrequency = pdMS_TO_TICKS(3000); // Baca tiap 3 detik

    for (;;) {
        float t = dht.readTemperature();
        float h = dht.readHumidity();
        // MC-38 NC: saat pintu tertutup nyambung ke GND (LOW), saat terbuka terputus (HIGH)
        bool isDoorOpen = (digitalRead(DOOR_PIN) == HIGH);

        if (isnan(t) || isnan(h)) {
            Serial.println("[Sensor] Gagal baca DHT22, gunakan nilai dummy sementara.");
            t = 25.0;
            h = 60.0;
        }

        float currentLimit = 28.0;
        if (xSemaphoreTake(configMutex, pdMS_TO_TICKS(100))) {
            currentLimit = maxTempLimit;
            xSemaphoreGive(configMutex);
        }

        SensorData_t data;
        data.temperature = t;
        data.humidity = h;
        data.doorOpen = isDoorOpen;
        data.maxTempThreshold = currentLimit;
        data.freeHeap = ESP.getFreeHeap();

        xQueueSend(sensorQueue, &data, 0);

        // --- MODUL 8: POWER MANAGEMENT (CPU SCALING & LIGHT SLEEP) ---
        if (!isDoorOpen && t < currentLimit) {
            if (getCpuFrequencyMhz() != 80) {
                setCpuFrequencyMhz(80); // Turunkan clock saat kondisi aman
            }
            Serial.printf("[Power] Aman. CPU 80MHz | Stack sisa: %u words | Heap: %u bytes\n",
                          uxTaskGetStackHighWaterMark(NULL), data.freeHeap);
        } else {
            if (getCpuFrequencyMhz() != 240) {
                setCpuFrequencyMhz(240); // Naikkan clock penuh saat darurat
            }
        }

        vTaskDelayUntil(&xLastWakeTime, xFrequency);
    }
}

// --- MODUL 1 & 2: TASK CORE 0 (KOMUNIKASI MESH) ---
void MeshCommTask(void *pvParameters) {
    SensorData_t receivedData;

    for (;;) {
        mesh.update();

        if (xQueueReceive(sensorQueue, &receivedData, pdMS_TO_TICKS(50)) == pdPASS) {
            StaticJsonDocument<256> doc;
            doc["node"] = "EDGE_01";
            doc["temp"] = receivedData.temperature;
            doc["hum"] = receivedData.humidity;
            doc["door"] = receivedData.doorOpen ? 1 : 0;
            doc["limit"] = receivedData.maxTempThreshold;
            doc["heap"] = receivedData.freeHeap;

            String msg;
            serializeJson(doc, msg);
            mesh.sendBroadcast(msg);
            Serial.println("[Mesh TX] " + msg);
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

void setup() {
    Serial.begin(115200);
    pinMode(DOOR_PIN, INPUT_PULLUP);
    pinMode(LED_BUILTIN_PIN, OUTPUT);
    dht.begin();

    // Konfigurasi Wakeup GPIO 33 untuk Modul 8
    esp_sleep_enable_ext0_wakeup(GPIO_NUM_33, 1);

    // Init Queue & Mutex
    sensorQueue = xQueueCreate(5, sizeof(SensorData_t));
    configMutex = xSemaphoreCreateMutex();

    // Init Software Timer (Modul 5)
    heartbeatTimer = xTimerCreate("Heartbeat", pdMS_TO_TICKS(1000), pdTRUE, 0, heartbeatCallback);
    xTimerStart(heartbeatTimer, 0);

    // Init BLE GATT Server (Modul 6)
    BLEDevice::init("CoolMesh-Node1");
    BLEServer *pServer = BLEDevice::createServer();
    BLEService *pService = pServer->createService(SERVICE_UUID);
    BLECharacteristic *pCharacteristic = pService->createCharacteristic(
        CHARACTERISTIC_UUID,
        BLECharacteristic::PROPERTY_READ | BLECharacteristic::PROPERTY_WRITE
    );
    pCharacteristic->setCallbacks(new ConfigCallbacks());
    pCharacteristic->setValue("MAX:28.0");
    pService->start();
    BLEDevice::getAdvertising()->start();
    Serial.println("[BLE] Siap menerima konfigurasi via nRF Connect.");

    // Init painlessMesh (Modul 10) - samakan dengan channel hotspot Gateway (G-X = Channel 11)
    int meshChannel = 11;
    mesh.setDebugMsgTypes(ERROR | STARTUP);
    mesh.init(MESH_PREFIX, MESH_PASSWORD, &userScheduler, MESH_PORT, WIFI_AP_STA, meshChannel);

    // Pin Tasks ke Core berbeda (Modul 1)
    xTaskCreatePinnedToCore(MeshCommTask, "MeshCommTask", 6144, NULL, 2, NULL, 0); // Core 0
    xTaskCreatePinnedToCore(SensorTask, "SensorTask", 4096, NULL, 3, NULL, 1);     // Core 1
}

void loop() {
    vTaskDelete(NULL); // Semua dijalankan oleh FreeRTOS Task
}