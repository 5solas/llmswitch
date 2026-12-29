#include "Ifx_Types.h"
#include "SysSe/Math/Ifx_LowPassPt1F32.h"
#include "SysSe/Math/Ifx_RampF32.h"
#include "SysSe/Math/Ifx_LutAtan2F32.h"
#include "Cpu/Std/IfxCpu_Intrinsics.h"
#include <stdio.h>
#include <stddef.h>
char out[4096]; int used;
#define P(...) used += snprintf(out + used, sizeof out - used, __VA_ARGS__)
typedef struct { unsigned char a; unsigned int b; } S1;
volatile float fl[2] = { -1.5f, 5e9f }; volatile int zero = 0, big = 33; volatile double d0 = 16777216.0;
int main(void) {
  Ifx_LowPassPt1F32 f; Ifx_LowPassPt1F32_Config c = { 100.0f, 2.0f, 0.001f };
  Ifx_LowPassPt1F32_init(&f, &c); f.out = 0;
  for (int i = 1; i <= 3; i++) P("lowpass %d\t%.9g\n", i, (double)Ifx_LowPassPt1F32_do(&f, 10.0f));
  Ifx_RampF32 r; Ifx_RampF32_init(&r, 5.0f, 0.1f); Ifx_RampF32_setRef(&r, 1.2f);
  for (int i = 1; i <= 4; i++) P("ramp %d\t%.9g\n", i, (double)Ifx_RampF32_step(&r));
  Ifx_LutAtan2F32_init(); P("atan2\t%.9g\n", (double)Ifx_LutAtan2F32_float32(1.0f, 1.0f));
  P("adds\t%ld\nsatb\t%d\n", (long)Ifx__adds(0x7FFFFFFF, 1), (int)Ifx__satb(300));
  P("S1 size %u, b at %u, long %u pointer %u\n", (unsigned)sizeof(S1), (unsigned)offsetof(S1, b), (unsigned)sizeof(long), (unsigned)sizeof(void *));
  P("float to unsigned: %u %u\n", (unsigned)fl[0], (unsigned)fl[1]);
  P("5/0: %d\n", 5 / zero);
  P("1u<<33: %u\n", 1u << big);
  P("double size %u, 2^24+1 = %.1f\n", (unsigned)sizeof(double), (double)(d0 + 1.0));
  return 3;
}
