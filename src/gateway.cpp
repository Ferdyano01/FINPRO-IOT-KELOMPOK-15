#define BLYNK_TEMPLATE_ID   "TMPLxxxxxx"       // Ganti dengan Template ID Blynk kamu
#define BLYNK_TEMPLATE_NAME "CoolMesh RTOS"
#define BLYNK_AUTH_TOKEN    "YourBlynkToken"   // Ganti dengan Auth Token Blynk kamu

#include <Arduino.h>
#include <Wire.h>
#include <cstdarg>
#include <cstdio>
#include <painlessMesh.h>
#include <ArduinoJson.h>
#include <WiFi.h>
#if __has_include(<PubSubClient.h>)
#include <PubSubClient.h>
#else
// MQTT is disabled when the optional PubSubClient library is unavailable.
class PubSubClient {
public:
    explicit PubSubClient(WiFiClient&) {}
    void setServer(const char*, int) {}
    bool connected() const { return false; }
    bool connect(const char*) { return false; }
    void loop() {}
    bool publish(const char*, const char*) { return false; }
};
#endif
#if __has_include(<BlynkSimpleEsp32.h>)
#include <BlynkSimpleEsp32.h>
#else
// Keep the gateway buildable when the optional Blynk library is not installed.
// Install the Blynk library to enable cloud integration.
#define V0 0
#define V1 1
#define V2 2
#define V3 3
struct BlynkParamFallback {
    int asInt() const { return 0; }
};
struct BlynkFallback {
    void config(const char*) {}
    void run() {}
    template <typename T> void virtualWrite(int, T) {}
};
static BlynkParamFallback param;
static BlynkFallback Blynk;
#define BLYNK_WRITE(pin) void blynk_write_##pin()
#endif
#include <HTTPClient.h>

// OLED-SSD1306 minimal I2C implementation (tidak bergantung pada Adafruit libraries).
#define SSD1306_SWITCHCAPVCC 0x01
#define SSD1306_WHITE 1

class SSD1306Display {
public:
    SSD1306Display(uint8_t width, uint8_t height, TwoWire* wire, int resetPin)
        : width_(width), height_(height), wire_(wire) {}

    bool begin(uint8_t /*vccMode*/, uint8_t address) {
        address_ = address;
        static const uint8_t init[] = {
            0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00,
            0x40, 0x8D, 0x14, 0x20, 0x00, 0xA1, 0xC8,
            0xDA, 0x12, 0x81, 0xCF, 0xD9, 0xF1,
            0xDB, 0x40, 0xA4, 0xA6, 0xAF
        };
        wire_->beginTransmission(address_);
        wire_->write(0x00);
        for (uint8_t cmd : init) {
            if (!wire_->write(cmd)) return false;
        }
        if (wire_->endTransmission() != 0) return false;
        clearDisplay();
        display();
        return true;
    }

    void clearDisplay() {
        memset(buffer_, 0, sizeof(buffer_));
        cursorX_ = 0;
        cursorY_ = 0;
    }

    void setTextSize(uint8_t size) { textSize_ = size < 1 ? 1 : size; }
    void setTextColor(uint8_t) {}
    void setCursor(uint8_t x, uint8_t y) { cursorX_ = x; cursorY_ = y; }

    void println(const char* text) {
        print(text);
        cursorX_ = 0;
        cursorY_ += 8 * textSize_;
    }

    void print(const char* text) {
        while (*text) {
            if (*text == '\n') {
                cursorX_ = 0;
                cursorY_ += 8 * textSize_;
            } else {
                drawChar(cursorX_, cursorY_, *text);
                cursorX_ += 6 * textSize_;
                if (cursorX_ >= width_) {
                    cursorX_ = 0;
                    cursorY_ += 8 * textSize_;
                }
            }
            text++;
        }
    }

    void printf(const char* format, ...) {
        char output[128];
        va_list args;
        va_start(args, format);
        vsnprintf(output, sizeof(output), format, args);
        va_end(args);
        print(output);
    }

