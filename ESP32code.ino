
#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <Adafruit_Sensor.h>
#include <Adafruit_ADXL345_U.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <math.h>

// ================= PIN CONFIGURATION =================
#define CURRENT_PIN   35
#define VOLTAGE_PIN   34
#define PROXIMITY_PIN 27
#define TEMP_PIN       4
#define SDA_PIN       21
#define SCL_PIN       22

// ================= WIFI CONFIGURATION =================
const char* ssid = "vivo";
const char* password = "12345678#";

// IMPORTANT: Replace with your laptop's current IPv4 address
const char* serverURL =
  "http://172.16.178.179:5000/api/readings";

// ================= CALIBRATION FACTORS =================
const float CURRENT_FACTOR = 0.24375;
const float VOLTAGE_FACTOR = 0.8778;

// ================= SENSOR SETTINGS =================
const int SAMPLES = 1000;
const int SAMPLE_DELAY_US = 200;

const int VIBRATION_SAMPLES = 100;
const int SAMPLE_DELAY_MS = 10;

const int PULSES_PER_REV = 1;

// ================= SENSOR OBJECTS =================
Adafruit_ADXL345_Unified adxl =
    Adafruit_ADXL345_Unified(12345);

OneWire oneWire(TEMP_PIN);
DallasTemperature tempSensor(&oneWire);

// ================= RPM VARIABLES =================
volatile unsigned long pulseCount = 0;

// ================= VIBRATION ARRAYS =================
float ax[VIBRATION_SAMPLES];
float ay[VIBRATION_SAMPLES];
float az[VIBRATION_SAMPLES];

// ================= TIMING =================
unsigned long lastSendTime = 0;
const unsigned long SEND_INTERVAL = 2000;

// ================= RPM INTERRUPT =================
void IRAM_ATTR countPulse() {
  pulseCount++;
}

// ================= AC RMS READING =================
float readADC_RMS(int pin) {

  double mean = 0.0;
  double sumSquares = 0.0;

  for (int i = 0; i < SAMPLES; i++) {
    mean += analogRead(pin);
    delayMicroseconds(SAMPLE_DELAY_US);
  }

  mean /= SAMPLES;

  for (int i = 0; i < SAMPLES; i++) {
    float sample = analogRead(pin) - mean;
    sumSquares += sample * sample;
    delayMicroseconds(SAMPLE_DELAY_US);
  }

  return sqrt(sumSquares / SAMPLES);
}

// ================= VIBRATION =================
float readVibration() {

  float meanX = 0;
  float meanY = 0;
  float meanZ = 0;

  for (int i = 0; i < VIBRATION_SAMPLES; i++) {

    sensors_event_t event;
    adxl.getEvent(&event);

    ax[i] = event.acceleration.x;
    ay[i] = event.acceleration.y;
    az[i] = event.acceleration.z;

    meanX += ax[i];
    meanY += ay[i];
    meanZ += az[i];

    delay(SAMPLE_DELAY_MS);
  }

  meanX /= VIBRATION_SAMPLES;
  meanY /= VIBRATION_SAMPLES;
  meanZ /= VIBRATION_SAMPLES;

  float sumSquares = 0;

  for (int i = 0; i < VIBRATION_SAMPLES; i++) {

    float dx = ax[i] - meanX;
    float dy = ay[i] - meanY;
    float dz = az[i] - meanZ;

    sumSquares += dx * dx +
                  dy * dy +
                  dz * dz;
  }

  return sqrt(sumSquares / VIBRATION_SAMPLES);
}

// ================= WIFI CONNECTION =================
void connectWiFi() {

  if (WiFi.status() == WL_CONNECTED) {
    return;
  }

  Serial.println("\nConnecting to WiFi...");

  WiFi.disconnect();
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(ssid, password);

  unsigned long startTime = millis();

  while (WiFi.status() != WL_CONNECTED &&
         millis() - startTime < 15000) {

    delay(500);
    Serial.print(".");
  }

  if (WiFi.status() == WL_CONNECTED) {

    Serial.println("\nWiFi Connected!");

    Serial.print("ESP32 IP: ");
    Serial.println(WiFi.localIP());

  } else {

    Serial.println("\nWiFi Connection Failed!");
  }
}

