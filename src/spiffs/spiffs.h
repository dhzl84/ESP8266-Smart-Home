#ifndef SPIFFS_H_
#define SPIFFS_H_

#include <Arduino.h>

/* Wenn print_log.h bereits inkludiert wurde (z.B. durch main.cpp),
   sind LOG_ERROR, LOG_WARNING, LOG_INFO, logRuntimeLevel, LogError, LogWarning, LogInfo verfügbar.
   Ansonsten müssen diese hier deklariert werden. */
#ifndef LOG_ERROR
  #define LOG_ERROR   0
#endif
#ifndef LOG_WARNING
  #define LOG_WARNING 1
#endif
#ifndef LOG_INFO
  #define LOG_INFO    2
#endif

/* Wrapper-Funktor für LittleFS.begin() — nutzt den globalen FS.begin() aus <Arduino.h> */
bool littlefs_begin(bool format = false);

/* Öffnet eine Datei im globalen File-Objekt des Arduino-Frameworks */
File openLittlefs(const char* path, const char* mode);

/* Persistenz-API für logRuntimeLevel — wird in print_log.cpp implementiert */
void logLoadLevel(void);
void logSaveLevel(uint8_t level);

#endif /* SPIFFS_H_ */
