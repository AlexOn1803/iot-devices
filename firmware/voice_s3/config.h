// Налаштування плати-«вуха». Wi-Fi вводиться не тут, а через точку доступу плати (див. README).
#pragma once

// ---- мікрофон INMP441 (I2S) — ліва сторона ESP32-S3 SuperMini
#define MIC_SCK   4     // SCK  (BCLK)
#define MIC_WS    5     // WS   (LRCL)
#define MIC_SD    6     // SD   (DOUT мікрофона)
// L/R мікрофона → GND (лівий канал), VDD → 3V3, GND → GND

// ---- адресний світлодіод WS2812 / кільце / шматок стрічки
#define LED_PIN    7    // DIN світлодіода (живлення 5V і GND)
#define LED_COUNT  1    // скільки світлодіодів (кільце на 8/12/16 — вкажи тут)
#define LED_ONBOARD 48  // вбудований RGB на платі дублює індикацію; -1 — не використовувати

// ---- кнопка «слухай без слова Джарвіс»: BOOT на платі (утримання 6 с — скинути Wi-Fi)
#define BTN_PIN    0

// ---- мережа
#define VOICE_PORT 8381         // порт сервісу iot-voice на Pi (знаходиться сам через mDNS)
#define AP_PASS    "iotvoice1"  // пароль точки доступу для першого налаштування Wi-Fi
// #define WIFI_TX_LOW           // розкоментуй, якщо Wi-Fi рветься (слабка антена деяких SuperMini)
