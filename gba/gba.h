#ifndef GBA_H
#define GBA_H

typedef unsigned char u8;
typedef signed char s8;
typedef unsigned short u16;
typedef signed short s16;
typedef unsigned int u32;
typedef int s32;
typedef volatile u16 vu16;
typedef volatile u32 vu32;

#define REG_DISPCNT   (*(vu16 *)0x04000000)
#define REG_DISPSTAT  (*(vu16 *)0x04000004)
#define REG_VCOUNT    (*(vu16 *)0x04000006)
#define REG_BG2CNT    (*(vu16 *)0x0400000C)
#define REG_BG2PA     (*(vu16 *)0x04000020)
#define REG_BG2PB     (*(vu16 *)0x04000022)
#define REG_BG2PC     (*(vu16 *)0x04000024)
#define REG_BG2PD     (*(vu16 *)0x04000026)
#define REG_BG2X      (*(vu32 *)0x04000028)
#define REG_BG2Y      (*(vu32 *)0x0400002C)
#define REG_BLDCNT    (*(vu16 *)0x04000050)
#define REG_BLDALPHA  (*(vu16 *)0x04000052)
#define REG_BLDY      (*(vu16 *)0x04000054)
#define REG_SOUND1CNT_L (*(vu16 *)0x04000060)
#define REG_SOUND1CNT_H (*(vu16 *)0x04000062)
#define REG_SOUND1CNT_X (*(vu16 *)0x04000064)
#define REG_SOUND2CNT_L (*(vu16 *)0x04000068)
#define REG_SOUND2CNT_X (*(vu16 *)0x0400006C)
#define REG_SOUND3CNT_L (*(vu16 *)0x04000070)
#define REG_SOUND3CNT_H (*(vu16 *)0x04000072)
#define REG_SOUND3CNT_X (*(vu16 *)0x04000074)
#define REG_SOUND4CNT_L (*(vu16 *)0x04000078)
#define REG_SOUND4CNT_X (*(vu16 *)0x0400007C)
#define REG_SOUNDCNT_L (*(vu16 *)0x04000080)
#define REG_SOUNDCNT_H (*(vu16 *)0x04000082)
#define REG_SOUNDCNT_X (*(vu16 *)0x04000084)
#define REG_FIFO_A    (*(vu32 *)0x040000A0)
#define REG_DMA1SAD   (*(vu32 *)0x040000BC)
#define REG_DMA1DAD   (*(vu32 *)0x040000C0)
#define REG_DMA1CNT_L (*(vu16 *)0x040000C4)
#define REG_DMA1CNT_H (*(vu16 *)0x040000C6)
#define REG_TM0CNT_L  (*(vu16 *)0x04000100)
#define REG_TM0CNT_H  (*(vu16 *)0x04000102)
#define REG_IE        (*(vu16 *)0x04000200)
#define REG_IF        (*(vu16 *)0x04000202)
#define REG_WAITCNT   (*(vu16 *)0x04000204)
#define REG_IME       (*(vu16 *)0x04000208)

#define VRAM          ((vu16 *)0x06000000)
#define PALETTE       ((vu16 *)0x05000000)
#define OBJ_PALETTE   ((vu16 *)0x05000200)
#define OAM           ((vu16 *)0x07000000)

#endif
