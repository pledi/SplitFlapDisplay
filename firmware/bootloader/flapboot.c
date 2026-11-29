/*
 * flapboot: RS-485 bootloader for the split-flap driver board (ATtiny1616).
 *
 * Lives in the BOOT section (0x0000-0x05FF, fuse BOOTEND=0x06); the app is
 * linked at 0x0600 (headroom: the layout is fixed once installed). Design and protocol: docs/rs485-bootloader-design.md.
 *
 * Receive only. The RS-485 pins are not on a USART (RX = PA7, DE = PA6), so
 * RX is bit-banged at 9600 8N1, timed by TCA0. The CPU runs at 10 MHz
 * (20 MHz oscillator / 2; in spec at 3.3 V). A record is processed when its
 * line ends, which takes longer than the gap to the next start bit, so the
 * host follows every record with 0xFF fillers: a 0xFF byte has a single
 * falling edge, so missing it costs nothing and the receiver resyncs.
 *
 * The bus carries Intel HEX text only (':', '0'-'9', 'A'-'F', CR/LF), never
 * an 'm', so modules running the app ignore the whole transfer.
 *
 *   type 0x0B START  8 data bytes: target mask, bit n = module ID n
 *                    (byte 0 bit 0 = ID 0). Starts a session if our ID is
 *                    in it: erases the app's first page, so from here on a
 *                    power cut leaves "no app" and we stay in the bootloader.
 *   type 0x00 DATA   exactly 16 bytes, 16-aligned, 0x0600 <= addr < 0x4000.
 *                    A 64 B page is written only once all 4 of its records
 *                    arrived back to back; done pages are skipped, so the
 *                    host can repeat the whole stream to fill gaps.
 *   type 0x0C COMMIT 4 data bytes: image length (BE, whole pages: the host
 *                    pads with 0xFF), CRC-16/XMODEM (BE) of the padded
 *                    image. If every page is done and the CRC over
 *                    flash matches, the first page is written last and the
 *                    chip resets into the new app.
 *
 * The EEPROM is never written (calibration and ID survive). Our ID is read
 * from EEPROM address 5, same as the app.
 *
 * Entry, after every reset:
 *   no app (0xFF at 0x0600)          -> stay until a COMMIT succeeds
 *   software reset + magic in SRAM   -> listen ~30 s (the app's 'b' command)
 *   anything else (power-on, BOD...) -> listen ~300 ms, then start the app
 *
 * HOST_TEST builds the same protocol code for the PC with the hardware
 * replaced by arrays (see test/), so the parser and page logic are tested
 * against the real host encoder.
 */

#include <stdint.h>

#define APP_START     0x0600u
#define FLASH_END     0x4000u
#define PAGE          64u
#define NPAGES        ((FLASH_END - APP_START) / PAGE)   /* 232 */
#define ID_ADDR       5u                                 /* EEPROM, as in the app */
#define MAGIC         0xB007u                            /* app -> bootloader request */
#define REC_MAX       (5 + 16)                           /* LL AAAA TT data[16] CC */

#define T_DATA   0x00
#define T_START  0x0B
#define T_COMMIT 0x0C

/* ------------------------------------------------------------------------ */
/* hardware layer                                                           */
/* ------------------------------------------------------------------------ */
#ifndef HOST_TEST
#include <avr/io.h>
#include <avr/xmega.h>
#include <util/crc16.h>

#define MAGIC_ADDR    RAMSTART     /* first SRAM word; app writes it right before SWRR */

static inline void nvm(uint8_t cmd)
{
    _PROTECTED_WRITE_SPM(NVMCTRL.CTRLA, cmd);
    while (NVMCTRL.STATUS & NVMCTRL_FBUSY_bm)
        ;
}
/* writes go to the NVM page buffer; the page written is the one last addressed */
static inline void buf_put(uint16_t addr, uint8_t v) { *(volatile uint8_t *)(MAPPED_PROGMEM_START + addr) = v; }
#define BUF_PTR(addr) ((volatile uint8_t *)(MAPPED_PROGMEM_START + (addr)))
static inline uint8_t flash_get(uint16_t addr) { return *(const volatile uint8_t *)(MAPPED_PROGMEM_START + addr); }
static inline uint8_t my_id(void) { return *(const volatile uint8_t *)(MAPPED_EEPROM_START + ID_ADDR); }
static inline void reboot(void) { _PROTECTED_WRITE(RSTCTRL.SWRR, RSTCTRL_SWRE_bm); for (;;); }
#define CMD_ERASE      NVMCTRL_CMD_PAGEERASE_gc
#define CMD_ERASEWRITE NVMCTRL_CMD_PAGEERASEWRITE_gc
#define CMD_BUFCLR     NVMCTRL_CMD_PAGEBUFCLR_gc
#define STATIC static

