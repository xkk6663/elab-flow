# ======================================================================
# components/rtt/CMakeLists.txt — 固件侧 RTT（SEGGER 兼容控制块）
#
# 产物：rtt_core STATIC（纯软件，无平台 port —— 只用 PRIMASK 屏障与 memcpy）
#
# ★ 为什么没有 rtt_port_<plat>：
#   控制块布局与读写全部是芯片无关的（地址由链接脚本固定），平台差异只在
#   "关中断"一条指令上，已用 __arm__ 条件编译吸收。保持单库让
#   elab_use_component 的 port 链接走"存在才链"的分支（见 components.cmake）。
#
# ★ 使用前提：三个链接脚本必须把 RAM 尾部 4K 切出去并导出符号：
#     RAM LENGTH = 124K
#     PROVIDE(_SEGGER_RTT = ORIGIN(RAM) + LENGTH(RAM));
#   否则控制块会落在 .bss 里被清零，主机 `elab rtt find` 读不到标识串。
# ======================================================================

add_library(rtt_core STATIC
    core/elab_rtt.c
)

target_include_directories(rtt_core PUBLIC
    ${CMAKE_CURRENT_SOURCE_DIR}/core
)
