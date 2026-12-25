/*
 * GVX1 / VIDEO boot animation.
 *
 * Original wordmark and pixel font, animated in the spirit of the classic
 * GBA BIOS: white backdrop, rainbow letters that fly in and settle to blue,
 * a static magenta VIDEO caption that fades in at the bottom, a soft pink
 * shimmer that sweeps across the settled letters, then a fade to white.
 * The boot runs for 244 display frames (~4.1 s) and plays an original
 * two-phase PSG startup chime.
 */
#include "gba.h"
#include "boot.h"
#include "boot_font.h"

#define OAM_W(off) (*(vu16 *)(0x07000000u + (off)))

#define BIG_FINAL_X0 54
#define BIG_FINAL_DX 46
#define BIG_FINAL_Y  60
#define BIG_BOX_HALF 64
#define BIG_SIZE_64  0xC000
#define BIG_ATTR0    (0x0100 | 0x0200) /* affine + double-size, square */
#define BIG_TILE_COUNT 64

#define SMALL_CENTER_X0 78
#define SMALL_CENTER_DX 22
#define SMALL_CENTER_Y  118
#define SMALL_TILE_BASE 256
#define SMALL_TILE_COUNT 16
#define SMALL_PAL_BANK  4
#define SMALL_ATTR0_Y   (SMALL_CENTER_Y - 16)
#define SMALL_ATTR1     0x8000         /* 32x32, normal */

#define VIDEO_TILES 5

#define BOOT_MAIN_FRAMES 211
#define BOOT_FADE_FRAMES 33

#define COL_WHITE   0x7FFF
#define COL_BLUE    0x7C00
#define COL_MAGENTA 0x7C1F

static const u8 big_delay[4] = { 8, 17, 26, 35 };

static const u16 rainbow[8] = {
    0x001F, /* red     */
    0x017D, /* orange  */
    0x039F, /* yellow  */
    0x22C7, /* green   */
    0x774F, /* cyan    */
    0x7C00, /* blue    */
    0x6D38, /* purple  */
    0x7C1F  /* magenta */
};

static void boot_wait_vblank(void)
{
    while (REG_VCOUNT >= 160)
        ;
    while (REG_VCOUNT < 160)
        ;
}

static u16 mix555(u16 a, u16 b, u32 t)
{
    u32 ar = a & 31, ag = (a >> 5) & 31, ab = (a >> 10) & 31;
    u32 br = b & 31, bg = (b >> 5) & 31, bb = (b >> 10) & 31;
    u32 r = (ar * (16 - t) + br * t + 8) >> 4;
    u32 g = (ag * (16 - t) + bg * t + 8) >> 4;
    u32 bl = (ab * (16 - t) + bb * t + 8) >> 4;
    return (u16)(r | (g << 5) | (bl << 10));
}

static void load_tiles(void)
{
    u32 *dst = (u32 *)0x06010000;
    int i, w;
    for (i = 0; i < 4; i++) {
        const u32 *src = boot_big_glyphs[i];
        for (w = 0; w < BIG_TILE_COUNT * 8; w++)
            dst[w] = src[w];
        dst += BIG_TILE_COUNT * 8;
    }
    for (i = 0; i < VIDEO_TILES; i++) {
        const u32 *src = boot_small_glyphs[i];
        for (w = 0; w < SMALL_TILE_COUNT * 8; w++)
            dst[w] = src[w];
        dst += SMALL_TILE_COUNT * 8;
    }
}

static void clear_palettes(void)
{
    int i;
    for (i = 0; i < 512; i++)
        ((vu16 *)0x05000000)[i] = 0;
    ((vu16 *)0x05000000)[0] = COL_WHITE; /* backdrop stays white */
}

static void clear_oam(void)
{
    int i;
    for (i = 0; i < 128; i++) {
        OAM_W(i * 8 + 0) = 0x0200;
        OAM_W(i * 8 + 2) = 0;
        OAM_W(i * 8 + 4) = 0;
        OAM_W(i * 8 + 6) = 0;
    }
}

static void init_video(void)
{
    REG_DISPCNT = 0x0080; /* forced blank (white backdrop) */
    REG_BLDCNT = 0;
    REG_BLDALPHA = 0;
    REG_BLDY = 0;
    clear_palettes();
    clear_oam();
    load_tiles();

    ((vu16 *)0x05000200)[SMALL_PAL_BANK * 16 + 1] = COL_MAGENTA;
}