#else
#include "test/host_hw.h"
#define STATIC
#endif

/* ------------------------------------------------------------------------ */
/* protocol state (no startup code: everything set explicitly)              */
/* ------------------------------------------------------------------------ */
typedef struct {
    uint8_t n;                        /* bytes in rec, 0xFF = not inside a record */
    uint8_t nib;                      /* high nibble pending (0x10 = none) */
    uint8_t session;
    uint8_t cur_page, cur_mask;
    uint8_t rec[REC_MAX];
    uint8_t page0[PAGE];              /* app page 0 waits in RAM until COMMIT */
    uint8_t done[NPAGES];             /* 1 = page written in this session */
} state_t;
#ifndef HOST_TEST
#define NOINIT __attribute__((section(".noinit")))   /* never cleared: main reads the magic at RAMSTART first */
#else
#define NOINIT
#endif
STATIC state_t st_mem NOINIT;

/* Reach the state through a pointer register (2-byte ldd/std) instead of
   absolute lds/sts (4 bytes each). */
#ifndef HOST_TEST
#define BASE(s) __asm__("" : "=b"(s) : "0"(&st_mem))
#else
#define BASE(s) ((s) = &st_mem)
#endif

static void __attribute__((noinline)) record(state_t *s)
{
    uint8_t n = s->n, len = s->rec[0], sum = 0;
    if (n < 5 || len != n - 5)
        return;
    for (uint8_t i = 0; i < n; i++)
        sum += s->rec[i];
    if (sum)
        return;
    uint16_t addr = ((uint16_t)s->rec[1] << 8) | s->rec[2];
    uint8_t type = s->rec[3];
    uint8_t *d = s->rec + 4;

    if (type == T_START && len == 8) {
        uint8_t id = my_id();         /* IDs 0-63; 255 = unassigned is never a target */
        if (id >= 64 || !((d[id >> 3] >> (id & 7)) & 1))
            return;
        s->session = 1;
        s->cur_page = 0xFF;
        for (uint8_t i = 0; i < NPAGES; i++)
            s->done[i] = 0;
        if (flash_get(APP_START) != 0xFF) {   /* already erased: spare the flash */
            buf_put(APP_START, 0xFF); /* latch the page address */
            nvm(CMD_ERASE);           /* no valid app from here on */
        }                             /* (recovery mode repeats START ~20x/s) */
        return;
    }
    if (!s->session)
        return;

    if (type == T_DATA && len == 16 && !(addr & 15) && addr >= APP_START && addr < FLASH_END) {
        uint8_t p = (uint8_t)(addr >> 6) - (APP_START >> 6), slot = (uint8_t)addr >> 4 & 3;
        if (s->done[p])
            return;
        if (p != s->cur_page) {       /* a different page: start over */
            s->cur_page = p;
            s->cur_mask = 0;
            nvm(CMD_BUFCLR);
        }
        uint8_t *dst = p ? (uint8_t *)BUF_PTR(addr) : s->page0 + slot * 16;
        for (uint8_t i = 0; i < 16; i++)
            dst[i] = d[i];
        if ((s->cur_mask |= 1 << slot) == 0x0F) {   /* whole page arrived in one go */
            if (p)
                nvm(CMD_ERASEWRITE);  /* host pauses here: the CPU stalls */
            s->done[p] = 1;
            s->cur_page = 0xFF;
        }
        return;
    }

    if (type == T_COMMIT && len == 4) {
        uint16_t size = ((uint16_t)d[0] << 8) | d[1];
        uint16_t want = ((uint16_t)d[2] << 8) | d[3], crc = 0;
        if (!size || size > FLASH_END - APP_START || (size & (PAGE - 1)))
            return;
        uint8_t pages = size / PAGE;
        for (uint8_t p = 0; p < pages; p++)
            if (!s->done[p])
                return;               /* gaps: wait for another pass */
        for (uint8_t i = 0; i < PAGE; i++)
            crc = _crc_xmodem_update(crc, s->page0[i]);
        for (uint16_t a = APP_START + PAGE; a < APP_START + size; a++)
            crc = _crc_xmodem_update(crc, flash_get(a));
        if (crc != want)
            return;
        nvm(CMD_BUFCLR);
        for (uint8_t i = 0; i < PAGE; i++)
            buf_put(APP_START + i, s->page0[i]);
        nvm(CMD_ERASEWRITE);          /* app valid again */
        reboot();                     /* clean start; the short window then runs it */
    }
}

