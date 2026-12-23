
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <DHTesp.h>
#include <time.h>

// =====================================================
// CONFIGURATION
// =====================================================

#define DHT_PIN     15
#define STATUS_LED  2

// WIFI_SSID, WIFI_PASSWORD and API_KEY: copy secrets.example.h to secrets.h.
#include "secrets.h"

const char* HOST = "iot.hgangolli.com";
const uint16_t HTTPS_PORT = 443;
const char* API_PATH = "/api/data";

// One reading per minute, aligned to the wall clock so samples land on :00.
const uint32_t SAMPLE_PERIOD_SECONDS = 60;

// Median of several samples filters out the DHT11's occasional bad reads.
const uint8_t SAMPLE_COUNT = 5;
const uint16_t SAMPLE_SPACING_MS = 2000;

// Readings taken while the network or server is unavailable are held in RAM
// and uploaded later, so an outage no longer leaves a hole in the history.
const uint16_t BUFFER_CAPACITY = 180;   // 3 hours of minute readings
const uint8_t MAX_BATCH = 60;

const uint32_t RETRY_BASE_MS = 15000;
const uint32_t RETRY_MAX_MS = 600000;
const uint32_t NTP_RESYNC_INTERVAL_MS = 6UL * 3600UL * 1000UL;
const uint32_t WIFI_REBOOT_AFTER_MS = 15UL * 60UL * 1000UL;

const time_t VALID_EPOCH_THRESHOLD = 1700000000;

// =====================================================
// GOOGLE TRUST SERVICES - GTS ROOT R4
// =====================================================

const char* ROOT_CA = R"EOF(
-----BEGIN CERTIFICATE-----
MIICCTCCAY6gAwIBAgINAgPlwGjvYxqccpBQUjAKBggqhkjOPQQDAzBHMQswCQYD
VQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2VzIExMQzEUMBIG
A1UEAxMLR1RTIFJvb3QgUjQwHhcNMTYwNjIyMDAwMDAwWhcNMzYwNjIyMDAwMDAw
WjBHMQswCQYDVQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2Vz
IExMQzEUMBIGA1UEAxMLR1RTIFJvb3QgUjQwdjAQBgcqhkjOPQIBBgUrgQQAIgNi
AATzdHOnaItgrkO4NcWBMHtLSZ37wWHO5t5GvWvVYRg1rkDdc/eJkTBa6zzuhXyi
QHY7qca4R9gq55KRanPpsXI5nymfopjTX15YhmUPoYRlBtHci8nHc8iMai/lxKvR
HYqjQjBAMA4GA1UdDwEB/wQEAwIBhjAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQW
BBSATNbrdP9JNqPV2Py1PsVq8JQdjDAKBggqhkjOPQQDAwNpADBmAjEA6ED/g94D
9J+uHXqnLrmvT/aDHQ4thQEd0dlq7A/Cr8deVl5c1RxYIigL9zC2L7F8AjEA8GE8
p/SgguMh1YQdc4acLa/KNJvxn7kjNuK8YAOdgLOaVsjh4rsUecrNIdSUtUlD
-----END CERTIFICATE-----
)EOF";

// =====================================================
// GLOBAL STATE
// =====================================================

struct Reading {
    uint32_t epoch;
    int16_t temperatureDeci;   // degrees Celsius x10
    int16_t humidityDeci;      // percent x10
    int8_t rssi;
};

DHTesp dht;

Reading buffer[BUFFER_CAPACITY];
uint16_t bufferHead = 0;     // index of the oldest reading
uint16_t bufferCount = 0;
uint32_t droppedReadings = 0;

uint32_t lastSampledMinute = 0;
uint32_t nextUploadAttemptMs = 0;
uint32_t retryDelayMs = RETRY_BASE_MS;
uint32_t lastNtpSyncMs = 0;
uint32_t wifiDownSinceMs = 0;
uint32_t uploadedTotal = 0;
uint32_t lastStatusMs = 0;

const uint32_t STATUS_INTERVAL_MS = 15UL * 60UL * 1000UL;

// =====================================================
// RING BUFFER
// =====================================================