    void display() {
        for (uint8_t page = 0; page < 8; page++) {
            wire_->beginTransmission(address_);
            wire_->write(0x00);
            wire_->write((uint8_t)(0xB0 | page));
            wire_->write(0x00);
            wire_->write(0x10);
            wire_->endTransmission();

            wire_->beginTransmission(address_);
            wire_->write(0x40);
            for (uint8_t x = 0; x < width_; x++) wire_->write(buffer_[page * width_ + x]);
            wire_->endTransmission();
        }
    }

private:
    uint8_t width_, height_, address_, textSize_ = 1;
    uint16_t cursorX_ = 0, cursorY_ = 0;
    TwoWire* wire_;
    uint8_t buffer_[128 * 8] = {0};

    void drawChar(uint16_t x, uint16_t y, char ch) {
        if (x >= width_ || y >= height_) return;
        if (ch < 32 || ch > 126) ch = '?';
        const uint8_t* glyph = font5x7(ch);
        for (uint8_t col = 0; col < 5; col++) {
            uint8_t bits = glyph[col];
            for (uint8_t row = 0; row < 7; row++) {
                if (bits & (1 << row)) {
                    for (uint8_t sx = 0; sx < textSize_; sx++) {
                        for (uint8_t sy = 0; sy < textSize_; sy++) {
                            setPixel(x + col * textSize_ + sx, y + row * textSize_ + sy);
                        }
                    }
                }
            }
        }
    }

    void setPixel(uint16_t x, uint16_t y) {
        if (x >= width_ || y >= height_) return;
        buffer_[((y >> 3) * width_) + x] |= (1 << (y & 7));
    }

    const uint8_t* font5x7(char ch) {
        static const uint8_t font[][5] = {
            {0x3E,0x51,0x49,0x45,0x3E},{0x00,0x42,0x7F,0x40,0x00},
            {0x62,0x51,0x49,0x49,0x46},{0x22,0x41,0x49,0x49,0x36},
            {0x18,0x14,0x12,0x7F,0x10},{0x27,0x45,0x45,0x45,0x39},
            {0x3C,0x4A,0x49,0x49,0x30},{0x01,0x71,0x09,0x05,0x03},
            {0x36,0x49,0x49,0x49,0x36},{0x06,0x49,0x49,0x29,0x1E}
        };
        uint8_t digit = (uint8_t)ch;
        if (digit >= '0' && digit <= '9') return font[digit - '0'];
        return font[0];
    }
};

// --- PINOUT NODE 2 ---
#define OLED_SDA 21       // P21
#define OLED_SCL 22       // P22
#define RELAY_PIN 26      // P26
#define BUZZER_PIN 27     // P27
#define BUTTON_PIN 14     // P14 (Push Button Mute/Ack)

// --- KREDENSIAL WIFI, MQTT, WEBHOOK ---
const char* WIFI_SSID     = "NAMA_HOTSPOT_HP";
const char* WIFI_PASS     = "PASSWORD_HOTSPOT";
const char* MQTT_BROKER   = "broker.hivemq.com";
const int   MQTT_PORT     = 1883;
const char* MQTT_TOPIC    = "coolmesh/ui/telemetry";
const char* WEBHOOK_URL   = ""; // Opsional: isi URL Discord Webhook jika ingin notif

// --- KONFIGURASI MESH ---
#define MESH_PREFIX   "CoolMeshNet"
#define MESH_PASSWORD "coolmeshpass"
#define MESH_PORT     5555

SSD1306Display display(128, 64, &Wire, -1);
Scheduler userScheduler;
painlessMesh mesh;
WiFiClient espClient;
PubSubClient mqttClient(espClient);

// --- DATA SHARED & QUEUE (MODUL 3 & 4) ---
typedef struct {
    float temp;
    float hum;
    bool doorOpen;
    float limit;
    bool alarmActive;
    bool fanManualOverride;
} SystemState_t;

SystemState_t sysState = {25.0, 60.0, false, 28.0, false, false};
SemaphoreHandle_t stateMutex;
SemaphoreHandle_t i2cMutex;
SemaphoreHandle_t alarmBinarySem;

// --- MODUL 5: ONE-SHOT TIMER MASA TENGGANG PINTU (10 DETIK) ---
TimerHandle_t doorGraceTimer;
volatile bool doorAlarmTriggered = false;
bool oledReady = false;

void doorGraceCallback(TimerHandle_t xTimer) {
    if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(50))) {
        if (sysState.doorOpen) {
            doorAlarmTriggered = true;
            xSemaphoreGive(alarmBinarySem);
            Serial.println("[Timer] Pintu terbuka > 10 detik! ALARM AKTIF!");
        }
        xSemaphoreGive(stateMutex);
    }
}

