/*
 * GVX1 video stream decoder for the Game Boy Advance.
 *
 * Canvas: native 240x160, 256 colours, 30x20 tiles of 8x8 pixels.
 * Display: Mode 0, BG2 regular 8bpp, 1:1 native 240x160 output.
 * Audio:   GSM 06.10 full-rate at 18,157.16 Hz (GSM Player GBA scheme),
 *          decoded to signed 8-bit with 2:1 interpolation at 36,314.32 Hz.
 *          Timer 0 output rate 16,777,216 / 462 Hz, DMA1 -> FIFO A.
 *
 * The visible BG tile data at 0x06000000 is the previous reconstructed frame.
 * Each new frame is decoded into a staging area elsewhere in VRAM, reading
 * reference pixels from the still-unchanged visible tiles, and is copied over
 * the visible tiles during the next VBlank.  Keeping the reference in VRAM
 * avoids the slow 16-bit EWRAM bus and eliminates a full-frame copy.
 */
#include "gba.h"
#include "gsm.h"
#include "private.h"
#include "boot.h"

extern const u8 __payload_header[];

#define W 240
#define H 160
#define TILE_W 8
#define TILE_H 8
#define COLS 30
#define ROWS 20
#define NTILES (COLS * ROWS)
#define FRAME_BYTES (W * H)
#define MASK_BYTES ((NTILES + 7) / 8)
#define GSM_FRAME_BYTES 33
#define GSM_SAMPLES 160
#define AUDIO_IN_PER_DISPLAY 304
#define AUDIO_OUT_PER_DISPLAY 608
#define AUDIO_BUFS 8
#define AUDIO_PREFILL 7
#define AUDIO_MAX_FILL 7

#ifndef FRAMES_PER_VIDEO
#define FRAMES_PER_VIDEO 4
#endif

#define REC_NORMAL      0x00
#define REC_NORMAL_GLOB 0x01
#define REC_KEY         0x02
#define REC_HOLD        0x03
#define REC_END         0xFF

#define OP_COPY        0x00
#define OP_SOLID       0x01
#define OP_RAW         0x02
#define OP_COPY_GLOBAL 0x03
#define OP_INTRA2      0x04
#define OP_INTRA4      0x05
#define OP_INTRA8      0x06
#define OP_INTRA16     0x07

#define IWRAM_FN __attribute__((section(".iwram.text")))

/* Visible tile data (600 tiles = 38,400 bytes). */
#define DISPLAY ((u8 *)0x06000000)
/* Free VRAM after the 2 KB tilemap: staging copy of changed tiles. */
#define STAGE   ((u8 *)0x0600B000)

static u16 pal_buf[256] __attribute__((aligned(4)));
static u8 tile_buf[64] __attribute__((aligned(4)));

/* nib_mask[n] has 0xFF in each byte whose bit in n is set. */
static u32 nib_mask[16] = {
    0x00000000u, 0x000000FFu, 0x0000FF00u, 0x0000FFFFu,
    0x00FF0000u, 0x00FF00FFu, 0x00FFFF00u, 0x00FFFFFFu,
    0xFF000000u, 0xFF0000FFu, 0xFF00FF00u, 0xFF00FFFFu,
    0xFFFF0000u, 0xFFFF00FFu, 0xFFFFFF00u, 0xFFFFFFFFu,
};

static void wait_vblank(void)
{
    /* Leave VBlank if we are in it, then wait for the next VBlank start. */
    while (REG_VCOUNT >= 160)
        ;
    while (REG_VCOUNT < 160)
        ;
}