// These take plain integers on purpose: the Arduino preprocessor hoists the
// prototypes it generates above the struct, so naming Reading in a signature
// fails to compile with "'Reading' does not name a type".

void bufferPush(uint32_t epoch, int16_t temperatureDeci, int16_t humidityDeci, int8_t rssi) {

    uint16_t slot = (bufferHead + bufferCount) % BUFFER_CAPACITY;

    if (bufferCount == BUFFER_CAPACITY) {
        // Full: overwrite the oldest reading so recent data always survives.
        bufferHead = (bufferHead + 1) % BUFFER_CAPACITY;
        droppedReadings++;
    } else {
        bufferCount++;
    }

    buffer[slot].epoch = epoch;
    buffer[slot].temperatureDeci = temperatureDeci;
    buffer[slot].humidityDeci = humidityDeci;
    buffer[slot].rssi = rssi;
}

void bufferDropFront(uint16_t count) {

    if (count > bufferCount) {
        count = bufferCount;
    }

    bufferHead = (bufferHead + count) % BUFFER_CAPACITY;
    bufferCount -= count;
}

uint16_t bufferSlot(uint16_t index) {
    return (bufferHead + index) % BUFFER_CAPACITY;
}

// =====================================================
// WIFI + TIME
// =====================================================

void connectWiFi() {

    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    Serial.print("Connecting to WiFi");

    uint32_t startedAt = millis();

    while (WiFi.status() != WL_CONNECTED && millis() - startedAt < 30000) {
        delay(250);
        Serial.print(".");
    }

    if (WiFi.status() == WL_CONNECTED) {
        Serial.print("\nWiFi connected, IP: ");
        Serial.println(WiFi.localIP());
    } else {
        Serial.println("\nWiFi connection timed out, will retry in the loop");
    }
}

bool synchronizeTime() {

    Serial.println("Synchronizing time with NTP...");

    configTime(0, 0, "pool.ntp.org", "time.google.com", "time.nist.gov");

    time_t now = time(nullptr);

    for (uint8_t attempt = 0; attempt < 40 && now < VALID_EPOCH_THRESHOLD; attempt++) {
        delay(500);
        now = time(nullptr);
    }

    if (now < VALID_EPOCH_THRESHOLD) {
        Serial.println("NTP synchronization failed");
        return false;
    }

    lastNtpSyncMs = millis();

    Serial.print("Time synchronized: ");
    Serial.println((uint32_t)now);

    return true;
}

bool timeIsValid() {
    return time(nullptr) >= VALID_EPOCH_THRESHOLD;
}

// =====================================================
// SENSOR SAMPLING
// =====================================================

void sortAscending(float* values, uint8_t count) {

    for (uint8_t i = 1; i < count; i++) {

        float key = values[i];
        int8_t j = i - 1;

        while (j >= 0 && values[j] > key) {
            values[j + 1] = values[j];
            j--;
        }

        values[j + 1] = key;
    }
}

bool readSensorMedian(float& temperature, float& humidity) {

    float temperatures[SAMPLE_COUNT];
    float humidities[SAMPLE_COUNT];
    uint8_t valid = 0;

    for (uint8_t i = 0; i < SAMPLE_COUNT; i++) {

        if (i > 0) {
            delay(SAMPLE_SPACING_MS);
        }

        TempAndHumidity sample = dht.getTempAndHumidity();

        if (dht.getStatus() != 0) {
            Serial.print("  DHT11 error: ");
            Serial.println(dht.getStatusString());
            continue;
        }

        if (isnan(sample.temperature) || isnan(sample.humidity)) {
            continue;
        }

        // Reject values the DHT11 cannot physically produce.
        if (sample.temperature < -10 || sample.temperature > 60 ||
            sample.humidity < 1 || sample.humidity > 100) {
            Serial.println("  Discarded out-of-range sample");
            continue;
        }

        temperatures[valid] = sample.temperature;
        humidities[valid] = sample.humidity;
        valid++;
    }

    if (valid == 0) {
        return false;
    }

    sortAscending(temperatures, valid);
    sortAscending(humidities, valid);

    temperature = temperatures[valid / 2];
    humidity = humidities[valid / 2];

    return true;
}

