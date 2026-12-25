#include <Arduino.h>
#include <SPI.h>
#include <RadioLib.h>

#if defined(BOARD_HELTEC_V3)
// ─── Hardware Pinout: Heltec WiFi LoRa 32 V3 (ESP32-S3 + SX1262) ─────────────
static const int PIN_CS    = 8;
static const int PIN_SCLK  = 9;
static const int PIN_MOSI  = 10;
static const int PIN_MISO  = 11;
static const int PIN_RST   = 12;
static const int PIN_BUSY  = 13;
static const int PIN_DIO1  = 14;
static const int PIN_TXEN  = -1;
static const int PIN_RXEN  = -1;
static const int PIN_LED   = 35;
static const bool USE_DIO2_RF_SWITCH = true;
#else
// ─── Hardware Pinout: DIY ESP32-S3-Zero + E22 (SX1262) ───────────────────────
static const int PIN_CS    = 7;
static const int PIN_SCLK  = 8;
static const int PIN_MOSI  = 9;
static const int PIN_MISO  = 10;
static const int PIN_RST   = 11;
static const int PIN_BUSY  = 12;
static const int PIN_DIO1  = 13;
static const int PIN_TXEN  = 3;
static const int PIN_RXEN  = 4;
static const int PIN_NP    = 21;
static const bool USE_DIO2_RF_SWITCH = false;
#endif

static void setStatusLed(uint8_t r, uint8_t g, uint8_t b) {
#if defined(BOARD_HELTEC_V3)
  digitalWrite(PIN_LED, (r || g || b) ? HIGH : LOW);
#else
  neopixelWrite(PIN_NP, r, g, b);
#endif
}

SPIClass loraSPI(FSPI);
SX1262 radio = new Module(PIN_CS, PIN_DIO1, PIN_RST, PIN_BUSY, loraSPI);

// ─── KISS Framing & Multi-Slot Protocol ──────────────────────────────────────
static const uint8_t FEND  = 0xC0;
static const uint8_t FESC  = 0xDB;
static const uint8_t TFEND = 0xDC;
static const uint8_t TFESC = 0xDD;

// Slot data ports (RX & TX):
// 0x00 = Slot 0 (Reticulum), 0x10 = Slot 1 (Meshtastic), 0x20 = Slot 2 (MeshCore)
static const uint8_t CMD_SLOT0_DATA = 0x00;
static const uint8_t CMD_SLOT1_DATA = 0x10;
static const uint8_t CMD_SLOT2_DATA = 0x20;
// Meta frame: [0x09][slot][rssi_hi][rssi_lo][snr_i8][raw_payload...]
static const uint8_t CMD_META_RX    = 0x09;
static const uint8_t CMD_SLOT_MASK  = 0x0A;
static const uint8_t CMD_SET_SLOT   = 0x0B;
// Ping / status
static const uint8_t CMD_DETECT     = 0x08;
static const uint8_t DETECT_REQ     = 0x73;
static const uint8_t DETECT_RESP    = 0x46;

struct RfSlot {
  const char* name;
  float freqMHz;
  float bwKHz;
  uint8_t sf;
  uint8_t cr;
  uint8_t syncWord;
  uint16_t preambleLen;
  int8_t powerDbm;
  uint32_t dwellMs;
  bool enabled;
};

static RfSlot slots[3] = {
  // Slot 0: Reticulum (867.500 MHz, BW 125 kHz, SF 8, CR 4/8)
  { "Reticulum",  867.500f, 125.0f,  8, 8, 0x12,  8, 22, 80, true },
  // Slot 1: Meshtastic RU 868 LongFast Slot 2 (869.075 MHz, BW 250 kHz, SF 11, CR 4/5)
  { "Meshtastic", 869.075f, 250.0f, 11, 5, 0x2B, 16, 22, 80, true },
  // Slot 2: MeshCore (868.825 MHz, BW 62.5 kHz, SF 7, CR 4/7)
  { "MeshCore",   868.825f,  62.5f,  7, 7, 0x12,  8, 22, 50, true },
};

volatile bool dioFlag = false;
void IRAM_ATTR onDio1() {
  dioFlag = true;
}

