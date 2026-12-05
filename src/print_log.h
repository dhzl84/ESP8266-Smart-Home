#ifndef PRINT_LOG_H_
#define PRINT_LOG_H_

/*===================================================================================================================*/
/* logging                                                                                                           */
/*===================================================================================================================*/
/* LogError(), LogWarning() and LogInfo() take a printf format and its arguments. Each call writes one line (the
   line feed is added here), prefixed with [hh:mm:ss], into the RAM ring the web console shows and, in CFG_DEBUG
   builds, to Serial. Which calls are written is decided at runtime by myConfig.log_runtime_level alone (see main.h).
   The format must be a string literal; it is kept in flash. Lines longer than LOG_LINE_BYTES end in "...".
   Not for use in interrupt or SDK event context. */

/* tunables, override from platformio.ini build flags (-DLOG_RING_BYTES=8192) */
#ifndef LOG_RING_BYTES
  #define LOG_RING_BYTES 4096  /* bytes of console text kept in RAM; the ring is all the window can show */
#endif
#ifndef LOG_LINE_BYTES
  #define LOG_LINE_BYTES 256   /* longest formatted message, including the terminating NUL */
#endif
#if (LOG_RING_BYTES < 256) || (LOG_RING_BYTES > 65535)
  #error "LOG_RING_BYTES must be between 256 and 65535 bytes"
#endif

#include <Arduino.h>
#include <stddef.h>
#include <stdint.h>

/*===================================================================================================================*/
/* ring buffer API, implemented in print_log.cpp                                                                 */
/*===================================================================================================================*/
void logCaptureByte(uint8_t c);                            /* called per byte by the logger */
void logCaptureBytes(const uint8_t* buffer, size_t size);  // NOLINT: array parameter, must stay a reference
void logClear(void);                                       /* drop what is captured, start a fresh window */
uint32_t logBytesCaptured(void);                           /* bytes captured since boot or last clear */
uint32_t logBytesVisible(void);                            /* bytes of that which still fits in the ring */

/* a byte-addressed view of the newest console text; indexes count from the first captured byte */
char logByteAt(uint32_t index);
bool logLineStart(uint32_t index);                         /* is the byte in front of index a line feed? */

struct LogWindow {
  uint32_t linesTotal;  /* complete (line feed terminated) lines in the ring */
  uint32_t start;       /* index of the first byte the window shows */
  uint32_t end;         /* index one past the last byte the window shows */
};

/* snapshot of every complete line the ring still holds; taken before the window is streamed so that bytes
   written while the page is sent cannot change what has already been shown */
void logWindowSnapshot(LogWindow* window);  // NOLINT: out parameter, cannot be a reference

/* append one console byte to an HTML text run as it is shown in the window: carriage returns are dropped, the
   three markup significant bytes become their entities. The caller keeps six spare bytes in the row. */
void logHtmlAppend(char* row, size_t* rowLen, char c);  // NOLINT: out parameters

/*===================================================================================================================*/
/* log levels                                                                                                        */
/*===================================================================================================================*/
#define LOG_ERROR   0  /* malfunction or fallback to defaults */
#define LOG_WARNING 1  /* should be looked at, the device keeps working */
#define LOG_INFO    2  /* running values and dumps */

/* the level this build writes lives in the configuration: myConfig.log_runtime_level, declared in main.h */

void logPrintf(uint8_t level, PGM_P format, ...) __attribute__((format(printf, 2, 3)));

/* LittleFS wrapper für print_log_spiffs */
bool littlefs_begin(bool format = false);

#define LogError(format, ...)   logPrintf(LOG_ERROR,   PSTR(format), ##__VA_ARGS__)
#define LogWarning(format, ...) logPrintf(LOG_WARNING, PSTR(format), ##__VA_ARGS__)
#define LogInfo(format, ...)    logPrintf(LOG_INFO,    PSTR(format), ##__VA_ARGS__)

#endif  // PRINT_LOG_H_