static void show_small_sprites(void)
{
    int i;
    /* Small VIDEO sprites are fixed and use the first OAM entries so they
     * draw in front of the flying big letters, like the classic caption.
     * Alpha is controlled by BLDCNT. */
    for (i = 0; i < VIDEO_TILES; i++) {
        u32 obj = (u32)i;
        int cx = SMALL_CENTER_X0 + SMALL_CENTER_DX * i;
        int sx = cx - 16;
        u16 tile = (u16)(SMALL_TILE_BASE + i * SMALL_TILE_COUNT);
        OAM_W(obj * 8 + 0) = (u16)SMALL_ATTR0_Y;
        OAM_W(obj * 8 + 2) = (u16)(SMALL_ATTR1 | (u32)(sx & 0x1FF));
        OAM_W(obj * 8 + 4) = (u16)(tile | (SMALL_PAL_BANK << 12));
    }
}

static u16 glint_color(u16 c, int glyph, int band, int f)
{
    /* Soft pink/white sheen sweeping left to right across the word. */
    int slot, center, d, w;
    if (f < 108 || f >= 204)
        return c;
    slot = glyph * 8 + band;               /* 0..31 across the word */
    center = ((f - 108) * 38) / 96 - 3;    /* -3..35 */
    d = slot - center;
    if (d < 0)
        d = -d;
    if (d >= 9)
        return c;
    w = ((9 - d) * 16) / 9;                 /* 1..16 triangular */
    w = (w * w) >> 4;                       /* soft peak */
    if (w <= 8)
        return mix555(c, COL_MAGENTA, (u32)w);
    return mix555(COL_MAGENTA, COL_WHITE, (u32)(w - 8));
}

static void update_palette(int f)
{
    int i, b;
    for (i = 0; i < 4; i++) {
        vu16 *pal = OBJ_PALETTE + i * 16;
        int start = (int)big_delay[i] + 16;
        int age = f - start;
        u16 c;
        if (f >= 100) {
            c = COL_BLUE;
        } else {
            if (age < 8)
                c = rainbow[7];             /* pale magenta entrance */
            else
                c = rainbow[(8 + ((age - 8) >> 3)) & 7];
            if (f >= 84)
                c = mix555(c, COL_BLUE, (u32)(f - 84));
        }
        if (age >= 0 && age < 6)
            c = mix555(c, COL_WHITE, (u32)(12 - age * 2));
        pal[0] = 0;
        for (b = 0; b < 8; b++)
            pal[b + 1] = glint_color(c, i, b, f);
        for (b = 9; b < 16; b++)
            pal[b] = 0;
    }
    {
        vu16 *pal = OBJ_PALETTE + SMALL_PAL_BANK * 16;
        pal[0] = 0;
        pal[1] = COL_MAGENTA;
        for (b = 2; b < 16; b++)
            pal[b] = 0;
    }
}

static void set_big_matrix(int mat, u16 val)
{
    u32 base = 32u * (u32)mat;
    OAM_W(base + 6) = val;   /* a */
    OAM_W(base + 14) = 0;    /* b */
    OAM_W(base + 22) = 0;    /* c */
    OAM_W(base + 30) = val;  /* d */
}

static void update_big_sprites(int f)
{
    int i;
    for (i = 0; i < 4; i++) {
        int t = f - (int)big_delay[i];
        int cx = BIG_FINAL_X0 + BIG_FINAL_DX * i;
        int cy = BIG_FINAL_Y;
        int attr_x, mat;
        u16 attr1;
        u32 obj = 8u + (u32)i;       /* behind the static VIDEO sprites */
        u32 midx = 2u + (u32)i;      /* affine matrix group */

        if (t < 16) {
            /* Hidden affine sprite: X=240 is outside the 240px screen. */
            attr_x = 240;
            mat = 112;
        } else {
            int rem = t - 16;
            if (rem < 12) {
                u32 r = (u32)(12 - rem);
                u32 e = (r * r * r * 256u + 864u) / 1728u;
                int dx = (int)((48u * e) >> 8);
                int dy = (int)((48u * e) >> 8);
                cx -= dx;
                cy += dy;
            }
            {
                int mt = t;
                if (mt > 64)
                    mt = 64;
                mat = 112 + 3 * (mt - 16);  /* 2.29x -> 1.0x */
            }
            attr_x = cx - BIG_BOX_HALF;
        }

        OAM_W(obj * 8 + 0) = (u16)(BIG_ATTR0 | ((u32)(cy - BIG_BOX_HALF) & 0xFF));
        attr1 = (u16)(BIG_SIZE_64 | (midx << 9) | ((u32)attr_x & 0x1FF));
        OAM_W(obj * 8 + 2) = attr1;
        OAM_W(obj * 8 + 4) = (u16)((u32)i * BIG_TILE_COUNT | ((u32)i << 12));
        set_big_matrix((int)midx, (u16)mat);
    }
}

