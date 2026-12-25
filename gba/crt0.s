/* Minimal GBA startup: set stack, copy .iwram/.data, clear .bss, call main.
 * The .iwram/.data load image sits right after the variable-size video payload,
 * so its ROM source address is computed from the payload header lengths. */
    .section .text.startup,"ax",%progbits
    .arm
    .global _start
_start:
    ldr     sp, =0x03007F00
    ldr     r4, =__payload_header
    ldr     r3, [r4, #8]        /* audio_bytes */
    add     r0, r4, #16         /* __audio_start */
    add     r0, r0, r3
    add     r0, r0, #3
    bic     r0, r0, #3
    ldr     r1, [r4, #12]       /* video_bytes */
    add     r0, r0, r1
    add     r0, r0, #3
    bic     r0, r0, #3          /* load address of .iwram image */
    ldr     r1, =__iwram_start
    ldr     r2, =__iwram_end
    b       2f
1:
    ldr     r3, [r0], #4
    str     r3, [r1], #4
2:
    cmp     r1, r2
    blo     1b
    /* r0 now points at the .data load image (immediately after .iwram). */
    ldr     r1, =__data_start
    ldr     r2, =__data_end
    b       4f
3:
    ldr     r3, [r0], #4
    str     r3, [r1], #4
4:
    cmp     r1, r2
    blo     3b
    ldr     r0, =__bss_start
    ldr     r1, =__bss_end
    mov     r2, #0
5:
    cmp     r0, r1
    strlo   r2, [r0], #4
    blo     5b
    ldr     pc, =main
6:
    b       6b
    .ltorg
