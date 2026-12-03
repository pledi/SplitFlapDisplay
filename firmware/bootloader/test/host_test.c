/* Runs flapboot's protocol code on the PC.
 *   host_test <module id> <flash in> <flash out>  < bus stream
 * flash files are 16 KB images. In the stream, byte 0x00 means "the host
 * paused here". After a flash write the CPU stalls: the next STALL_CHARS
 * characters are lost unless a pause comes first - like the real chip
 * with a bit-banged receiver. After a record is processed (at the end of
 * its line) the next AFTER_REC characters are lost or garbled, a
 * pessimistic model of the receiver missing start bits while busy.
 * Prints "rebooted=<0|1> session=<0|1>". */
#include <stdio.h>
#include <stdlib.h>
#include "../flapboot.c"

#define STALL_CHARS 5          /* ~4 ms page write at ~1 ms per char */
#define AFTER_REC   3          /* chars lost/garbled after processing a record */

uint8_t flash[0x4000], pagebuf[64], eeprom_id;
uint16_t latch;
int rebooted, stall, erases;

int main(int argc, char **argv)
{
    if (argc != 4)
        return 2;
    eeprom_id = (uint8_t)atoi(argv[1]);
    FILE *f = fopen(argv[2], "rb");
    if (!f || fread(flash, 1, sizeof flash, f) != sizeof flash)
        return 3;
    fclose(f);
    memset(pagebuf, 0xFF, sizeof pagebuf);

    state_t *s = &st_mem;
    s->n = 0xFF;
    s->session = 0;
    int c, lost = 0, busy = 0;
    while (!rebooted && (c = getchar()) != EOF) {
        if (c == 0) {          /* host pause: a pending write finishes, receiver idle */
            stall = 0;
            lost = 0;
            busy = 0;
            continue;
        }
        if (stall) {
            if (busy)
                busy--;
            if (++lost <= STALL_CHARS)
                continue;      /* CPU halted: character lost */
            stall = 0;
            lost = 0;
        }
        if (busy) {            /* missed start bit: lost, or misframed into garbage */
            if (busy-- % 2)
                on_char(s, 0x5A);
            continue;
        }
        uint8_t was = s->n;
        on_char(s, (uint8_t)c);
        if (was != 0xFF && s->n == 0xFF)
            busy = AFTER_REC;  /* line ended (or was dropped): record processed */
    }
    f = fopen(argv[3], "wb");
    fwrite(flash, 1, sizeof flash, f);
    fclose(f);
    printf("rebooted=%d session=%d erases=%d\n", rebooted, s->session, erases);
    return 0;
}
