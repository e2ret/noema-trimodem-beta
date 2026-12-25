# NOEMA TriModem (Beta для тестирования)

> **Статус:** Beta-версия для тестирования.
> Один модем **Heltec WiFi LoRa 32 V3 (SX1262)** одновременно работает с тремя сетями LoRa через time-division + CAD preamble lock:
> - **Reticulum / LXMF** (KISS TCP `127.0.0.1:7634`)
> - **Meshtastic** (LongFast / custom PSK)
> - **MeshCore** (`#public` + хештег-каналы `#...`)
>
> Частоты и радиопараметры (SF/BW/CR/TX) для каждого слота задаются в веб-интерфейсе на вкладке **Настройки** без перепрошивки.

## Быстрая установка (Armbian / Orange Pi / Raspberry Pi / Debian)

```bash
git clone https://github.com/e2ret/noema-trimodem-beta.git
cd noema-trimodem-beta
sudo bash install.sh
```

Если плата Heltec V3 уже подключена по USB и её нужно сразу прошить готовой прошивкой:
```bash
sudo bash install.sh --flash
```

После установки веб-интерфейс доступен на порту **8080**:
`http://<IP-адрес-устройства>:8080`

Прошивку `.bin` можно также загружать прямо из веб-интерфейса (**Настройки → Прошивка Heltec V3 (.bin)**).

## Сборка прошивки из исходников (PlatformIO)

```bash
cd firmware
pio run -e heltec_v3 -t upload
```

## Основные возможности

- Единый чат **RNS / Meshtastic / MeshCore** + полноэкранный режим чата
- Графики сигнала **RSSI / SNR** и активности эфира
- **NomadNet / RNS** клиент и браузер страниц `.mu`
- История сообщений в **SQLite** с экспортом в CSV
- Настройка частот и радиопараметров слотов из веб-интерфейса без перепрошивки
- Поддержка хештег-каналов MeshCore (`#ping`, `#ru`, `#test` и т.д.) и кастомных PSK Meshtastic
- Переключаемый мост **Meshtastic ↔ MeshCore**
- RU / EN интерфейс