// =====================================================
// UPLOAD
// =====================================================

String buildPayload(uint16_t count) {

    String payload = "{\"readings\":[";

    // Reserve up front: growing a String by repeated += fragments the heap,
    // which matters because TLS needs a large contiguous allocation next.
    payload.reserve(count * 72 + 32);

    for (uint16_t i = 0; i < count; i++) {

        uint16_t slot = bufferSlot(i);

        if (i > 0) {
            payload += ',';
        }

        payload += "{\"ts\":";
        payload += String(buffer[slot].epoch);
        payload += ",\"temperature\":";
        payload += String(buffer[slot].temperatureDeci / 10.0f, 1);
        payload += ",\"humidity\":";
        payload += String(buffer[slot].humidityDeci / 10.0f, 1);
        payload += ",\"rssi\":";
        payload += String(buffer[slot].rssi);
        payload += '}';
    }

    payload += "]}";

    return payload;
}

// Returns the HTTP status code, or 0 when the request could not be completed.
int postReadings(const String& payload) {

    WiFiClientSecure client;

    client.setCACert(ROOT_CA);

    // ESP32's WiFiClient::setTimeout takes SECONDS, not milliseconds.
    client.setTimeout(10);

    if (!client.connect(HOST, HTTPS_PORT)) {
        Serial.println("  TLS connection failed");
        client.stop();
        return 0;
    }

    String request =
        "POST " + String(API_PATH) + " HTTP/1.1\r\n"
        "Host: " + String(HOST) + "\r\n"
        "User-Agent: ESP32-DHT-Monitor/2.0\r\n"
        "Content-Type: application/json\r\n"
        "X-API-Key: " + String(API_KEY) + "\r\n"
        "Content-Length: " + String(payload.length()) + "\r\n"
        "Connection: close\r\n"
        "\r\n";

    client.print(request);
    client.print(payload);
    client.flush();

    // Subtracting unsigned millis() is wrap-safe; comparing against a
    // precomputed deadline is not, and breaks after 49 days of uptime.
    const uint32_t startedAt = millis();
    const uint32_t budgetMs = 15000;

    // Read the status line a byte at a time so a server that stalls mid-line
    // cannot park us here for the whole socket timeout.
    String statusLine;
    while (millis() - startedAt < budgetMs) {

        if (client.available()) {
            char c = client.read();
            if (c == '\n') {
                break;
            }
            if (statusLine.length() < 64) {
                statusLine += c;
            }
            continue;
        }

        if (!client.connected()) {
            break;
        }

        delay(10);
    }

    int status = 0;
    int firstSpace = statusLine.indexOf(' ');
    if (firstSpace > 0) {
        status = statusLine.substring(firstSpace + 1, firstSpace + 4).toInt();
    }

    // Drain the rest so the TLS session closes cleanly.
    while (client.connected() && millis() - startedAt < budgetMs) {
        if (client.available()) {
            client.read();
        } else {
            delay(5);
        }
    }

    client.stop();

    return status;
}

void flushBuffer() {

    uint16_t count = bufferCount < MAX_BATCH ? bufferCount : MAX_BATCH;

    Serial.print("Uploading ");
    Serial.print(count);
    Serial.print(" reading(s), ");
    Serial.print(bufferCount);
    Serial.println(" queued");

    int status = postReadings(buildPayload(count));

    if (status == 200) {

        bufferDropFront(count);
        uploadedTotal += count;
        retryDelayMs = RETRY_BASE_MS;
        nextUploadAttemptMs = millis();

        digitalWrite(STATUS_LED, HIGH);
        delay(60);
        digitalWrite(STATUS_LED, LOW);

        Serial.print("  Accepted. Queue now ");
        Serial.println(bufferCount);
        return;
    }

    if (status == 400 || status == 401 || status == 413) {
        // The server will never accept this batch; drop it rather than
        // retrying forever and blocking newer readings.
        Serial.print("  Server rejected the batch (HTTP ");
        Serial.print(status);
        Serial.println("), discarding it");
        bufferDropFront(count);
        nextUploadAttemptMs = millis() + RETRY_BASE_MS;
        return;
    }

    Serial.print("  Upload failed (status ");
    Serial.print(status);
    Serial.print("), retrying in ");
    Serial.print(retryDelayMs / 1000);
    Serial.println("s");

    nextUploadAttemptMs = millis() + retryDelayMs;
    retryDelayMs = retryDelayMs * 2 > RETRY_MAX_MS ? RETRY_MAX_MS : retryDelayMs * 2;
}

