#ifndef SPIFFS_H_
#define SPIFFS_H_

#include <Arduino.h>
#include "print_log.h"

/* Wrapper-Funktor für LittleFS-Persistenz */
bool littlefs_begin(bool format = false);
File openLittlefs(const char* path, const char* mode);

/* Persistenz-API für logRuntimeLevel */
void logLoadLevel(void);
void logSaveLevel(uint8_t level);

#endif /* SPIFFS_H_ */
