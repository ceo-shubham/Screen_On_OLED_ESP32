#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <string.h>

#define SCREEN_WIDTH 128
#define SCREEN_HEIGHT 64
#define FRAME_BYTES 1024
#define SERIAL_BAUD 921600

// 800 kHz I2C during frame flush for ~25-40 FPS (change 800000UL to 400000UL if OLED glitches)
Adafruit_SSD1306 display(SCREEN_WIDTH, SCREEN_HEIGHT, &Wire, -1, 800000UL, 400000UL);

const uint8_t SYNC_MAGIC[4] = {0xAA, 0x55, 0xF0, 0x0F};

enum RxState {
  WAIT_SYNC,
  READ_FRAME
};

RxState rxState = WAIT_SYNC;
uint8_t syncIdx = 0;
uint16_t frameIdx = 0;
uint8_t frameBuf[FRAME_BYTES];
unsigned long lastFrameTime = 0;
bool hasReceivedFrame = false;

void showStatusScreen(const char* line1, const char* line2) {
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(16, 22);
  display.println(line1);
  display.setCursor(16, 36);
  display.println(line2);
  display.display();
}

void setup() {
  Serial.setRxBufferSize(4096);
  Serial.begin(SERIAL_BAUD);

  if (!display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    while (1); // OLED wiring check karo agar screen on na ho
  }

  showStatusScreen("YT SCREEN READY", "WAITING FOR PC");
}

void loop() {
  while (Serial.available() > 0) {
    uint8_t b = (uint8_t)Serial.read();

    if (rxState == WAIT_SYNC) {
      if (b == SYNC_MAGIC[syncIdx]) {
        syncIdx++;
        if (syncIdx == 4) {
          syncIdx = 0;
          frameIdx = 0;
          rxState = READ_FRAME;
        }
      } else {
        syncIdx = (b == SYNC_MAGIC[0]) ? 1 : 0;
      }
    } else {
      frameBuf[frameIdx++] = b;
      if (frameIdx >= FRAME_BYTES) {
        memcpy(display.getBuffer(), frameBuf, FRAME_BYTES);
        display.display();
        Serial.write('K');
        lastFrameTime = millis();
        hasReceivedFrame = true;
        rxState = WAIT_SYNC;
        break;
      }
    }
  }

  if (hasReceivedFrame && (millis() - lastFrameTime > 5000)) {
    hasReceivedFrame = false;
    showStatusScreen("NO SIGNAL", "START YT SCRIPT");
  }
}