static void init_display(void)
{
    u32 i;
    vu16 *map;
    int y, x;

    REG_WAITCNT = 0x4317;
    REG_DISPCNT = 0;

    /* Clear all VRAM and palette entries to black. */
    for (i = 0; i < 0x18000 / 4; i++)
        ((vu32 *)0x06000000)[i] = 0;
    for (i = 0; i < 256; i++)
        PALETTE[i] = 0;

    /*
     * Regular text BG tilemap: 32x32 16-bit entries at 0x0600A000
     * (screen base block 20). Tile t= y*30+x fills the native 240x160 canvas.
     * Tile data occupies char base block 0 at 0x06000000 (38.4 KB, 600 tiles).
     */
    map = (vu16 *)0x0600A000;
    for (y = 0; y < 32; y++) {
        for (x = 0; x < 32; x++) {
            if (y < ROWS && x < COLS)
                map[y * 32 + x] = (u16)(y * COLS + x);
            else
                map[y * 32 + x] = 0;
        }
    }

    /* BG2 regular 8bpp, char base block 0, screen base block 20, 256x256. */
    REG_BG2CNT = 0x1480;

    /* Mode 0, BG2 enabled, native 240x160 with no scaling. */
    REG_DISPCNT = 0x0400;
}

static void init_audio(void)
{
    REG_TM0CNT_H = 0;
    REG_DMA1CNT_H = 0;
    REG_SOUNDCNT_L = 0;
    REG_SOUNDCNT_X = 0;

    /* DMA A: 100% volume, left+right, Timer 0, reset FIFO. */
    REG_SOUNDCNT_H = 0x0B04;
    REG_SOUNDCNT_H = 0x0304;

    /* Timer 0: 16,777,216 / (65536 - 65074) = 36,314.32 Hz output,
     * exactly two FIFO samples per 18,157.16 Hz GSM input sample. */
    REG_TM0CNT_L = 0x10000 - 462;
    REG_SOUNDCNT_X = 0x0080;
}

/* Point sound DMA1 at an IWRAM PCM buffer at the current VBlank edge. */
static IWRAM_FN void dma_play_buffer(const void *src)
{
    REG_DMA1CNT_H = 0;
    asm volatile("eor r0, r0\n\t"
                 "eor r0, r0\n\t" ::: "r0", "memory");
    REG_DMA1SAD = (u32)src;
    REG_DMA1DAD = 0x040000A0;
    REG_DMA1CNT_L = 1;
    REG_DMA1CNT_H = 0xB640; /* enable, special, 32-bit, repeat, dest fixed */
}

static s16 gsm_out[GSM_SAMPLES];
static u8 pcm_buf[AUDIO_BUFS][AUDIO_OUT_PER_DISPLAY] __attribute__((aligned(4)));
static struct gsm_state gsm_decoder;
static const u8 *gsm_cursor;
static const u8 *gsm_end;
static int gsm_out_pos;
static s16 last_sample;

static volatile u32 vblank_count;
static volatile u32 audio_underruns;
static volatile int audio_head;
static volatile int audio_tail;
static volatile int audio_active;

/*
 * VBlank ISR: hand the next pre-rendered 608-byte PCM buffer to sound DMA.
 * Main loop keeps at least one buffer ahead; see fill_audio().
 */
static IWRAM_FN void vblank_isr(void)
{
    u16 flags = REG_IF;
    REG_IF = flags;
    vblank_count = vblank_count + 1;
    if (audio_active) {
        int next = audio_head + 1;
        if (next >= AUDIO_BUFS)
            next = 0;
        if (next != audio_tail) {
            audio_head = next;
            dma_play_buffer(pcm_buf[next]);
        } else {
            audio_underruns = audio_underruns + 1;
        }
    }
}

static IWRAM_FN void render_audio_buffer(u8 *dst);

/* Render GSM audio buffers until the ring is filled to AUDIO_MAX_FILL. */
static IWRAM_FN void fill_audio(void)
{
    for (;;) {
        int head = audio_head;
        int tail = audio_tail;
        int count = tail - head;
        if (count < 0)
            count += AUDIO_BUFS;
        if (count >= AUDIO_MAX_FILL)
            break;
        render_audio_buffer(pcm_buf[tail]);
        tail++;
        if (tail >= AUDIO_BUFS)
            tail = 0;
        audio_tail = tail;
    }
}

