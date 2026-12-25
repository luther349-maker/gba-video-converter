ENTRY(_start)

MEMORY
{
    ROM   (rx)  : ORIGIN = 0x08000000, LENGTH = 32M
    IWRAM (rwx) : ORIGIN = 0x03000000, LENGTH = 0x7E00
}

SECTIONS
{
    .text : {
        KEEP(*(.gbaheader))
        *(.text.startup*)
        *(.text*)
        *(.rodata*)
        *(.glue_7)
        *(.glue_7t)
        . = ALIGN(4);
    } > ROM

    .iwram : {
        . = ALIGN(4);
        __iwram_start = .;
        *(.iwram*)
        . = ALIGN(4);
        __iwram_end = .;
    } > IWRAM AT > ROM

    .data : {
        . = ALIGN(4);
        __data_start = .;
        *(.data*)
        . = ALIGN(4);
        __data_end = .;
    } > IWRAM AT > ROM

    __iwram_load = LOADADDR(.iwram);
    __data_load = LOADADDR(.data);

    .bss (NOLOAD) : {
        . = ALIGN(4);
        __bss_start = .;
        *(.bss*)
        *(COMMON)
        . = ALIGN(4);
        __bss_end = .;
    } > IWRAM

    /DISCARD/ : {
        *(.comment)
        *(.note*)
        *(.ARM.attributes)
        *(.ARM.exidx*)
        *(.eh_frame*)
    }
}
