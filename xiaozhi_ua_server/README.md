# 🎙️ Xiaozhi UA Server — Локальний Add-on для Home Assistant

Готовий локальний додаток (Add-on) для **Home Assistant OS / Supervised** без окремих LXC-контейнерів.

* **Кастомна прошивка для плати:** [KBADPO/xiaozhi-esp32](https://github.com/KBADPO/xiaozhi-esp32)

## 📦 Як встановити на Home Assistant

1. Скопіюйте всю папку **`xiaozhi_ua_server`** у директорію **`/addons/`** на вашому сервері Home Assistant (через Samba Share, Studio Code Server або SCP — щоб вийшов шлях `/addons/xiaozhi_ua_server/config.yaml`).
2. У Home Assistant відкрийте: **Налаштування → Додатки → Магазин додатків → ⋮ (справа вгорі) → Перевірити наявність оновлень**.
3. Унизу списку в розділі **Локальні додатки** з'явиться **Xiaozhi UA Server** → натисніть **Встановити** (збірка займе 1–2 хвилини).
4. Перейдіть на вкладку **Конфігурація (Configuration)** додатка та вставте ваш **`gemini_api_key`** (або Groq/OpenAI) → **Зберегти**.
5. Запустіть додаток (**Запуск** + увімкніть **Запуск при завантаженні**).
6. Натисніть **Відкрити веб-інтерфейс** (або відкрийте `http://<IP_ВАШОГО_HA>:8000/`).

## 📱 Переключення плати на сервер HA

1. Введіть пристрій у режим Wi-Fi налаштувань: **короткий клік `BOOT` після увімкнення** плати — з'явиться мережа `Xiaozhi-XXXX` і портал `192.168.4.1`. Увага: утримання `BOOT` під час увімкнення — це режим прошивки (download mode), а не портал! Якщо плата запам'ятала недоступну стару мережу, надійніше очистити розділ NVS по USB-кабелю: `esptool --chip esp32s3 --port COMx erase-region 0x9000 0x4000` (повний розмір розділу `nvs`; не `0x6000`, щоб не зачепити `otadata`) — після цього портал відкриється автоматично при увімкненні.
2. У полі **OTA URL** вкажіть:
   ```text
   http://<IP_ВАШОГО_HA>:8000/xiaozhi/ota/
   ```
3. При переїзді на домашній HA просто скопіюйте папку `/addons/xiaozhi_ua_server/` на новий HA, вкажіть ключ у Конфігурації та оновіть OTA URL на IP домашнього HA.

---

## 🌐 Перехід на іншу мову (English, Polski, Deutsch тощо)

Розпізнавання голосу (Gemini / Whisper) та ШІ-модель працюють майже з будь-якою мовою автоматично. Щоб перевести помічника на іншу мову, потрібно змінити лише два параметри:

1. **Системний промпт (`system_prompt.txt`):**
   * Відкрийте файл `system_prompt.txt` у папці додатка (або промпт-інструкцію) та замініть вимогу спілкуватися українською на потрібну мову (наприклад: *"Always reply in English, briefly in 2-4 sentences."*).
2. **Голос озвучування EdgeTTS (`XIAOZHI_VOICE`):**
   * У `local_test_server.py` (або через змінну середовища `XIAOZHI_VOICE`) вкажіть код голосу Microsoft EdgeTTS для вашої мови, наприклад:
     * **English (US):** `en-US-AndrewNeural` (чоловічий), `en-US-EmmaNeural` (жіночий)
     * **English (UK):** `en-GB-RyanNeural` (чоловічий), `en-GB-SoniaNeural` (жіночий)
     * **Polski:** `pl-PL-MarekNeural` (чоловічий), `pl-PL-ZofiaNeural` (жіночий)
     * **Deutsch:** `de-DE-ConradNeural` (чоловічий), `de-DE-KatjaNeural` (жіночий)
     * **Français:** `fr-FR-HenriNeural` (чоловічий), `fr-FR-DeniseNeural` (жіночий)
   * Повний список голосів можна переглянути командою `edge-tts --list-voices`.
   * У додатку Home Assistant ці два параметри (`tts_voice` та `system_prompt`) також доступні прямо на вкладці **Конфігурація (Configuration)** — без редагування файлів!

---

## 🇬🇧 English Guide

Lightweight local AI voice assistant server for **Xiaozhi ESP32** (`Waveshare ESP32-S3-Touch-LCD-1.83`, etc.) running as a **Home Assistant Local Add-on** with sidebar (**Ingress**) support, conversation history, screen/power controls, and EdgeTTS voice customization.

* **Custom ESP32 Firmware:** [KBADPO/xiaozhi-esp32](https://github.com/KBADPO/xiaozhi-esp32)

### Installation
1. Copy the **`xiaozhi_ua_server`** folder to **`/addons/`** on your Home Assistant server (`/addons/xiaozhi_ua_server/config.yaml`).
2. In Home Assistant go to **Settings → Add-ons → Add-on Store → ⋮ → Check for updates**.
3. Under **Local add-ons**, open **Xiaozhi UA Server** and click **Install**.
4. In the **Configuration** tab, set your **`gemini_api_key`** (or `groq_api_key` / `openai_api_key`).
5. Start the add-on and enable **Show in sidebar**.
6. Point your ESP32 device **OTA URL** (via `192.168.4.1` → *Advanced*) to:
   ```text
   http://<YOUR_HA_IP>:8000/xiaozhi/ota/
   ```

### Switching Language
In the add-on **Configuration** tab, simply change:
* **`tts_voice`** — any Microsoft EdgeTTS voice code, e.g.:
  * English (US): `en-US-AndrewNeural`, `en-US-EmmaNeural`
  * English (UK): `en-GB-RyanNeural`, `en-GB-SoniaNeural`
  * Polish: `pl-PL-MarekNeural`, `pl-PL-ZofiaNeural`
  * German: `de-DE-ConradNeural`, `de-DE-KatjaNeural`
* **`system_prompt`** — custom instructions for the AI in your language (e.g., *"You are a friendly assistant. Reply in English in 2-4 short sentences."*). Leave empty to use the built-in Ukrainian child-safe prompt.