static void set_main_blend(int f)
{
    if (f < 16) {
        u32 eva = (u32)f;
        REG_BLDCNT = 0x2050; /* target1 OBJ -> target2 backdrop, alpha */
        REG_BLDALPHA = (u16)(eva | ((16u - eva) << 8));
    } else {
        REG_BLDCNT = 0;
        REG_BLDALPHA = 0;
    }
    REG_BLDY = 0;
}

static void set_fade_blend(int f)
{
    u32 y = (u32)f / 2u;
    if (y > 16)
        y = 16;
    REG_BLDCNT = 0x00B0; /* brighten target1 OBJ + backdrop */
    REG_BLDALPHA = 0;
    REG_BLDY = (u16)y;
}

static void psg_off(void)
{
    REG_SOUNDCNT_X = 0;
    REG_SOUNDCNT_L = 0;
    REG_SOUNDCNT_H = 0;
    REG_SOUND1CNT_L = 0;
    REG_SOUND1CNT_H = 0;
    REG_SOUND1CNT_X = 0;
    REG_SOUND2CNT_L = 0;
    REG_SOUND2CNT_X = 0;
    REG_SOUND3CNT_L = 0;
    REG_SOUND3CNT_H = 0;
    REG_SOUND3CNT_X = 0;
    REG_SOUND4CNT_L = 0;
    REG_SOUND4CNT_X = 0;
}

static void psg_init(void)
{
    psg_off();
    REG_SOUNDCNT_X = 0x0080; /* master enable */
    REG_SOUNDCNT_L = 0xFF33; /* L/R master volume 3, all PSG channels */
    REG_SOUNDCNT_H = 0x0002; /* PSG 100% */
}

static void psg_square1(u32 freq, u32 duty, u32 vol, u32 step)
{
    REG_SOUND1CNT_L = 0;
    REG_SOUND1CNT_H = (u16)((duty << 6) | (((vol << 4) | step) << 8));
    REG_SOUND1CNT_X = (u16)(freq | 0x8000u);
}

static void psg_square2(u32 freq, u32 duty, u32 vol, u32 step)
{
    REG_SOUND2CNT_L = (u16)((duty << 6) | (((vol << 4) | step) << 8));
    REG_SOUND2CNT_X = (u16)(freq | 0x8000u);
}

static void update_sound(int f)
{
    if (f == 18) {
        /* Phase 1: warm two-note chime (~468 Hz + fifth). */
        psg_square1(1768, 2, 15, 7);
        psg_square2(1862, 1, 15, 7);
    } else if (f == 165) {
        /* Phase 2: brighter two-note answer (~1046 Hz + octave). */
        psg_square1(1923, 2, 15, 5);
        psg_square2(1985, 1, 15, 5);
    }
}

static void boot_cleanup(void)
{
    int i;
    psg_off();
    REG_BLDCNT = 0;
    REG_BLDALPHA = 0;
    REG_BLDY = 0;
    for (i = 0; i < 512; i++)
        ((vu16 *)0x05000000)[i] = 0;
    for (i = 0; i < 256; i++)
        ((vu32 *)0x07000000)[i] = 0;
    REG_DISPCNT = 0x0080;
}

void boot_animation(void)
{
    int f;

    init_video();
    show_small_sprites();
    psg_init();

    boot_wait_vblank();
    REG_DISPCNT = 0x1040; /* Mode 0, OBJ enable, 1-D OBJ mapping */

    for (f = 0; f < BOOT_MAIN_FRAMES; f++) {
        set_main_blend(f);
        update_palette(f);
        update_big_sprites(f);
        update_sound(f);
        boot_wait_vblank();
    }
    for (f = 0; f < BOOT_FADE_FRAMES; f++) {
        set_fade_blend(f);
        boot_wait_vblank();
    }
    boot_cleanup();
}
