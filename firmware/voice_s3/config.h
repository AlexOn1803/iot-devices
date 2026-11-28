// Налаштування плати-«вуха». Wi-Fi вводиться не тут, а через точку доступу плати (див. README).
// Один скетч для двох плат: ESP32-S3 SuperMini і ESP32-C3 SuperMini — піни вибираються самі.
#pragma once

#if CONFIG_IDF_TARGET_ESP32C3
// ================= ESP32-C3 SuperMini =================
#define BOARD_NAME "esp32c3"
// мікрофон INMP441 (I2S): L/R → GND, VDD → 3V3, GND → GND
#define MIC_SCK   4     // SCK  (BCLK)
#define MIC_WS    5     // WS   (LRCL)
#define MIC_SD    6     // SD   (DOUT мікрофона)
// адресний світлодіод WS2812: DIN → GPIO7, живлення 5V і GND
#define LED_PIN    7
#define LED_COUNT  1
#define LED_ONBOARD -1          // вбудованого RGB немає
#define LED_PLAIN   8           // вбудований синій світлодіод (світить при LOW) — горить, коли щось показує WS2812
#define BTN_PIN     9           // кнопка BOOT
#define WIFI_TX_LOW             // слабка антена C3 SuperMini: з меншою потужністю Wi-Fi тримається стабільніше

#else
// ================= ESP32-S3 SuperMini =================
#define BOARD_NAME "esp32s3"
// мікрофон INMP441 (I2S) — ліва сторона плати: L/R → GND, VDD → 3V3, GND → GND
#define MIC_SCK   4     // SCK  (BCLK)
#define MIC_WS    5     // WS   (LRCL)
#define MIC_SD    6     // SD   (DOUT мікрофона)
// адресний світлодіод WS2812 / кільце / шматок стрічки: DIN → GPIO7, живлення 5V і GND
#define LED_PIN    7
#define LED_COUNT  1    // скільки світлодіодів (кільце на 8/12/16 — вкажи тут)
#define LED_ONBOARD 48  // вбудований RGB на платі дублює індикацію; -1 — не використовувати
#define LED_PLAIN  -1
#define BTN_PIN    0    // кнопка BOOT
// #define WIFI_TX_LOW  // розкоментуй, якщо Wi-Fi рветься
#endif

// кнопка BOOT: коротко — слухати без слова «Джарвіс»; утримання 6 с — скинути Wi-Fi

// ---- мережа
#define VOICE_PORT 8381         // порт сервісу iot-voice на Pi (знаходиться сам через mDNS)
#define AP_PASS    "iotvoice1"  // пароль точки доступу для першого налаштування Wi-Fi
