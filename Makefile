# GBA firmware build for the GVX1 video player.
#
# Normally invoked by encoder/encode.py, which generates build/header.s,
# build/audio.bin and build/video.bin first.

CROSS ?= arm-none-eabi-
CC    := $(CROSS)gcc
OBJCOPY := $(CROSS)objcopy
FRAMES_PER_VIDEO ?= 5

CFLAGS  := -mcpu=arm7tdmi -marm -O2 -ffreestanding -fno-builtin -fno-strict-aliasing \
           -fno-pic -fno-pie -fno-asynchronous-unwind-tables -fno-unwind-tables \
           -Wall -Wextra -Wno-unused-parameter -Igba/gsm \
           -DFRAMES_PER_VIDEO=$(FRAMES_PER_VIDEO)
ASFLAGS := -mcpu=arm7tdmi -marm
LDFLAGS := -T gba/linker.ld -nostdlib -Wl,-Map=build/gba.map

BUILD := build
OBJS  := $(BUILD)/header.o $(BUILD)/crt0.o $(BUILD)/main.o $(BUILD)/boot.o $(BUILD)/gsmcode.o $(BUILD)/data.o

.PHONY: all clean

all: $(BUILD)/gba.raw.gba

$(BUILD):
	mkdir -p $(BUILD)

$(BUILD)/header.o: $(BUILD)/header.s | $(BUILD)
	$(CC) $(ASFLAGS) -c $< -o $@

$(BUILD)/crt0.o: gba/crt0.s | $(BUILD)
	$(CC) $(ASFLAGS) -c $< -o $@

$(BUILD)/data.o: gba/data.s $(BUILD)/payload_header.bin $(BUILD)/audio.bin $(BUILD)/video.bin | $(BUILD)
	$(CC) $(ASFLAGS) -c $< -o $@

$(BUILD)/main.o: gba/main.c gba/gba.h gba/boot.h | $(BUILD)
	$(CC) $(CFLAGS) -c $< -o $@

$(BUILD)/boot.o: gba/boot.c gba/boot.h gba/boot_font.h gba/gba.h | $(BUILD)
	$(CC) $(CFLAGS) -c $< -o $@

$(BUILD)/gsmcode.o: gba/gsm/gsmcode.c gba/gsm/gsm.h gba/gsm/private.h | $(BUILD)
	$(CC) $(CFLAGS) -DNDEBUG -DSASR -c $< -o $@

$(BUILD)/gba.elf: $(OBJS) gba/linker.ld
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $(OBJS) -lgcc

$(BUILD)/gba.raw.gba: $(BUILD)/gba.elf
	$(OBJCOPY) -O binary $< $@

clean:
	rm -f $(BUILD)/*.o $(BUILD)/gba.elf $(BUILD)/gba.raw.gba $(BUILD)/gba.map