// Kontrol manual kipas dari Blynk V3
BLYNK_WRITE(V3) {
    int pinValue = param.asInt();
    if (xSemaphoreTake(stateMutex, portMAX_DELAY)) {
        sysState.fanManualOverride = (pinValue == 1);
        xSemaphoreGive(stateMutex);
    }
}

// Callback saat menerima JSON dari Node 1 via painlessMesh
void receivedCallback(uint32_t from, String &msg) {
    Serial.printf("[Mesh RX dari %u] %s\n", from, msg.c_str());
    StaticJsonDocument<256> doc;
    DeserializationError err = deserializeJson(doc, msg);
    if (!err) {
        if (xSemaphoreTake(stateMutex, portMAX_DELAY)) {
            bool prevDoor = sysState.doorOpen;
            sysState.temp  = doc["temp"] | sysState.temp;
            sysState.hum   = doc["hum"] | sysState.hum;
            sysState.doorOpen = (doc["door"] | (prevDoor ? 1 : 0)) == 1;
            sysState.limit = doc["limit"] | sysState.limit;

            // Logika One-Shot Timer pintu terbuka
            if (sysState.doorOpen && !prevDoor) {
                xTimerStart(doorGraceTimer, 0);
            } else if (!sysState.doorOpen) {
                xTimerStop(doorGraceTimer, 0);
                doorAlarmTriggered = false;
            }
            xSemaphoreGive(stateMutex);
        }
    }
}

// --- TASK 1 (CORE 1): DISPLAY OLED I2C ---
void DisplayTask(void *pvParameters) {
    for (;;) {
        SystemState_t local;
        if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(100))) {
            local = sysState;
            xSemaphoreGive(stateMutex);
        }

        if (oledReady && xSemaphoreTake(i2cMutex, pdMS_TO_TICKS(200))) {
            display.clearDisplay();
            display.setTextSize(1);
            display.setTextColor(SSD1306_WHITE);
            display.setCursor(0, 0);
            display.println("== COOLMESH RTOS ==");
            display.printf("Temp : %.1f C (Max %.0f)\n", local.temp, local.limit);
            display.printf("Hum  : %.1f %%\n", local.hum);
            display.printf("Pintu: %s\n", local.doorOpen ? "TERBUKA!" : "Tertutup");
            display.printf("Relay: %s\n", (local.temp > local.limit || local.fanManualOverride) ? "ON" : "OFF");
            if (doorAlarmTriggered || local.temp > local.limit) {
                display.println("STATUS: [!] DARURAT");
            } else {
                display.println("STATUS: AMAN");
            }
            display.display();
            xSemaphoreGive(i2cMutex);
        }
        vTaskDelay(pdMS_TO_TICKS(500));
    }
}

// --- TASK 2 (CORE 1): AKTUATOR RELAY, BUZZER, & TOMBOL MUTE ---
void ActuatorTask(void *pvParameters) {
    bool buzzerMuted = false;

    for (;;) {
        // Cek tombol fisik (Active LOW) untuk mute buzzer
        if (digitalRead(BUTTON_PIN) == LOW && !buzzerMuted) {
            buzzerMuted = true;
            Serial.println("[Button] Buzzer di-mute oleh petugas.");
        }

        SystemState_t local;
        if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(100))) {
            local = sysState;
            xSemaphoreGive(stateMutex);
        }

        bool overheat = (local.temp > local.limit);
        bool emergency = overheat || doorAlarmTriggered;

        // Reset status mute jika kondisi kembali normal
        if (!emergency) {
            buzzerMuted = false;
        }

        // Kontrol Relay (sesuaikan HIGH/LOW jika modul relay kamu Active-LOW)
        if (overheat || local.fanManualOverride) {
            digitalWrite(RELAY_PIN, HIGH);
        } else {
            digitalWrite(RELAY_PIN, LOW);
        }

        // Kontrol Buzzer
        if (emergency && !buzzerMuted) {
            digitalWrite(BUZZER_PIN, HIGH);
        } else {
            digitalWrite(BUZZER_PIN, LOW);
        }

        vTaskDelay(pdMS_TO_TICKS(100));
    }
}

