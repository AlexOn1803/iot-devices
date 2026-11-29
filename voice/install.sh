#!/usr/bin/env bash
# IoT Devices — голосове керування (сервіс iot-voice) на Raspberry Pi, поруч із хабом.
#   curl -fsSL https://raw.githubusercontent.com/AlexOn1803/iot-devices/dev/voice/install.sh | sudo bash
# Повторний запуск оновлює сервіс; налаштування (/etc/iot-hub/voice.json) зберігаються.
#   IOT_VOICE_WHISPER=base|small|0 — Whisper як запасний розпізнавач (типово base; 0 — не ставити)
#   IOT_VOICE_QUICK=1              — лише оновити код (без pip і моделей; так робить «Оновити хаб»)
set -euo pipefail

BRANCH="${IOT_VOICE_BRANCH:-${IOTHUB_BRANCH:-dev}}"
RAW="https://raw.githubusercontent.com/AlexOn1803/iot-devices/$BRANCH"
DIR=/opt/iot-voice
CONF=/etc/iot-hub/voice.json
MODEL=vosk-model-small-uk-v3-small
WHISPER="${IOT_VOICE_WHISPER:-base}"
[ "$WHISPER" = "0" ] && WHISPER=""

if [ "$(id -u)" -ne 0 ]; then echo "Запусти через sudo"; exit 1; fi
say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
if ! id iothub >/dev/null 2>&1; then echo "Спершу встанови хаб (hub/install.sh)"; exit 1; fi

say "Файли сервісу"
mkdir -p "$DIR/models" "$DIR/hf"
for f in iot_voice.py intents.py adpcm.py; do curl -fsSL "$RAW/voice/$f" -o "$DIR/$f.new" && mv "$DIR/$f.new" "$DIR/$f"; done
# Pillow — перевіряти, що кадр камери цілий (і при швидкому оновленні)
if [ -x "$DIR/venv/bin/python" ] && ! "$DIR/venv/bin/python" -c "import PIL" 2>/dev/null; then
  "$DIR/venv/bin/pip" install -q pillow || echo "Pillow не встановився — кадри камери перевірятимуться спрощено"
fi

# мікрофон і камера, вставлені в саму Pi: arecord (alsa-utils), ffmpeg, v4l2-ctl — і при швидкому оновленні
NEED=""
command -v arecord >/dev/null || NEED="$NEED alsa-utils"
command -v ffmpeg >/dev/null || NEED="$NEED ffmpeg"
command -v v4l2-ctl >/dev/null || NEED="$NEED v4l-utils"
if [ -n "$NEED" ]; then
  say "Пакети для мікрофона й камери Pi:$NEED"
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $NEED >/dev/null || echo "Не вдалося встановити:$NEED"
fi

if [ "${IOT_VOICE_QUICK:-0}" != "1" ]; then
  say "Пакети (кілька хвилин)"
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv unzip curl avahi-daemon >/dev/null
  [ -d "$DIR/venv" ] || python3 -m venv "$DIR/venv"
  "$DIR/venv/bin/pip" install -q --upgrade pip
  "$DIR/venv/bin/pip" install -q --upgrade vosk numpy aiohttp pillow
  if [ -n "$WHISPER" ]; then "$DIR/venv/bin/pip" install -q --upgrade faster-whisper; fi

  if [ ! -d "$DIR/models/$MODEL" ]; then
    say "Українська модель Vosk (~140 МБ)"
    curl -fL --progress-bar "https://alphacephei.com/vosk/models/$MODEL.zip" -o /tmp/$MODEL.zip
    unzip -q -o /tmp/$MODEL.zip -d "$DIR/models"
    rm -f /tmp/$MODEL.zip
  fi
  chown -R iothub:iothub "$DIR"
  if [ -n "$WHISPER" ]; then
    say "Модель Whisper «$WHISPER» (запасний розпізнавач)"
    sudo -u iothub HF_HOME="$DIR/hf" "$DIR/venv/bin/python" -c "from faster_whisper import WhisperModel; WhisperModel('$WHISPER', device='cpu', compute_type='int8')" \
      || echo "Не вдалося завантажити Whisper — працюватиме лише Vosk"
  fi
fi
chown -R iothub:iothub "$DIR"

# налаштування: лише якщо їх ще немає
if [ ! -f "$CONF" ]; then
  printf '{\n  "vosk_model": "%s",\n  "whisper": "%s"\n}\n' "$DIR/models/$MODEL" "$WHISPER" > "$CONF"
  chown iothub:iothub "$CONF"
fi

say "Служба systemd"
cat > /etc/systemd/system/iot-voice.service <<EOF
[Unit]
Description=IoT Devices voice control (Vosk, offline)
After=network-online.target iot-hub.service
Wants=network-online.target

[Service]
User=iothub
# мікрофон (audio), камера (video), вставлені в саму Pi, і світлодіоди на GPIO 22/23/24 (gpio)
SupplementaryGroups=audio video gpio
Environment=IOT_VOICE_CONFIG=$CONF
Environment=HF_HOME=$DIR/hf
Environment=HF_HUB_OFFLINE=1
ExecStart=$DIR/venv/bin/python $DIR/iot_voice.py
Restart=always
RestartSec=5
Nice=5

[Install]
WantedBy=multi-user.target
EOF

# плати-«вуха» знаходять Pi самі (mDNS), IP вписувати не треба
cat > /etc/avahi/services/iot-voice.service <<'EOF'
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">IoT voice %h</name>
  <service><type>_iotvoice._tcp</type><port>8381</port></service>
</service-group>
EOF
systemctl reload avahi-daemon 2>/dev/null || systemctl restart avahi-daemon || true

systemctl daemon-reload
systemctl enable -q iot-voice
systemctl restart iot-voice
sleep 3
if systemctl is-active -q iot-voice; then
  say "Готово: сервіс iot-voice працює (порт 8381)"
  echo "Панель → вкладка «Голос». Журнал: journalctl -u iot-voice -f"
else
  echo "Сервіс не запустився:"; journalctl -u iot-voice -n 30 --no-pager; exit 1
fi
