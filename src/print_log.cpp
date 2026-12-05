/*===================================================================================================================*/
/* includes                                                                                                    */
/*===================================================================================================================*/
#include <stdarg.h>
#include <string.h>
#include <stdio.h>
#include <time.h>
#include "print_log.h"
#include "main.h"          /* myConfig: the runtime level this build writes lives in the configuration */

/*===================================================================================================================*/
/* console ring                                                                                                */
/*===================================================================================================================*/
/* Newest LOG_RING_BYTES bytes of console text. consoleBytesCaptured counts every byte since boot or the last
   clear, so the byte with index i always sits in slot (i % LOG_RING_BYTES): the newest byte is at
   (consoleBytesCaptured - 1) % LOG_RING_BYTES and the oldest byte still on record has index
   consoleBytesCaptured - logBytesVisible(). Writing at the slot of consoleBytesCaptured overwrites the oldest
   byte, which evicts whole lines from the front. */

static char consoleRing[LOG_RING_BYTES];
static uint32_t consoleBytesCaptured = 0;

void logCaptureByte(uint8_t c) {
  consoleRing[consoleBytesCaptured % LOG_RING_BYTES] = static_cast<char>(c);
  consoleBytesCaptured++;
}

void logCaptureBytes(const uint8_t* buffer, size_t size) {
  for (size_t i = 0; i < size; i++) {
    logCaptureByte(static_cast<uint8_t>(buffer[i]));
  }
}

void logClear(void) {
  consoleBytesCaptured = 0;
}

uint32_t logBytesCaptured(void) {
  return consoleBytesCaptured;
}

uint32_t logBytesVisible(void) {
  return (consoleBytesCaptured < LOG_RING_BYTES) ? consoleBytesCaptured : LOG_RING_BYTES;
}

char logByteAt(uint32_t index) {
  return consoleRing[index % LOG_RING_BYTES];
}

/* true when index starts a whole line: the byte in front of it is a line feed and is still in the ring.
   Index 0 is the start of the capture, so it starts a line as well. */
bool logLineStart(uint32_t index) {
  if (index == 0) {
    return true;
  }
  if (index <= (consoleBytesCaptured - logBytesVisible())) {
    return false;  /* the byte in front was overwritten, the line is only partially on record */
  }
  return logByteAt(index - 1) == '\n';
}

void logWindowSnapshot(LogWindow* window) {
  const uint32_t oldest = consoleBytesCaptured - logBytesVisible();

  uint32_t linesTotal = 0;
  for (uint32_t i = oldest; i < consoleBytesCaptured; i++) {
    if (logByteAt(i) == '\n') {
      linesTotal++;
    }
  }

  /* the window shows every complete line the ring still holds, plus a possibly unfinished newest one */
  window->linesTotal = linesTotal;
  window->start = oldest;
  window->end = consoleBytesCaptured;
}

void logHtmlAppend(char* row, size_t* rowLen, char c) {
  if (c == '\r') {
    return;  /* the browser breaks the line at the line feed, the carriage return of println() is dropped */
  }
  const char* entity = nullptr;
  switch (c) {
    case '&':
      entity = "&amp;";
      break;
    case '<':
      entity = "&lt;";
      break;
    case '>':
      entity = "&gt;";
      break;
    default:
      break;
  }
  if (entity == nullptr) {
    row[(*rowLen)++] = c;
    return;
  }
  for (size_t i = 0; entity[i] != '\0'; i++) {
    row[(*rowLen)++] = entity[i];
  }
}

/*===================================================================================================================*/
/* logging                                                                                                           */
/*===================================================================================================================*/
/* one line goes to the web console ring and, in debug builds, to the UART; the level decides whether it is written */
static void logWrite(const char* text, size_t len) {
  logCaptureBytes(reinterpret_cast<const uint8_t*>(text), len);
  #ifdef CFG_DEBUG
  Serial.write(reinterpret_cast<const uint8_t*>(text), len);
  #endif
}

/* the [hh:mm:ss] prefix: NTP local time once the clock is synced, before that the uptime since reset */
static void logWriteTimestamp(void) {
  char prefix[16];
  int len;
  const time_t now = time(nullptr);
  if (now >= 1577836800) {  /* 2020-01-01 UTC: a plausible NTP time, show the local wall clock */
    tm local;
    localtime_r(&now, &local);
    len = snprintf(prefix, sizeof(prefix), "[%02d:%02d:%02d] ",
                   local.tm_hour, local.tm_min, local.tm_sec);
  } else {  /* no time yet: hours wrap at 100 so the prefix keeps its fixed width */
    const uint32_t up = static_cast<uint32_t>(millis() / 1000UL);
    len = snprintf(prefix, sizeof(prefix), "[%02u:%02u:%02u] ",
                   static_cast<unsigned int>((up / 3600U) % 100U),
                   static_cast<unsigned int>((up / 60U) % 60U),
                   static_cast<unsigned int>(up % 60U));
  }
  if (len > 0) {
    logWrite(prefix, static_cast<size_t>(len));
  }
}

void logPrintf(uint8_t level, PGM_P format, ...) {
  if (level > myConfig.log_runtime_level) {
    return;
  }
  static char line[LOG_LINE_BYTES];  /* static: spares the 4 kB cont stack of the ESP8266 */
  va_list args;
  va_start(args, format);
  const int written = vsnprintf_P(line, sizeof(line), format, args);
  va_end(args);
  if (written < 0) {
    return;
  }
  size_t len = static_cast<size_t>(written);
  if (len >= sizeof(line)) {
    len = sizeof(line) - 1;
    memcpy(line + len - 3, "...", 3);
  }
  logWriteTimestamp();
  logWrite(line, len);
  logWrite("\n", 1);
}
