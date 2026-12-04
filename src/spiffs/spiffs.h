#ifndef SPIFFS_H_
#define SPIFFS_H_

#include <Arduino.h>

/* print_log.h enthält LOG_ERROR, LOG_WARNING, LOG_INFO, logRuntimeLevel, LogError, LogWarning, LogInfo */
#include "print_log.h"

/* Wrapper-Funktor für LittleFS.begin() — nutzt den globalen FS.begin() aus <Arduino.h> */
bool littlefs_begin(bool format = false);

/* Öffnet eine Datei im globalen File-Objekt des Arduino-Frameworks */
File openLittlefs(const char* path, const char* mode);

/* Persistenz-API für logRuntimeLevel — wird in print_log.cpp implementiert */
void logLoadLevel(void);
void logSaveLevel(uint8_t level);

#endif /* SPIFFS_H_ */
