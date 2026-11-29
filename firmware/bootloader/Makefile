# flapboot: RS-485 bootloader for the ATtiny1616 driver board.
# See docs/rs485-bootloader-design.md.
#
#   make                 build flapboot.hex, check it fits the 1.5 KB boot section
#   make test            host test: real bootloader code vs tools/flapcal/flash.py
#   make app             build firmware v8 for 0x0600 @ 10 MHz -> build/app.hex
#   make merged          bootloader + app in one hex (for the jig)
#   make install PORT=/dev/cu.usbserial-XXXX ID=<module id>
#                        ONE-TIME per board, on the jig (SerialUPDI):
#                        fuses (BOD 2.6 V, EEPROM kept, 20 MHz osc, 1.5 KB boot)
#                        + bootloader + app. After that, update over the bus.
#
# Uses the avr-gcc and python that ship with DxCore/megaTinyCore.

A15     ?= $(HOME)/Library/Arduino15/packages
GCCDIR  ?= $(A15)/DxCore/tools/avr-gcc/7.3.0-atmel3.6.1-azduino7b1/bin
MTC     ?= $(A15)/megaTinyCore/hardware/megaavr/2.6.11
UPDIPY  ?= $(A15)/megaTinyCore/tools/python3/3.7.2-post1/python3
CC      = $(GCCDIR)/avr-gcc
OBJCOPY = $(GCCDIR)/avr-objcopy
SIZE    = $(GCCDIR)/avr-size
OBJDUMP = $(GCCDIR)/avr-objdump
MCU     = attiny1616
BOOT_SIZE = 1536
APP_START = 0x600
SKETCH  = ../splitflapfirmwarev8
FQBN    = megaTinyCore:megaavr:atxy6o:chip=1616,clocko=10internal
UPDIBAUD ?= 57600     # 230400 fails with the FT232R + breadboard SerialUPDI

# Fuses (ATtiny1616 datasheet, fuse summary):
#   0 WDTCFG  0x00  watchdog off
#   1 BODCFG  0x45  BOD 2.6 V (bits 7:5 = 010), enabled active + sleep (bits 3:0 = 0101)
#                   NOT 4.2 V: the chip runs on 3.3 V and would stay in reset
#   2 OSCCFG  0x02  20 MHz oscillator (app divides to 10 MHz, bootloader runs at /6)
#   5 SYSCFG0 0xC5  CRC off, RESET pin = UPDI (never GPIO: locks UPDI out), EESAVE = 1
#   6 SYSCFG1 0x04  start-up time 8 ms (megaTinyCore default)
#   7 APPEND  0x00  no APPDATA section
#   8 BOOTEND 0x06  boot section 0x0000-0x05FF
FUSES   = 0:0x00 1:0x45 2:0x02 5:0xC5 6:0x04 7:0x00 8:0x06

CFLAGS  = -mmcu=$(MCU) -Os -Wall -Wextra -std=gnu11 -fno-split-wide-types -mrelax \
          -ffunction-sections -fdata-sections
LDFLAGS = -nostartfiles -nostdlib -Wl,--section-start=.text=0 -Wl,--gc-sections -Wl,--relax

all: flapboot.hex size

flapboot.elf: flapboot.c
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $<

flapboot.hex: flapboot.elf
	$(OBJCOPY) -j .text -j .data -O ihex $< $@
	$(OBJDUMP) -d $< > flapboot.lst

size: flapboot.elf
	@$(SIZE) $<
	@sz=$$($(SIZE) -A $< | awk '/^\.text|^\.data/ {s+=$$2} END {print s}'); \
	 echo "flash used: $$sz / $(BOOT_SIZE) bytes"; \
	 test $$sz -le $(BOOT_SIZE) || { echo "too big for BOOTEND=0x06"; exit 1; }
	@# nothing may run before main: it reads the app's magic word at RAMSTART
	@# first (a libgcc .bss clear here once wiped it)
	@grep -q '^00000000 <main>:' flapboot.lst || { echo "main is not at 0x0000"; exit 1; }

test:
	cc -O1 -Wall -Wextra -DHOST_TEST -o test/host_test test/host_test.c
	cd ../.. && .venv/bin/python -m tools.flapcal.flash_test

# app.hex has no ID (255): for bus updates, where the EEPROM keeps the ID.
# app-id<N>.hex carries ID N for a board whose EEPROM is blank.
APPTAG  = $(if $(ID),-id$(ID),)
APPDEF  = $(if $(ID),--build-property "compiler.cpp.extra_flags=-DMODULE_ID=$(ID)",)

app:
	arduino-cli compile --fqbn "$(FQBN)" \
	  --build-property "build.text_section_start=.text=$(APP_START)" $(APPDEF) \
	  --output-dir build/app$(APPTAG)-out $(SKETCH)
	mkdir -p build && cp build/app$(APPTAG)-out/splitflapfirmwarev8.ino.hex build/app$(APPTAG).hex
	@echo "app: build/app$(APPTAG).hex"

merged: flapboot.hex size app
	@# bootloader records without its EOF, then the app (with EOF)
	grep -v '^:00000001FF' flapboot.hex > build/merged$(APPTAG).hex
	cat build/app$(APPTAG).hex >> build/merged$(APPTAG).hex
	@echo "merged: build/merged$(APPTAG).hex"

checkid:
	@test -n "$(PORT)" || { echo "usage: make install PORT=/dev/cu.usbserial-XXXX ID=<0-63>"; exit 1; }
	@echo "$(ID)" | grep -Eq '^([0-9]|[1-5][0-9]|6[0-3])$$' || { echo "ID must be 0-63 (got '$(ID)')"; exit 1; }

install: checkid merged
	$(UPDIPY) -u $(MTC)/tools/prog.py -t uart -u $(PORT) -b $(UPDIBAUD) -d $(MCU) \
	  --fuses $(FUSES) -f build/merged$(APPTAG).hex -a write

clean:
	rm -rf flapboot.elf flapboot.hex flapboot.lst test/host_test build

.PHONY: all size test app merged checkid install clean