static int currentSlot = -1;
static uint32_t rnsHoldUntilMs = 0;
static uint8_t rxKissBuf[600];
static size_t rxKissLen = 0;
static bool inFrame = false;
static bool escaped = false;

struct TxItem {
  uint8_t slot;
  uint16_t len;
  uint8_t data[256];
};
static TxItem txQueue[6];
static volatile uint8_t txHead = 0, txTail = 0;

static void kissWriteByte(uint8_t b) {
  if (b == FEND) {
    Serial.write(FESC);
    Serial.write(TFEND);
  } else if (b == FESC) {
    Serial.write(FESC);
    Serial.write(TFESC);
  } else {
    Serial.write(b);
  }
}

static void kissSendPacket(uint8_t cmd, const uint8_t* data, size_t len) {
  Serial.write(FEND);
  kissWriteByte(cmd);
  for (size_t i = 0; i < len; i++) {
    kissWriteByte(data[i]);
  }
  Serial.write(FEND);
  Serial.flush();
}

static void kissSendMeta(uint8_t slot, int16_t rssiDbm, int8_t snrDb, const uint8_t* data, size_t len) {
  Serial.write(FEND);
  kissWriteByte(CMD_META_RX);
  kissWriteByte(slot);
  kissWriteByte((uint8_t)((rssiDbm >> 8) & 0xFF));
  kissWriteByte((uint8_t)(rssiDbm & 0xFF));
  kissWriteByte((uint8_t)snrDb);
  for (size_t i = 0; i < len; i++) {
    kissWriteByte(data[i]);
  }
  Serial.write(FEND);
  Serial.flush();
}

static bool applySlot(int idx) {
  if (idx < 0 || idx > 2) return false;
  if (currentSlot == idx) return true;
  const RfSlot& s = slots[idx];
  radio.standby();
  int state = radio.setFrequency(s.freqMHz);
  if (state != RADIOLIB_ERR_NONE) return false;
  state = radio.setBandwidth(s.bwKHz);
  if (state != RADIOLIB_ERR_NONE) return false;
  state = radio.setSpreadingFactor(s.sf);
  if (state != RADIOLIB_ERR_NONE) return false;
  state = radio.setCodingRate(s.cr);
  if (state != RADIOLIB_ERR_NONE) return false;
  state = radio.setSyncWord(s.syncWord);
  if (state != RADIOLIB_ERR_NONE) return false;
  state = radio.setPreambleLength(s.preambleLen);
  if (state != RADIOLIB_ERR_NONE) return false;
  radio.setOutputPower(s.powerDbm);
  currentSlot = idx;
  return true;
}

static void queueTx(uint8_t slot, const uint8_t* data, size_t len) {
  if (slot > 2 || len == 0 || len > 255) return;
  uint8_t next = (txHead + 1) % 6;
  if (next == txTail) return; // full
  txQueue[txHead].slot = slot;
  txQueue[txHead].len = len;
  memcpy(txQueue[txHead].data, data, len);
  txHead = next;
}

static void handleKissFrame(const uint8_t* buf, size_t len) {
  if (len == 0) return;
  uint8_t cmd = buf[0];
  if (cmd == CMD_DETECT && len >= 2 && buf[1] == DETECT_REQ) {
    uint8_t resp[1] = { DETECT_RESP };
    kissSendPacket(CMD_DETECT, resp, 1);
    return;
  }
  if (cmd == CMD_SLOT_MASK && len >= 2) {
    uint8_t mask = buf[1];
    slots[0].enabled = (mask & 0x01) != 0;
    slots[1].enabled = (mask & 0x02) != 0;
    slots[2].enabled = (mask & 0x04) != 0;
    return;
  }
  if (cmd == CMD_SET_SLOT && len >= 12) {
    uint8_t idx = buf[1];
    if (idx < 3) {
      uint32_t freqKHz = (uint32_t)buf[2] | ((uint32_t)buf[3] << 8) | ((uint32_t)buf[4] << 16) | ((uint32_t)buf[5] << 24);
      uint16_t bw100 = (uint16_t)buf[6] | ((uint16_t)buf[7] << 8);
      uint8_t sf = buf[8];
      uint8_t cr = buf[9];
      uint8_t sw = buf[10];
      int8_t pwr = (int8_t)buf[11];
      if (freqKHz >= 400000 && freqKHz <= 930000 && bw100 >= 78 && bw100 <= 5000 && sf >= 6 && sf <= 12 && cr >= 5 && cr <= 8) {
        slots[idx].freqMHz = freqKHz / 1000.0f;
        slots[idx].bwKHz = bw100 / 10.0f;
        slots[idx].sf = sf;
        slots[idx].cr = cr;
        slots[idx].syncWord = sw;
        slots[idx].powerDbm = (pwr < 2) ? 2 : ((pwr > 22) ? 22 : pwr);
        if (currentSlot == idx) currentSlot = -1;
      }
    }
    return;
  }
  if (cmd == CMD_SLOT0_DATA && len > 1) {
    queueTx(0, buf + 1, len - 1);
  } else if (cmd == CMD_SLOT1_DATA && len > 1) {
    queueTx(1, buf + 1, len - 1);
  } else if (cmd == CMD_SLOT2_DATA && len > 1) {
    queueTx(2, buf + 1, len - 1);
  }
}

