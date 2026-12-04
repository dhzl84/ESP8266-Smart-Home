#ifndef SPIFFS_H_
#define SPIFFS_H_

#include <Arduino.h>
#include <LittleFS.h>  /* FS.begin(), File, LittleFS.open() */

/* Wrapper-Funktor für LittleFS.begin() — nutzt den globalen FS.begin() aus <Arduino.h> */
static inline bool littlefs_begin(bool format = false) {
  return FS.begin(format);
}

/* Öffnet eine Datei im globalen File-Objekt des Arduino-Frameworks */
static inline File openLittlefs(const char* path, const char* mode) {
  return LittleFS.open(path, mode);
}

#endif /* SPIFFS_H_ */