// =====================================================
// SETUP
// =====================================================

void setup() {

    Serial.begin(115200);
    delay(500);

    pinMode(STATUS_LED, OUTPUT);
    digitalWrite(STATUS_LED, LOW);

    Serial.println("\nESP32 DHT11 HTTPS MONITOR");
    Serial.print("Endpoint: https://");
    Serial.print(HOST);
    Serial.println(API_PATH);

    dht.setup(DHT_PIN, DHTesp::DHT11);

    connectWiFi();

    if (WiFi.status() == WL_CONNECTED) {
        synchronizeTime();
    }

    Serial.println("System initialized\n");
}

// =====================================================
// MAIN LOOP
// =====================================================

void loop() {

    uint32_t nowMs = millis();

    // --- keep the network up -------------------------------------------
    if (WiFi.status() != WL_CONNECTED) {

        if (wifiDownSinceMs == 0) {
            wifiDownSinceMs = nowMs;
            Serial.println("WiFi disconnected, reconnecting...");
            WiFi.reconnect();
        } else if (nowMs - wifiDownSinceMs > WIFI_REBOOT_AFTER_MS) {
            Serial.println("WiFi unavailable for too long, restarting");
            ESP.restart();
        }

    } else {
        wifiDownSinceMs = 0;
    }

    // --- keep the clock accurate ---------------------------------------
    if (WiFi.status() == WL_CONNECTED &&
        (!timeIsValid() || nowMs - lastNtpSyncMs > NTP_RESYNC_INTERVAL_MS)) {
        synchronizeTime();
    }

    // --- take one reading per wall-clock minute ------------------------
    if (timeIsValid()) {

        uint32_t minute = (uint32_t)(time(nullptr) / SAMPLE_PERIOD_SECONDS);

        if (minute != lastSampledMinute) {

            lastSampledMinute = minute;

            float temperature = 0;
            float humidity = 0;

            if (readSensorMedian(temperature, humidity)) {

                int8_t rssi = WiFi.status() == WL_CONNECTED ? (int8_t)WiFi.RSSI() : 0;

                bufferPush((uint32_t)(minute * SAMPLE_PERIOD_SECONDS),
                           (int16_t)lroundf(temperature * 10.0f),
                           (int16_t)lroundf(humidity * 10.0f),
                            rssi);

                Serial.print("Reading: ");
                Serial.print(temperature, 1);
                Serial.print(" C, ");
                Serial.print(humidity, 1);
                Serial.print(" %, RSSI ");
                Serial.print(rssi);
                Serial.print(" dBm, queued ");
                Serial.println(bufferCount);

            } else {
                Serial.println("Sensor read failed, skipping this minute");
            }
        }
    }

    // --- ship whatever is queued ---------------------------------------
    if (bufferCount > 0 &&
        WiFi.status() == WL_CONNECTED &&
        timeIsValid() &&
        (int32_t)(millis() - nextUploadAttemptMs) >= 0) {
        flushBuffer();
    }

    // --- periodic health summary ---------------------------------------
    if (nowMs - lastStatusMs >= STATUS_INTERVAL_MS) {

        lastStatusMs = nowMs;

        Serial.print("[status] uptime ");
        Serial.print(nowMs / 60000);
        Serial.print(" min, uploaded ");
        Serial.print(uploadedTotal);
        Serial.print(", queued ");
        Serial.print(bufferCount);
        Serial.print(", dropped ");
        Serial.print(droppedReadings);
        Serial.print(", heap ");
        Serial.print(ESP.getFreeHeap());
        Serial.print(" B, RSSI ");
        Serial.println(WiFi.RSSI());
    }

    delay(100);
}