// ================= SEND DATA TO PYTHON =================
void sendToPython(float voltage,
                  float current,
                  float vibration,
                  float temperature,
                  float rpm) {

  if (WiFi.status() != WL_CONNECTED) {

    Serial.println("WiFi disconnected. Data not sent!");
    return;
  }

  WiFiClient client;
  HTTPClient http;

  String jsonData = "{";

  jsonData += "\"voltage\":" + String(voltage, 2) + ",";
  jsonData += "\"current\":" + String(current, 3) + ",";
  jsonData += "\"vibration\":" + String(vibration, 2) + ",";
  jsonData += "\"temperature\":" + String(temperature, 2) + ",";
  jsonData += "\"rpm\":" + String(rpm, 1);

  jsonData += "}";

  Serial.println("\nSending data to Python:");
  Serial.println(jsonData);

  http.setTimeout(5000);

  if (http.begin(client, serverURL)) {

    http.addHeader("Content-Type", "application/json");

    int httpCode = http.POST(jsonData);

    Serial.print("HTTP Response Code: ");
    Serial.println(httpCode);

    if (httpCode > 0) {

      String response = http.getString();

      Serial.print("Python Response: ");
      Serial.println(response);

    } else {

      Serial.print("HTTP Error: ");
      Serial.println(http.errorToString(httpCode));
    }

    http.end();

  } else {

    Serial.println("Flask server connection failed!");
  }
}

// ================= SETUP =================
void setup() {

  Serial.begin(115200);

  delay(1000);

  Serial.println("\n====================================");
  Serial.println(" ESP32 MOTOR SENSOR MONITOR");
  Serial.println("====================================");

  // ADC configuration
  analogReadResolution(12);

  analogSetPinAttenuation(CURRENT_PIN, ADC_11db);
  analogSetPinAttenuation(VOLTAGE_PIN, ADC_11db);

  // WiFi
  connectWiFi();

  // ADXL345
  Wire.begin(SDA_PIN, SCL_PIN);

  if (!adxl.begin(0x53)) {

    Serial.println("ERROR: ADXL345 not detected!");

    while (true) {
      delay(1000);
    }
  }

  adxl.setRange(ADXL345_RANGE_4_G);
  adxl.setDataRate(ADXL345_DATARATE_100_HZ);

  Serial.println("ADXL345 Connected!");

  // DS18B20
  tempSensor.begin();
  tempSensor.setResolution(12);
  tempSensor.setWaitForConversion(false);
  tempSensor.requestTemperatures();

  Serial.println("DS18B20 Initialized!");

  // Proximity sensor
  pinMode(PROXIMITY_PIN, INPUT_PULLUP);

  attachInterrupt(
    digitalPinToInterrupt(PROXIMITY_PIN),
    countPulse,
    RISING
  );

  Serial.println("RPM Sensor Initialized!");

  Serial.println("System Ready!");
}

// ================= MAIN LOOP =================
void loop() {

  // Reconnect WiFi if disconnected
  if (WiFi.status() != WL_CONNECTED) {
    connectWiFi();
  }

  // 1. VIBRATION
  float vibration = readVibration();

  // 2. TEMPERATURE
  float temperature = tempSensor.getTempCByIndex(0);

  tempSensor.requestTemperatures();

  // 3. VOLTAGE
  float voltageRMS = readADC_RMS(VOLTAGE_PIN);

  float voltage = voltageRMS * VOLTAGE_FACTOR;

  // 4. CURRENT
  float currentRMS = readADC_RMS(CURRENT_PIN);

  float current = currentRMS * CURRENT_FACTOR;

  // 5. RPM
  static unsigned long lastRpmTime = millis();

  unsigned long now = millis();

  unsigned long elapsed = now - lastRpmTime;

  noInterrupts();

  unsigned long pulses = pulseCount;
  pulseCount = 0;

  interrupts();

  float rpm = 0.0;

  if (elapsed > 0 && PULSES_PER_REV > 0) {

    rpm = (pulses * 60000.0) /
          (elapsed * PULSES_PER_REV);
  }

  lastRpmTime = now;

  // 6. SERIAL MONITOR
  Serial.println("\n---------- MOTOR READINGS ----------");

  Serial.print("Current      = ");
  Serial.print(current, 3);
  Serial.println(" A");

  Serial.print("Voltage      = ");
  Serial.print(voltage, 2);
  Serial.println(" V");

  Serial.print("Vibration    = ");
  Serial.print(vibration, 2);
  Serial.println(" m/s^2");

  Serial.print("Speed        = ");
  Serial.print(rpm, 1);
  Serial.println(" RPM");

  Serial.print("Temperature  = ");

  bool validTemperature =
      temperature != DEVICE_DISCONNECTED_C &&
      temperature >= -55.0 &&
      temperature <= 125.0;

  if (validTemperature) {

    Serial.print(temperature, 2);
    Serial.println(" deg C");

  } else {

    Serial.println("SENSOR ERROR");
  }

  Serial.println("------------------------------------");

  // 7. SEND TO FLASK EVERY 2 SECONDS
  if (validTemperature &&
      millis() - lastSendTime >= SEND_INTERVAL) {

    lastSendTime = millis();

    sendToPython(
      voltage,
      current,
      vibration,
      temperature,
      rpm
    );
  }
}