static void pollSerial() {
  while (Serial.available()) {
    uint8_t b = (uint8_t)Serial.read();
    if (b == FEND) {
      if (inFrame && rxKissLen > 0) {
        handleKissFrame(rxKissBuf, rxKissLen);
      }
      inFrame = true;
      escaped = false;
      rxKissLen = 0;
      continue;
    }
    if (!inFrame) continue;
    if (escaped) {
      if (b == TFEND) b = FEND;
      else if (b == TFESC) b = FESC;
      escaped = false;
    } else if (b == FESC) {
      escaped = true;
      continue;
    }
    if (rxKissLen < sizeof(rxKissBuf)) {
      rxKissBuf[rxKissLen++] = b;
    }
  }
}

static void processTxQueue() {
  while (txTail != txHead) {
    TxItem item = txQueue[txTail];
    txTail = (txTail + 1) % 6;
    if (!applySlot(item.slot)) continue;
    radio.clearDio1Action();
    setStatusLed(32, 0, 0);
    radio.transmit(item.data, item.len);
    if (item.slot == 0) {
      rnsHoldUntilMs = millis() + 4000;
    }
    setStatusLed(0, 0, 0);
    radio.setDio1Action(onDio1);
  }
}

static void receiveOnSlot(int idx) {
  if (!slots[idx].enabled) return;
  if (!applySlot(idx)) return;

  // Step 1: Quick hardware CAD check
  dioFlag = false;
  int cad = radio.scanChannel();
  if (cad != RADIOLIB_LORA_DETECTED) {
    // Dwell briefly in RX in case preamble just started after CAD
    dioFlag = false;
    radio.startReceive();
    uint32_t t0 = millis();
    while (!dioFlag && (millis() - t0) < slots[idx].dwellMs) {
      pollSerial();
      if (txTail != txHead) return;
      delay(1);
    }
    if (!dioFlag) {
      uint32_t irq = radio.getIrqFlags();
      if (irq & (RADIOLIB_SX126X_IRQ_PREAMBLE_DETECTED | RADIOLIB_SX126X_IRQ_SYNC_WORD_VALID | RADIOLIB_SX126X_IRQ_HEADER_VALID)) {
        uint32_t t1 = millis();
        while (!dioFlag && (millis() - t1) < 1500) {
          pollSerial();
          delay(1);
        }
      }
    }
    if (!dioFlag) {
      radio.standby();
      return;
    }
  } else {
    // CAD detected LoRa activity — enter RX and wait for full packet
    dioFlag = false;
    radio.startReceive();
    uint32_t t0 = millis();
    while (!dioFlag && (millis() - t0) < 900) {
      pollSerial();
      delay(1);
    }
    if (!dioFlag) {
      uint32_t irq = radio.getIrqFlags();
      if (irq & (RADIOLIB_SX126X_IRQ_PREAMBLE_DETECTED | RADIOLIB_SX126X_IRQ_SYNC_WORD_VALID | RADIOLIB_SX126X_IRQ_HEADER_VALID)) {
        uint32_t t1 = millis();
        while (!dioFlag && (millis() - t1) < 1500) {
          pollSerial();
          delay(1);
        }
      }
    }
    if (!dioFlag) {
      radio.standby();
      return;
    }
  }

  uint8_t pkt[256];
  size_t plen = radio.getPacketLength();
  if (plen == 0 || plen > sizeof(pkt)) {
    radio.standby();
    return;
  }
  int state = radio.readData(pkt, plen);
  if (state == RADIOLIB_ERR_NONE) {
    int16_t rssi = (int16_t)roundf(radio.getRSSI());
    int8_t snr = (int8_t)roundf(radio.getSNR());
    if (idx == 0) setStatusLed(0, 24, 32);
    else if (idx == 1) setStatusLed(0, 32, 8);
    else setStatusLed(32, 16, 0);

    // Emit both slot-addressed data frame (for RNS/KISS) and rich meta frame
    uint8_t cmd = (idx == 0) ? CMD_SLOT0_DATA : (idx == 1 ? CMD_SLOT1_DATA : CMD_SLOT2_DATA);
    kissSendPacket(cmd, pkt, plen);
    kissSendMeta((uint8_t)idx, rssi, snr, pkt, plen);
    if (idx == 0) {
      rnsHoldUntilMs = millis() + 4000;
    }
    setStatusLed(0, 0, 0);
  }
  radio.standby();
}

