/**
 * @file    ota_printf.c
 * @brief   boot 侧 printf 重定向到 Transport（HAL 版，与 AT32 版同构）
 *
 * _write → __io_putchar → g_Transport->write，与协议帧共存同一串口。
 * 供 VARIANT=boot 使用；工程亦可自带重定向覆盖（链接期弱符号可被覆盖时）。
 */

#include "ota_transport.h"
#include <stdint.h>
#include <stdio.h>

int __io_putchar(int ch)
{
    /* 等 Transport 就绪（加超时防串口异常阻塞） */
    volatile uint32_t timeout = 100000;
    while (g_Transport == 0 || g_Transport->write == 0) {
        if (--timeout == 0) { return ch; }
    }
    g_Transport->write((uint8_t)ch);
    return ch;
}

/**
 * ★ RTT 镜像钩子（弱引用）
 *
 * boot 阶段"串口还没起来 / 串口被占用 / 人不在现场"都看不到日志，而 OTA 最
 * 需要看的恰恰是这一段。接入 components/rtt 后，每一条 printf 同时进
 * up[0] log 通道；没接也不会链接失败（weak 未定义时地址为 0）。
 *
 * 放在 _write 而不是 __io_putchar：printf 一次给一整段，批量写一次环形
 * 缓冲比逐字节省掉 len 次函数调用与 len 次临界区。
 */
extern uint32_t ElabRtt_Write(int ch, const void *data, uint32_t len)
    __attribute__((weak));

int _write(int file, char *ptr, int len)
{
    (void)file;
    if (ElabRtt_Write != 0 && len > 0) {
        (void)ElabRtt_Write(0, ptr, (uint32_t)len);   /* 通道 0 = log */
    }
    for (int i = 0; i < len; i++) {
        __io_putchar(*ptr++);
    }
    return len;
}