static IWRAM_FN void gsm_begin(const u8 *start, const u8 *end)
{
    u32 *w = (u32 *)&gsm_decoder;
    u32 i;
    for (i = 0; i < sizeof(gsm_decoder) / sizeof(u32); i++)
        w[i] = 0;
    gsm_decoder.nrp = 40;
    gsm_cursor = start;
    gsm_end = end;
    gsm_out_pos = GSM_SAMPLES;
    last_sample = 0;
}

static IWRAM_FN void decode_gsm_frame(void)
{
    int i;
    if (gsm_cursor + GSM_FRAME_BYTES <= gsm_end) {
        if (gsm_decode((gsm)&gsm_decoder, gsm_cursor, gsm_out) != 0)
            for (i = 0; i < GSM_SAMPLES; i++)
                gsm_out[i] = 0;
        gsm_cursor += GSM_FRAME_BYTES;
    } else {
        for (i = 0; i < GSM_SAMPLES; i++)
            gsm_out[i] = 0;
    }
    gsm_out_pos = 0;
}

static inline IWRAM_FN s16 next_gsm_sample(void)
{
    if (gsm_out_pos >= GSM_SAMPLES)
        decode_gsm_frame();
    return gsm_out[gsm_out_pos++];
}

/* Render 304 GSM input samples as 608 interpolated 8-bit FIFO bytes. */
static IWRAM_FN void render_audio_buffer(u8 *dst)
{
    int i;
    for (i = 0; i < AUDIO_IN_PER_DISPLAY / 4; i++) {
        s16 cur;
        cur = next_gsm_sample();
        dst[0] = (u8)((last_sample + cur) >> 9);
        dst[1] = (u8)(cur >> 8);
        last_sample = cur;

        cur = next_gsm_sample();
        dst[2] = (u8)((last_sample + cur) >> 9);
        dst[3] = (u8)(cur >> 8);
        last_sample = cur;

        cur = next_gsm_sample();
        dst[4] = (u8)((last_sample + cur) >> 9);
        dst[5] = (u8)(cur >> 8);
        last_sample = cur;

        cur = next_gsm_sample();
        dst[6] = (u8)((last_sample + cur) >> 9);
        dst[7] = (u8)(cur >> 8);
        last_sample = cur;

        dst += 8;
    }
}

static IWRAM_FN void audio_start(void)
{
    /* Enable DMA1 before starting Timer 0 so the FIFO is prefilled. */
    audio_head = 0;
    audio_tail = AUDIO_PREFILL;
    audio_active = 1;
    dma_play_buffer(pcm_buf[0]);
    REG_TM0CNT_H = 0x0080;
}

static IWRAM_FN void audio_stop(void)
{
    audio_active = 0;
    REG_TM0CNT_H = 0;
    REG_DMA1CNT_H = 0;
    REG_SOUNDCNT_H = 0x0B04;  /* reset FIFO A to silence */
    REG_SOUNDCNT_H = 0x0004;  /* keep 100% volume setting, outputs disabled */
}

/* Copy one decoded 8x8 tile from the staging area to the visible tile data. */
static inline IWRAM_FN void present_tile(int t)
{
    const u32 *s = (const u32 *)(STAGE + (u32)t * 64);
    u32 *d = (u32 *)(DISPLAY + (u32)t * 64);
    int i;
    for (i = 0; i < 16; i += 4) {
        d[i + 0] = s[i + 0];
        d[i + 1] = s[i + 1];
        d[i + 2] = s[i + 2];
        d[i + 3] = s[i + 3];
    }
}

/* Copy selected tiles (all tiles for a keyframe) during VBlank. */
static IWRAM_FN void present(int kind, const u8 *mask)
{
    int t;

    if (kind == REC_KEY) {
        int i;
        for (i = 0; i < 256; i++)
            PALETTE[i] = pal_buf[i];
        for (t = 0; t < NTILES; t++)
            present_tile(t);
        return;
    }

    for (t = 0; t < NTILES; t++) {
        if (mask[t >> 3] & (1u << (t & 7)))
            present_tile(t);
    }
}