static void continuousRnsHold() {
  if (!slots[0].enabled) return;
  if (!applySlot(0)) return;
  dioFlag = false;
  radio.startReceive();
  while ((int32_t)(millis() - rnsHoldUntilMs) < 0 || (slots[0].enabled && !slots[1].enabled && !slots[2].enabled)) {
    pollSerial();
    if (txTail != txHead) {
      processTxQueue();
      if (!slots[0].enabled) break;
      applySlot(0);
      dioFlag = false;
      radio.startReceive();
    }
    if (dioFlag) {
      dioFlag = false;
      uint8_t pkt[256];
      size_t plen = radio.getPacketLength();
      if (plen > 0 && plen <= sizeof(pkt) && radio.readData(pkt, plen) == RADIOLIB_ERR_NONE) {
        int16_t rssi = (int16_t)roundf(radio.getRSSI());
        int8_t snr = (int8_t)roundf(radio.getSNR());
        setStatusLed(0, 24, 32);
        kissSendPacket(CMD_SLOT0_DATA, pkt, plen);
        kissSendMeta(0, rssi, snr, pkt, plen);
        rnsHoldUntilMs = millis() + 4000;
        setStatusLed(0, 0, 0);
      }
      radio.startReceive();
    }
    delay(1);
  }
  radio.standby();
}

void setup() {
  Serial.begin(115200);
  delay(300);
#if defined(BOARD_HELTEC_V3)
  pinMode(PIN_LED, OUTPUT);
#endif
  setStatusLed(0, 8, 16);

  loraSPI.begin(PIN_SCLK, PIN_MISO, PIN_MOSI, PIN_CS);
  int state = radio.begin(867.5f, 125.0f, 8, 8, 0x12, 22, 8, 1.8f);
  if (state == RADIOLIB_ERR_NONE) {
    if (USE_DIO2_RF_SWITCH) {
      radio.setDio2AsRfSwitch(true);
    } else {
      radio.setRfSwitchPins(PIN_RXEN, PIN_TXEN);
      radio.setDio2AsRfSwitch(false);
    }
    radio.setCurrentLimit(140.0f);
    radio.setCRC(true);
    radio.setDio1Action(onDio1);
    setStatusLed(0, 20, 0);
    delay(200);
  } else {
    setStatusLed(40, 0, 0);
  }
  setStatusLed(0, 0, 0);
}

void loop() {
  pollSerial();
  processTxQueue();
  if ((int32_t)(millis() - rnsHoldUntilMs) < 0 || (slots[0].enabled && !slots[1].enabled && !slots[2].enabled)) {
    continuousRnsHold();
  }
  for (int i = 0; i < 3; i++) {
    receiveOnSlot(i);
    pollSerial();
    processTxQueue();
    if (i == 0 && ((int32_t)(millis() - rnsHoldUntilMs) < 0 || (slots[0].enabled && !slots[1].enabled && !slots[2].enabled))) {
      continuousRnsHold();
    }
  }
}
