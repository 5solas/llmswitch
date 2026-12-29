/* Stand-in for the language extensions of the TASKING TriCore compiler, for a build on a PC with gcc or clang.
 * Use:  gcc -include tasking_on_pc.h -D__TASKING__=1 -D__CTC__=1 ...
 * Rule: what only places or decorates is erased; what computes is computed; what cannot be imitated stops LOUDLY. */
#ifndef TASKING_ON_PC_H
#define TASKING_ON_PC_H
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef __cplusplus
extern "C" {
#endif
/* The C library of MinGW already has macros with these names. */
#undef __min
#undef __max
#undef __near
#undef __far
#undef UNDERFLOW
#undef OVERFLOW
#undef DOMAIN
#undef SING
/* Exit 86 = "this path needs the real chip or its simulator", never a wrong value. */
static inline void llmjob_needs_target(const char *what, const char *file, int line)
{ fflush(stdout); fprintf(stderr, "NEEDS-TARGET %s %s:%d\n", what, file, line); fflush(stderr); _Exit(86); }

/* 1. Placement and decoration: no meaning for a calculation */
#define __near
#define __far
#define __a0
#define __a1
#define __a8
#define __a9
#define __at(address)
#define __align(n)
#define __unaligned
#define __packed__
#define __sfrbit16
#define __sfrbit32
#define __share
#define __private0
#define __private1
#define __private2
#define __private3
#define __private4
#define __private5
#define __clone
#define __interrupt(...)
#define __interrupt_fast(...)
#define __interrupt8(...)
#define __interrupt8_fast(...)
#define __trap(...)
#define __trap_fast(...)
#define __vector_table(...)
#define __enable_
#define __bisr_(...)
#define __calls__(...)
#define __stackparm
#define __indirect
#define __indirect_runtime
#define __noinline __attribute__((noinline))
#define __bitsizeof(x) (8u * sizeof(x))
#define __VERSION__TASKING 6003
#ifndef __REVISION__
#define __REVISION__ 1
#endif
#define __CORE_TC162__ 1

/* 2. Fractional types: declarations compile, arithmetic is refused by the compiler (it would not saturate on a PC) */
typedef struct { int32_t bits; } __fract;
typedef struct { int16_t bits; } __sfract;
typedef struct { int64_t bits; } __laccum;
static inline __sfract __round16(__fract a)
{ __sfract r = { 0 }; (void)a; llmjob_needs_target("__round16", __FILE__, __LINE__); return r; }
static inline int __mulfractlong(__fract a, int b)
{ (void)a; (void)b; llmjob_needs_target("__mulfractlong", __FILE__, __LINE__); return 0; }
/* __sat, __circ and the packed types stay unknown on purpose: code with them does not build here. */

/* 3. Core registers and interrupts: a memory and a flag */
static uint32_t llmjob_csfr[0x10000 / 4];
static int llmjob_interrupts = 1;
static inline int __mfcr(int reg) { return (int)llmjob_csfr[(reg & 0xFFFF) / 4]; }
static inline void __mtcr(int reg, int value) { llmjob_csfr[(reg & 0xFFFF) / 4] = (uint32_t)value; }
static inline void __enable(void) { llmjob_interrupts = 1; }
static inline void __disable(void) { llmjob_interrupts = 0; }
static inline int __disable_and_save(void) { int was = llmjob_interrupts; llmjob_interrupts = 0; return was; }
static inline void __restore(int was) { llmjob_interrupts = was; }
static inline void __bisr(unsigned n) { (void)n; llmjob_interrupts = 1; }
#define __syscall(n) llmjob_needs_target("syscall", __FILE__, __LINE__)
#define __debug() llmjob_needs_target("debug", __FILE__, __LINE__)
static inline void __dsync(void) {}
static inline void __isync(void) {}
static inline void __nop(void) {}
static inline void __svlcx(void) {}
static inline void __rslcx(void) {}

/* 4. Intrinsics that compute, after the tables in the user guide, section 1.11.5 */
static inline int __min(int a, int b) { return a < b ? a : b; }
static inline int __max(int a, int b) { return a > b ? a : b; }
static inline short __mins(short a, short b) { return a < b ? a : b; }
static inline short __maxs(short a, short b) { return a > b ? a : b; }
static inline unsigned __minu(unsigned a, unsigned b) { return a < b ? a : b; }
static inline unsigned __maxu(unsigned a, unsigned b) { return a > b ? a : b; }
static inline int __clz(int a) { return a ? __builtin_clz((unsigned)a) : 32; }
static inline int __clo(int a) { return __clz(~a); }
static inline int __cls(int a) { return (a < 0 ? __clo(a) : __clz(a)) - 1; }
static inline signed char __satb(int a) { return (signed char)(a < -128 ? -128 : a > 127 ? 127 : a); }
static inline unsigned char __satbu(int a) { return (unsigned char)((unsigned)a > 255u ? 255u : (unsigned)a); }
static inline short __sath(int a) { return (short)(a < -32768 ? -32768 : a > 32767 ? 32767 : a); }
static inline unsigned short __sathu(int a) { return (unsigned short)((unsigned)a > 65535u ? 65535u : (unsigned)a); }
static inline int __abs(int a) { return a < 0 ? (int)(0u - (unsigned)a) : a; }
static inline int __abss(int a) { return a == INT32_MIN ? INT32_MAX : __abs(a); }
static inline float __fabsf(float a) { return fabsf(a); }
static inline double __fabs(double a) { return fabs(a); }
static inline int __parity(int a) { return __builtin_parity((unsigned)a); }
static inline unsigned llmjob_mask(int width) { return width >= 32 ? 0xFFFFFFFFu : (1u << width) - 1u; }
static inline unsigned __extru(int v, int pos, int width) { return ((unsigned)v >> pos) & llmjob_mask(width); }
static inline int __extr(int v, int pos, int width)
{ unsigned x = __extru(v, pos, width), s = 1u << (width - 1); return (int)((x ^ s) - s); }
static inline int __insert(int trg, int src, int pos, int width)
{ unsigned m = llmjob_mask(width) << pos; return (int)(((unsigned)trg & ~m) | (((unsigned)src << pos) & m)); }
static inline void __ldmst(volatile unsigned *at, unsigned mask, unsigned value) { *at = (*at & ~mask) | (value & mask); }
#define __imaskldmst(at, value, pos, bits) \
    __ldmst((volatile unsigned *)(at), llmjob_mask(bits) << (pos), (unsigned)(value) << (pos))
#define __putbit(value, at, pos) __imaskldmst(at, value, pos, 1)
#define __getbit(at, pos) __extru((int)*(at), pos, 1)
static inline unsigned __swap(volatile unsigned *at, unsigned v) { unsigned old = *at; *at = v; return old; }
static inline unsigned __cmpswapw(volatile void *at, unsigned v, unsigned expected)
{ volatile unsigned *p = (volatile unsigned *)at; unsigned old = *p; if (old == expected) *p = v; return old; }
#ifdef __cplusplus
}
#endif

/* 5. Inline assembly of the TriCore: builds, and stops loudly when it is reached. Must come last. */
#define __asm(...) llmjob_needs_target("assembly", __FILE__, __LINE__)
#define volatile(...) (""); llmjob_needs_target("assembly", __FILE__, __LINE__)
#endif
