/* PC stand-ins for the ATtiny1616 NVM, used by host_test.c. */
#include <stdint.h>
#include <string.h>

extern uint8_t flash[0x4000], pagebuf[64], eeprom_id;
extern uint16_t latch;
extern int rebooted, stall, erases;

#define CMD_ERASE      2
#define CMD_ERASEWRITE 3
#define CMD_BUFCLR     4

static inline void nvm(uint8_t cmd)
{
    if (cmd == CMD_BUFCLR) {
        memset(pagebuf, 0xFF, sizeof pagebuf);
    } else if (cmd == CMD_ERASE) {
        memset(flash + latch, 0xFF, 64);
        stall = 1;
        erases++;
    } else if (cmd == CMD_ERASEWRITE) {
        memcpy(flash + latch, pagebuf, 64);
        memset(pagebuf, 0xFF, sizeof pagebuf);   /* hardware clears it after a write */
        stall = 1;
    }
}
static inline void buf_put(uint16_t a, uint8_t v) { latch = a & ~63u; pagebuf[a & 63] = v; }
#define BUF_PTR(a) (latch = (uint16_t)((a) & ~63u), &pagebuf[(a) & 63])
static inline uint8_t flash_get(uint16_t a) { return flash[a]; }
static inline uint8_t my_id(void) { return eeprom_id; }
static inline void reboot(void) { rebooted = 1; }

static inline uint16_t _crc_xmodem_update(uint16_t crc, uint8_t data)
{
    crc ^= (uint16_t)data << 8;
    for (int i = 0; i < 8; i++)
        crc = (crc & 0x8000) ? (crc << 1) ^ 0x1021 : crc << 1;
    return crc;
}
