OUTPUT_FORMAT("elf32-tricore")
OUTPUT_ARCH(tricore)
MEMORY { rom (rx!p): org = 0x80000000, len = 4M  ram (w!xp): org = 0x70000000, len = 200k }
SECTIONS { .text : { *(.text .text.* .rodata .rodata.* .sdata.rodata* .init .fini) } > rom
 .data : { *(.data .data.* .sdata .sdata.* .zdata .zdata.*) } > ram
 .bss : { *(.bss .bss.* .sbss .sbss.* .zbss .zbss.* COMMON) } > ram
 .heap : { . = ALIGN(8); __HEAP = .; . += 32k; __HEAP_END = .; } > ram
 _SMALL_DATA_ = .; _SMALL_DATA2_ = .; _SMALL_DATA3_ = .; _SMALL_DATA4_ = .; }
