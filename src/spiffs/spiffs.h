#ifndef SPIFFS_H_
#define SPIFFS_H_

#include <Arduino.h>
#include "print_log.h"

/* Wrapper um LittleFS.begin() — nutzt den globalen FS.begin() aus <Arduino.h> */
bool littlefs_begin(bool format = false);

/* Öffnet eine Datei im globalen File-Objekt des Arduino-Frameworks */
File openLittlefs(const char* path, const char* mode);

#endif /* SPIFFS_H_ */