// --- TASK 3 (CORE 0): MESH + WIFI + MQTT + BLYNK ---
void CloudMeshTask(void *pvParameters) {
    uint32_t lastPublish = 0;
    uint32_t lastMqttRetry = 0;
    String mqttClientId = "CoolMeshGateway-" + String((uint32_t)ESP.getEfuseMac(), HEX);

    for (;;) {
        mesh.update();
        if (WiFi.status() == WL_CONNECTED) {
            Blynk.run();
            if (!mqttClient.connected() && (millis() - lastMqttRetry > 5000)) {
                lastMqttRetry = millis();
                mqttClient.connect(mqttClientId.c_str());
            }
            if (mqttClient.connected()) {
                mqttClient.loop();
            }

            if (millis() - lastPublish > 3000) {
                lastPublish = millis();
                SystemState_t local;
                if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(100))) {
                    local = sysState;
                    xSemaphoreGive(stateMutex);
                }

                // Kirim ke Blynk Virtual Pins (V0=Temp, V1=Hum, V2=Door)
                Blynk.virtualWrite(V0, local.temp);
                Blynk.virtualWrite(V1, local.hum);
                Blynk.virtualWrite(V2, local.doorOpen ? 1 : 0);

                // Publish JSON ke MQTT untuk Node-RED
                if (mqttClient.connected()) {
                    StaticJsonDocument<256> out;
                    out["temp"] = local.temp;
                    out["hum"]  = local.hum;
                    out["door"] = local.doorOpen ? 1 : 0;
                    out["alarm"] = (local.temp > local.limit || doorAlarmTriggered) ? 1 : 0;

                    char buffer[256];
                    serializeJson(out, buffer);
                    mqttClient.publish(MQTT_TOPIC, buffer);
                    Serial.printf("[MQTT TX] %s\n", buffer);
                }
            }
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}

void setup() {
    Serial.begin(115200);
    pinMode(RELAY_PIN, OUTPUT);
    pinMode(BUZZER_PIN, OUTPUT);
    pinMode(BUTTON_PIN, INPUT_PULLUP);
    digitalWrite(RELAY_PIN, LOW);
    digitalWrite(BUZZER_PIN, LOW);

    Wire.begin(OLED_SDA, OLED_SCL);
    oledReady = display.begin(SSD1306_SWITCHCAPVCC, 0x3C);
    if (!oledReady) {
        Serial.println("[OLED] Gagal inisialisasi SSD1306!");
    }

    stateMutex     = xSemaphoreCreateMutex();
    i2cMutex       = xSemaphoreCreateMutex();
    alarmBinarySem = xSemaphoreCreateBinary();
    doorGraceTimer = xTimerCreate("DoorGrace", pdMS_TO_TICKS(10000), pdFALSE, 0, doorGraceCallback);

    // Koneksi Wi-Fi & Blynk (Modul 7 & 9)
    Blynk.config(BLYNK_AUTH_TOKEN);
    mqttClient.setServer(MQTT_BROKER, MQTT_PORT);

    WiFi.begin(WIFI_SSID, WIFI_PASS);
    int retry = 0;
    while (WiFi.status() != WL_CONNECTED && retry < 20) {
        delay(500);
        Serial.print(".");
        retry++;
    }
    if (WiFi.status() == WL_CONNECTED) {
        Serial.println("\n[WiFi] Terhubung! IP: " + WiFi.localIP().toString());
    }

    // Init Mesh pada channel yang sama dengan Wi-Fi router (Modul 10)
    int wifiChannel = WiFi.channel() > 0 ? WiFi.channel() : 1;
    mesh.setDebugMsgTypes(ERROR | STARTUP);
    mesh.init(MESH_PREFIX, MESH_PASSWORD, &userScheduler, MESH_PORT, WIFI_AP_STA, wifiChannel);
    mesh.stationManual(WIFI_SSID, WIFI_PASS);
    mesh.onReceive(&receivedCallback);

    xTaskCreatePinnedToCore(CloudMeshTask, "CloudMeshTask", 6144, NULL, 2, NULL, 0); // Core 0
    xTaskCreatePinnedToCore(DisplayTask,   "DisplayTask",   4096, NULL, 1, NULL, 1); // Core 1
    xTaskCreatePinnedToCore(ActuatorTask,  "ActuatorTask",  3072, NULL, 3, NULL, 1); // Core 1
}

void loop() {
    vTaskDelete(NULL);
}