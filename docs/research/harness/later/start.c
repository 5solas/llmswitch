/* own start: stack, context save list, call main, stop */
extern int main(void); volatile int done, result;
#define MTCR(r, v) __asm__ volatile("dsync\n mtcr %0,%1\n isync" : : "i"(r), "d"(v))
void go(void) { unsigned a = 0x70018000, n = 256, i; for (i = 0; i < n; i++) *(volatile unsigned *)(a + 64 * i) = i + 1 < n ? ((a & 0xF0000000) >> 12) | (((a + 64 * (i + 1)) & 0x3FFFC0) >> 6) : 0;
  MTCR(0xFE38, ((a & 0xF0000000) >> 12) | ((a & 0x3FFFC0) >> 6)); MTCR(0xFE3C, ((a & 0xF0000000) >> 12) | (((a + 64 * 250) & 0x3FFFC0) >> 6));
  result = main(); done = 1; for (;;) ; }
__asm__(".section .text\n .global _start\n_start:\n movh.a %a10,0x7001\n lea %a10,[%a10]0x7000\n j go\n");
