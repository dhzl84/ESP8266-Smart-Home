#ifndef SPIFFS_H_
#define SPIFFS_H_

#include <Arduino.h>
#include <LittleFS.h>

/* Wrapper-Funktor für LittleFS.begin() — nutzt den globalen LittleFS.begin() ohne Argumente */
static inline bool littlefs_begin_noarg(void) {
  return LittleFS.begin();
}

/* Öffnet eine Datei im globalen File-Objekt des Arduino-Frameworks */
static inline File openLittlefs(const char* path, const char* mode) {
  return LittleFS.open(path, mode);
}

/* Persistenz-API für logRuntimeLevel — wird in print_log.cpp implementiert */
void logSpiffsInit(void);
void logSpiffsReload(void);
void logSpiffsSave(uint8_t level);

/**
 * Lädt den gespeicherten Log-Level aus LittleFS.
 * Wird von main.cpp aufgerufen.
 */
extern void logLoadLevel(void);

/**
 * Speichert den aktuellen Runtime-Log-Level zurück in LittleFS.
 * Wird von main.cpp aufgerufen.
 */
extern void logSaveLevel(uint8_t level);

#endif /* SPIFFS_H_ */
