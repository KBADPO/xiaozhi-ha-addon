# 🎙️ Xiaozhi UA Server — Home Assistant Add-on Repository

Локальний україномовний (і багатомовний) ШІ-сервер для голосового помічника **Xiaozhi ESP32** (`Waveshare ESP32-S3-Touch-LCD-1.83` та сумісні плати) із панеллю керування у боковому меню Home Assistant (**Ingress**).

* **Кастомна прошивка для плати:** [KBADPO/xiaozhi-esp32](https://github.com/KBADPO/xiaozhi-esp32)

## 🚀 Встановлення з GitHub у Home Assistant
1. У Home Assistant відкрийте: **Налаштування → Додатки → Магазин додатків → ⋮ (справа вгорі) → Репозиторії (Repositories)**.
2. Додайте це посилання:
   ```text
   https://github.com/KBADPO/xiaozhi-ha-addon
   ```
3. Закрийте вікно, натисніть **Xiaozhi UA Server → Встановити**.
4. У вкладці **Конфігурація** вставте ваш **`gemini_api_key`** (за потреби змініть `tts_voice` чи `system_prompt`).
5. Запустіть додаток і увімкніть **Показувати на бічній панелі (Show in sidebar)**.

---

## 🇬🇧 Quick Install (Home Assistant)
* **Custom ESP32 Firmware:** [KBADPO/xiaozhi-esp32](https://github.com/KBADPO/xiaozhi-esp32)

1. Go to **Settings → Add-ons → Add-on Store → ⋮ → Repositories**.
2. Add: `https://github.com/KBADPO/xiaozhi-ha-addon`
3. Install **Xiaozhi UA Server**, set your **`gemini_api_key`** in **Configuration**, start the add-on, and enable **Show in sidebar**.
4. Point your ESP32 **OTA URL** (`192.168.4.1` → *Advanced*) to `http://<YOUR_HA_IP>:8000/xiaozhi/ota/`.