/* ---- tile decoders: each writes 64 pixels (8 rows x 8 bytes) to tile_buf ---- */

static inline IWRAM_FN void store_tile(int t)
{
    const u32 *s = (const u32 *)tile_buf;
    u32 *d = (u32 *)(STAGE + (u32)t * 64);
    int i;
    for (i = 0; i < 16; i += 4) {
        d[i + 0] = s[i + 0];
        d[i + 1] = s[i + 1];
        d[i + 2] = s[i + 2];
        d[i + 3] = s[i + 3];
    }
}

static inline IWRAM_FN void dec_solid(u8 c)
{
    u32 v = (u32)c * 0x01010101u;
    u32 *d = (u32 *)tile_buf;
    int i;
    for (i = 0; i < 16; i += 4) {
        d[i + 0] = v;
        d[i + 1] = v;
        d[i + 2] = v;
        d[i + 3] = v;
    }
}

static IWRAM_FN const u8 *dec_raw(const u8 *p)
{
    u8 *d = tile_buf;
    int i;
    for (i = 0; i < 64; i++)
        d[i] = p[i];
    return p + 64;
}

static IWRAM_FN const u8 *dec_intra2(const u8 *p)
{
    u8 c0 = p[0];
    u8 c1 = p[1];
    u32 c0w = (u32)c0 * 0x01010101u;
    u32 diff = (u32)(u8)(c0 ^ c1) * 0x01010101u;
    int y;
    p += 2;
    for (y = 0; y < 8; y++) {
        u8 bits = p[y];
        u32 *d = (u32 *)(tile_buf + y * 8);
        d[0] = c0w ^ (nib_mask[bits & 15] & diff);
        d[1] = c0w ^ (nib_mask[bits >> 4] & diff);
    }
    return p + 8;
}

static IWRAM_FN const u8 *dec_intra4(const u8 *p)
{
    u32 c0 = p[0], c1 = p[1], c2 = p[2], c3 = p[3];
    u32 *d = (u32 *)tile_buf;
    int i;
    p += 4;
    for (i = 0; i < 16; i++) {
        u32 b = p[i];
        u32 v = 0;
        switch (b & 3) {
        case 0: v = c0; break;
        case 1: v = c1; break;
        case 2: v = c2; break;
        default: v = c3; break;
        }
        switch ((b >> 2) & 3) {
        case 0: v |= c0 << 8; break;
        case 1: v |= c1 << 8; break;
        case 2: v |= c2 << 8; break;
        default: v |= c3 << 8; break;
        }
        switch ((b >> 4) & 3) {
        case 0: v |= c0 << 16; break;
        case 1: v |= c1 << 16; break;
        case 2: v |= c2 << 16; break;
        default: v |= c3 << 16; break;
        }
        switch (b >> 6) {
        case 0: v |= c0 << 24; break;
        case 1: v |= c1 << 24; break;
        case 2: v |= c2 << 24; break;
        default: v |= c3 << 24; break;
        }
        d[i] = v;
    }
    return p + 16;
}

static IWRAM_FN const u8 *dec_intra8(const u8 *p)
{
    u8 c[8];
    u8 *d = tile_buf;
    int i, g;
    for (i = 0; i < 8; i++)
        c[i] = p[i];
    p += 8;
    for (g = 0; g < 8; g++) {
        u32 w = (u32)p[0] | ((u32)p[1] << 8) | ((u32)p[2] << 16);
        p += 3;
        d[0] = c[w & 7]; w >>= 3;
        d[1] = c[w & 7]; w >>= 3;
        d[2] = c[w & 7]; w >>= 3;
        d[3] = c[w & 7]; w >>= 3;
        d[4] = c[w & 7]; w >>= 3;
        d[5] = c[w & 7]; w >>= 3;
        d[6] = c[w & 7]; w >>= 3;
        d[7] = c[w & 7];
        d += 8;
    }
    return p;
}