STATIC void __attribute__((noinline)) on_char(state_t *s, uint8_t c)
{
    if (c == ':') {
        s->n = 0;
        s->nib = 0x10;
        return;
    }
    if (s->n == 0xFF)
        return;
    if (c == '\r' || c == '\n') {
        record(s);
        s->n = 0xFF;
        return;
    }
    uint8_t v;
    if (c >= '0' && c <= '9')
        v = c - '0';
    else if (c >= 'A' && c <= 'F')
        v = c - 'A' + 10;
    else {
        s->n = 0xFF;                  /* garbage: drop the record */
        return;
    }
    if (s->nib == 0x10) {
        s->nib = v;
        return;
    }
    if (s->n >= REC_MAX) {
        s->n = 0xFF;
        return;
    }
    s->rec[s->n++] = (s->nib << 4) | v;
    s->nib = 0x10;
}

/* ------------------------------------------------------------------------ */
/* startup, entry decision and bit-banged receive                           */
/* ------------------------------------------------------------------------ */
#ifndef HOST_TEST

int main(void) __attribute__((OS_main, section(".init9"), used));

int main(void)
{
    __asm__ __volatile__("clr __zero_reg__");

    uint8_t rf = RSTCTRL.RSTFR;
    if (!rf)                          /* jumped here without a reset: make it one */
        reboot();
    RSTCTRL.RSTFR = rf;
    GPIOR0 = rf;                      /* the app can still see the reset cause */

    volatile uint16_t *magic = (volatile uint16_t *)MAGIC_ADDR;
    uint8_t asked = (rf & RSTCTRL_SWRF_bm) && *magic == MAGIC;
    *magic = 0;

    /* never drive the bus, never power a coil */
    PORTA.DIRSET = PIN6_bm;
    PORTA.OUTCLR = PIN6_bm;
    PORTB.DIRSET = 0x0F;
    PORTB.OUTCLR = 0x0F;

    /* 10 MHz: 20 MHz oscillator (OSCCFG, set at install) / 2 */
    _PROTECTED_WRITE(CLKCTRL.MCLKCTRLB, CLKCTRL_PDIV_2X_gc | CLKCTRL_PEN_bm);
    /* TCA0 free-running at 10 MHz; one overflow = 6.55 ms */
    TCA0.SINGLE.CTRLA = TCA_SINGLE_ENABLE_bm;
    #define BIT 1042                                         /* 10 MHz / 9600 */
    uint16_t ticks = asked ? 4600 : 46;                      /* ~30 s / ~300 ms */
    uint8_t app = *(const volatile uint8_t *)(MAPPED_PROGMEM_START + APP_START) != 0xFF;
    state_t *s;
    BASE(s);
    s->n = 0xFF;
    s->session = 0;

    for (;;) {
        /* wait for a start bit; count the window down while idle */
        while (PORTA.IN & PIN7_bm) {
            if (TCA0.SINGLE.INTFLAGS & TCA_SINGLE_OVF_bm) {
                TCA0.SINGLE.INTFLAGS = TCA_SINGLE_OVF_bm;
                if (app && !s->session && --ticks == 0) {
                    TCA0.SINGLE.CTRLA = 0;
                    TCA0.SINGLE.CTRLESET = TCA_SINGLE_CMD_RESET_gc;
                    __asm__ __volatile__("jmp %0" :: "i"(APP_START));
                }
            }
        }
        uint16_t t = TCA0.SINGLE.CNT + BIT + BIT / 2;   /* middle of data bit 0 */
        uint8_t c = 0;
        for (uint8_t i = 0; i < 8; i++) {
            while ((int16_t)(TCA0.SINGLE.CNT - t) < 0)
                ;
            c >>= 1;
            if (PORTA.IN & PIN7_bm)
                c |= 0x80;
            t += BIT;
        }
        while ((int16_t)(TCA0.SINGLE.CNT - t) < 0)      /* middle of the stop bit */
            ;
        on_char(s, c);
    }
}
#endif