static IWRAM_FN const u8 *dec_intra16(const u8 *p)
{
    u8 c[16];
    u32 *d = (u32 *)tile_buf;
    int i;
    for (i = 0; i < 16; i++)
        c[i] = p[i];
    p += 16;
    for (i = 0; i < 16; i++) {
        u32 b0 = p[0], b1 = p[1];
        p += 2;
        d[i] = (u32)c[b0 & 15]
             | ((u32)c[b0 >> 4] << 8)
             | ((u32)c[b1 & 15] << 16)
             | ((u32)c[b1 >> 4] << 24);
    }
    return p;
}

/*
 * Copy an 8x8 region at pixel (sx,sy) from the previous frame (the visible
 * tile data) into tile_buf. The encoder guarantees the whole source rect is
 * inside the 240x160 screen.
 */
static IWRAM_FN void dec_copy(int t, int dx, int dy)
{
    int tx = t % COLS;
    int ty = t / COLS;
    int sx = tx * 8 + dx;
    int sy = ty * 8 + dy;
    int y;

    for (y = 0; y < 8; y++) {
        int yy = sy + y;
        int tile_y = yy >> 3;
        int srow = yy & 7;
        int tile_x = sx >> 3;
        int xoff = sx & 7;
        const u8 *base = DISPLAY + ((tile_y * COLS + tile_x) << 6) + (srow << 3);
        u8 *d = tile_buf + (y << 3);
        if (xoff == 0) {
            const u16 *s = (const u16 *)base;
            u16 *o = (u16 *)d;
            o[0] = s[0];
            o[1] = s[1];
            o[2] = s[2];
            o[3] = s[3];
        } else {
            const u8 *next = base + 64;
            int first = 8 - xoff;
            int i;
            for (i = 0; i < first; i++)
                d[i] = base[xoff + i];
            for (; i < 8; i++)
                d[i] = next[i - first];
        }
    }
}

/*
 * Decode one record. Returns the updated stream pointer, sets *kind_out and
 * for normal frames *mask_out points at the 75-byte tile mask in ROM.
 */
static IWRAM_FN const u8 *decode_record(const u8 *p, int *kind_out,
                                        const u8 **mask_out)
{
    u8 kind = *p++;
    *mask_out = 0;

    if (kind == REC_END) {
        *kind_out = REC_END;
        return p;
    }
    if (kind == REC_HOLD) {
        *kind_out = REC_HOLD;
        return p;
    }

    if (kind == REC_KEY) {
        int i, t;
        for (i = 0; i < 256; i++) {
            pal_buf[i] = (u16)(p[0] | ((u16)p[1] << 8));
            p += 2;
        }
        for (t = 0; t < NTILES; t++) {
            u8 op = *p++;
            switch (op) {
            case OP_SOLID:
                dec_solid(*p++);
                break;
            case OP_RAW:
                p = dec_raw(p);
                break;
            case OP_INTRA2:
                p = dec_intra2(p);
                break;
            case OP_INTRA4:
                p = dec_intra4(p);
                break;
            case OP_INTRA8:
                p = dec_intra8(p);
                break;
            case OP_INTRA16:
                p = dec_intra16(p);
                break;
            default:
                *kind_out = REC_END;
                return p;
            }
            store_tile(t);
        }
        *kind_out = REC_KEY;
        return p;
    }

    if (kind == REC_NORMAL || kind == REC_NORMAL_GLOB) {
        int gdx = 0, gdy = 0;
        int t;
        const u8 *mask;

        if (kind == REC_NORMAL_GLOB) {
            gdx = (s8)p[0];
            gdy = (s8)p[1];
            p += 2;
        }
        mask = p;
        p += MASK_BYTES;
        *mask_out = mask;

        for (t = 0; t < NTILES; t++) {
            u8 op;
            if (!(mask[t >> 3] & (1u << (t & 7))))
                continue;
            op = *p++;
            switch (op) {
            case OP_COPY: {
                int dx = (s8)p[0];
                int dy = (s8)p[1];
                p += 2;
                dec_copy(t, dx, dy);
                break;
            }
            case OP_COPY_GLOBAL:
                dec_copy(t, gdx, gdy);
                break;
            case OP_SOLID:
                dec_solid(*p++);
                break;
            case OP_RAW:
                p = dec_raw(p);
                break;
            case OP_INTRA2:
                p = dec_intra2(p);
                break;
            case OP_INTRA4:
                p = dec_intra4(p);
                break;
            case OP_INTRA8:
                p = dec_intra8(p);
                break;
            case OP_INTRA16:
                p = dec_intra16(p);
                break;
            default:
                *kind_out = REC_END;
                return p;
            }
            store_tile(t);
        }
        *kind_out = kind;
        return p;
    }

    *kind_out = REC_END;
    return p;
}

static IWRAM_FN u32 read_le32(const u8 *p)
{
    return (u32)p[0] | ((u32)p[1] << 8) | ((u32)p[2] << 16) | ((u32)p[3] << 24);
}

IWRAM_FN int main(void)
{
    const u8 *hdr = __payload_header;
    const u8 *audio_start_ptr = hdr + 20;
    u32 audio_len = read_le32(hdr + 8);
    u32 video_len = read_le32(hdr + 12);
    u32 flags = read_le32(hdr + 16);
    const u8 *audio_end_ptr = audio_start_ptr + audio_len;
    const u8 *stream = (const u8 *)(((u32)audio_end_ptr + 3u) & ~3u);
    int has_audio = audio_len != 0;
    u32 next_present;
    int kind;
    const u8 *mask = 0;
    int i;

    (void)video_len;
    if (flags & 1u)
        boot_animation();
    init_display();
    init_audio();

    /* Decode frame 0 before the first VBlank. */
    stream = decode_record(stream, &kind, &mask);
    if (kind == REC_END || kind == REC_HOLD)
        for (;;)
            ;

    if (has_audio) {
        gsm_begin(audio_start_ptr, audio_end_ptr);
        for (i = 0; i < AUDIO_PREFILL; i++)
            render_audio_buffer(pcm_buf[i]);
    }

    wait_vblank();

    /* Start audio first so Timer 0 is phase-locked to this VBlank. */
    if (has_audio)
        audio_start();
    present(kind, mask);

    /* Arm VBlank IRQ after VBlank 0; count then measures future VBlanks. */
    if (has_audio) {
        REG_IME = 0;
        REG_DISPSTAT = (u16)((REG_DISPSTAT & 0xFFF8) | 0x0008); /* VBlank IRQ */
        *(vu32 *)0x03007FFC = (u32)vblank_isr;
        REG_IF = 0xFFFF;
        REG_IE = 1;
        vblank_count = 0;
        audio_underruns = 0;
        REG_IME = 1;
    }

    next_present = FRAMES_PER_VIDEO;

    for (;;) {
        stream = decode_record(stream, &kind, &mask);
        if (kind == REC_END) {
            if (has_audio)
                fill_audio();
            while (vblank_count < next_present)
                ;
            if (has_audio)
                audio_stop();
            for (;;)
                ;
        }

        if (has_audio) {
            u32 vc;
            fill_audio();
            vc = vblank_count;
            while (vblank_count < next_present) {
                fill_audio();
                if (vblank_count != vc) {
                    vc = vblank_count;
                    continue;
                }
                while (vblank_count == vc && vblank_count < next_present)
                    ;
                vc = vblank_count;
            }
        } else {
            while (vblank_count < next_present)
                ;
        }

        if (kind != REC_HOLD)
            present(kind, mask);
        next_present += FRAMES_PER_VIDEO;
    }
}
