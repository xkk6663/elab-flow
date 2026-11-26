/**
 * @file    ota_ymodem.c
 * @brief   YMODEM-1K 接收端实现（芯片无关，只依赖 Transport 与 Flash HAL）
 *
 * 协议要点（接收侧）
 * -----------------
 *   收方先发 'C'（要 CRC16）→ 发方发头包(seq 0, 128B：名字\0大小\0)
 *   → 收方 ACK 再发 'C' → 发方发数据包(seq 1..255 回绕, 128/1024B)
 *   → 收方校验 CRC16 与 seq/~seq 后 ACK（错则 NAK 要重传）
 *   → 发方 EOT → 收方 NAK → 发方再 EOT → 收方 ACK + 'C'
 *   → 发方发批结束包(seq 0, 全 0) → 收方 ACK
 *
 * ★ 为什么 EOT 要"NAT 一次再 ACK"：XMODEM 传统是双 EOT，主机侧
 *   ``ymodem._send_eot`` 就是按"先吃一个 NAK 再等 ACK"写的；这里少发那个
 *   NAK，主机会一直重发 EOT 直到重试耗尽 —— 数据其实已经写完了，但主机报
 *   失败，人会以为固件没传过去。
 */

#include "ota_ymodem.h"

#include <stdio.h>
#include <string.h>

#include "ota_crc32.h"
#include "ota_delay.h"
#include "ota_flash_hal.h"

#define Y_SOH       0x01u
#define Y_STX       0x02u
#define Y_EOT       0x04u
#define Y_ACK       0x06u
#define Y_NAK       0x15u
#define Y_CAN       0x18u
#define Y_CRC_REQ   'C'

#define Y_PKT_128   128u
#define Y_PKT_1K    1024u
#define Y_MAX_RETRY 10u
#define Y_DEF_TMO   3000u

/*: 1024 + 4 字节对齐余量；必须是 **static**（boot 栈只有几 KB）。 */
static uint8_t s_pkt[Y_PKT_1K + 4] __attribute__((aligned(4)));

/*: 弱引用：有实现（ota_delay 的 port）才计时，没有也不影响功能。 */
extern uint32_t OtaDelay_Tick(void) __attribute__((weak));

/* ── 诊断/校验辅助 ──────────────────────────────────────────────── */

/**
 * @brief 首包里的 Reset 向量是否落在目标槽内
 *
 * 这一条能挡住最常见也最坑的一类事故：把"按槽 A 链接的 bin"发给槽 B。
 * 那种固件写得进去、CRC 也对，跳过去却从槽 B 的向量表跳回槽 A 的代码 ——
 * 表现为"升级成功但版本没变"。宁可在第一包就拒收。
 */
static uint8_t validate_vector(const uint8_t *pkt, uint32_t dst, uint32_t cap)
{
    uint32_t rv = (uint32_t)pkt[4]
                | ((uint32_t)pkt[5] << 8)
                | ((uint32_t)pkt[6] << 16)
                | ((uint32_t)pkt[7] << 24);
    if ((rv & 1u) == 0u) {
        return 0u;                       /* Thumb 位必须为 1（否则一进去就 HardFault） */
    }
    return (uint8_t)(rv >= dst && rv < dst + cap);
}

/**
 * @brief 每 10% 打一行进度
 *
 * 为什么要有：44 包 8 秒里串口一行不动，人分不清"在传"和"卡住了"。
 * 逐包打又太吵（44 行）。10% 一档刚好 —— 也正好让 RTT 侧看到推进。
 */
static void report_progress(uint32_t done, uint32_t total, uint32_t flash_ms)
{
    static uint32_t next_pct = 10u;
    static uint32_t t0 = 0u;
    uint32_t pct;
    uint32_t now = (OtaDelay_Tick != 0) ? OtaDelay_Tick() : 0u;
    if (total == 0u) {
        return;
    }
    if (t0 == 0u) {
        t0 = now ? now : 1u;             /* 0 保留给"未初始化" */
    }
    pct = (done * 100u) / total;         /* done ≤ 448K，×100 不会溢出 32 位 */
    if (pct < next_pct) {
        return;
    }
    /* +Nms 是**从首包算起**的累计耗时（早先写成"与上一档的差"，第一行必然是
       +0ms，看不出"到底几秒传完的"，反而误导）。按 10% 一档换算吞吐也就够了。
       flash= 是同期累计花在 Flash 编程上的时间 —— 吞吐不达标时，"线上时间
       89ms/包" 与 "ACK 延迟 126ms/包" 之间的差额归谁，看这一列就有答案。 */
    printf("[ymodem] %lu%% (%lu/%lu) +%lums flash=%lums\r\n",
           (unsigned long)pct, (unsigned long)done, (unsigned long)total,
           (unsigned long)((now >= t0) ? (now - t0) : 0u),
           (unsigned long)flash_ms);
    while (next_pct <= pct) {
        next_pct += 10u;
    }
}

/**
 * @brief 写后回读：把目标区读回来重算 CRC32，与接收时累加值比对
 *
 * 与逐包 CRC16 的分工：CRC16 保证线上没错，这一步保证**片子里真的是这份
 * 数据**。F411 上踩过"主机 100%、boot 报 done、状态区却没写"—— 根因是
 * Flash SR 残留错误标志让 HAL 静默早退，只有回读能发现。
 */
static uint8_t verify_flash(uint32_t dst, uint32_t size, uint32_t expect_crc,
                            uint32_t *got_crc)
{
    uint8_t  buf[64];
    uint32_t crc = CRC32_Start();
    uint32_t at = 0;
    *got_crc = 0u;
    if (size == 0u) {
        return 0u;
    }
    while (at < size) {
        uint32_t n = size - at;
        if (n > sizeof(buf)) {
            n = sizeof(buf);
        }
        memcpy(buf, (const void *)(dst + at), n);
        crc = CRC32_Update(crc, buf, n);
        at += n;
    }
    *got_crc = CRC32_Finish(crc);
    return (uint8_t)(*got_crc == expect_crc);
}

/* ── 底层 IO（全部带超时；boot 是裸机轮询，绝不允许死等）──────────── */

static void put_byte(const Transport *io, uint8_t b)
{
    io->write(b);
}

static uint8_t get_byte(const Transport *io, uint32_t tmo_ms, uint8_t *b)
{
    uint32_t waited = 0;
    while (!io->read(b)) {
        if (waited >= tmo_ms) {
            return 0;
        }
        OtaDelay_Ms(1);
        waited++;
    }
    return 1;
}

static uint8_t get_block(const Transport *io, uint8_t *buf, uint16_t n, uint32_t tmo_ms)
{
    uint16_t i;
    for (i = 0; i < n; i++) {
        if (!get_byte(io, tmo_ms, &buf[i])) {
            return 0;
        }
    }
    return 1;
}

static uint16_t crc16_xmodem(const uint8_t *p, uint16_t n)
{
    uint16_t crc = 0;
    uint16_t i;
    uint8_t  bit;
    for (i = 0; i < n; i++) {
        crc ^= (uint16_t)((uint16_t)p[i] << 8);
        for (bit = 0; bit < 8; bit++) {
            crc = (crc & 0x8000u) ? (uint16_t)((crc << 1) ^ 0x1021u)
                                  : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

/**
 * @brief 丢掉 RX 里所有残留字节（NAK 之前必须做）
 *
 * 为什么：YMODEM 停等协议下，一旦某包的 CRC 对不上，缓冲里就留着"半包"
 * 残渣。只发 NAK 不清理，主机重发的那一整包会接着残渣往后错位 —— boot 永远
 * 对不上帧头，于是连续 NAK 到主机放弃（实测表现："第 N 包重发 10 次仍未 ACK"，
 * 而数据其实一直在到）。先清空再 NAK，重发才是干净的一次重来。
 *
 * guard 上限防止对端持续灌数据把这里卡成死循环。
 */
static void flush_rx(const Transport *io)
{
    uint8_t b;
    uint16_t guard = 0u;
    while (io->read(&b)) {
        if (++guard >= 8192u) {
            break;
        }
    }
}

/* ── 收包 ────────────────────────────────────────────────────────── */

#define Y_ST_DATA      1u
#define Y_ST_EOT       2u
#define Y_ST_CAN       3u
#define Y_ST_NOISE     4u
#define Y_ST_TIMEOUT   0u

/**
 * @brief 收一个包。
 * @param first 调用方已读到的首字节（0 = 由本函数去读）
 * @param len   出参：包长（128/1024）
 * @param seq   出参：包序号
 */
static uint8_t recv_packet(const Transport *io, uint8_t first, uint32_t tmo_ms,
                           uint16_t *len, uint8_t *seq)
{
    uint8_t s, ns;
    uint16_t n, crc_rx, crc_calc;

    if (!first && !get_byte(io, tmo_ms, &first)) {
        return Y_ST_TIMEOUT;
    }
    if (first == Y_EOT) {
        return Y_ST_EOT;
    }
    if (first == Y_CAN) {
        return Y_ST_CAN;
    }
    if (first != Y_SOH && first != Y_STX) {
        return Y_ST_NOISE;      /* 上一包的回显/日志残渣：交给调用方 NAK */
    }
    n = (first == Y_SOH) ? Y_PKT_128 : Y_PKT_1K;

    if (!get_block(io, &s, 1, tmo_ms)) {
        return Y_ST_TIMEOUT;
    }
    if (!get_block(io, &ns, 1, tmo_ms)) {
        return Y_ST_TIMEOUT;
    }
    if ((uint8_t)(s ^ ns) != 0xFFu) {
        return Y_ST_NOISE;      /* 序号补码不自洽：整包不可信 */
    }
    if (!get_block(io, s_pkt, n, tmo_ms)) {
        return Y_ST_TIMEOUT;
    }
    {
        uint8_t cb[2];
        if (!get_block(io, cb, 2, tmo_ms)) {
            return Y_ST_TIMEOUT;
        }
        /* 线上是**高字节在前**：显式组合，别指望 uint16_t 的内存布局 */
        crc_rx = (uint16_t)(((uint16_t)cb[0] << 8) | cb[1]);
    }
    crc_calc = crc16_xmodem(s_pkt, n);
    if (crc_rx != crc_calc) {
        return Y_ST_NOISE;
    }
    *len = n;
    *seq = s;
    return Y_ST_DATA;
}

/* ── 头包解析：名字\0大小\0（大小是十进制 ASCII）────────────────── */

static uint8_t parse_header(uint16_t len, uint32_t *size, char *name, uint8_t name_cap)
{
    uint16_t i = 0;
    uint8_t  k = 0;
    uint32_t v = 0;
    uint8_t  digits = 0;

    while (i < len && s_pkt[i] != 0) {
        if (k + 1u < name_cap) {
            name[k++] = (char)s_pkt[i];
        }
        i++;
    }
    name[k] = '\0';
    if (i >= len) {
        return 0;               /* 没有 NUL 分隔 = 不是合法头包 */
    }
    i++;                        /* 跳过名字的 NUL */
    while (i < len && (s_pkt[i] == ' ' || s_pkt[i] == '\t')) {
        i++;
    }
    while (i < len && s_pkt[i] >= '0' && s_pkt[i] <= '9') {
        v = v * 10u + (uint32_t)(s_pkt[i] - '0');
        digits++;
        i++;
    }
    if (!digits || v == 0) {
        return 0;               /* 批结束包的 size 为空 → 也走这里 */
    }
    *size = v;
    return 1;
}

/* ── 主入口 ──────────────────────────────────────────────────────── */

uint8_t OtaYmodem_Receive(const Transport *io, uint32_t dst_addr, uint32_t cap,
                          uint8_t first, uint32_t timeout_ms,
                          OtaYmodemResult *out)
{
    OtaYmodemResult r;
    uint16_t len = 0;
    uint8_t  seq = 0;
    uint8_t  st;
    uint8_t  retry;
    uint8_t  expect;
    uint32_t size = 0;
    uint32_t off = 0;
    uint32_t crc;
    uint32_t tmo = timeout_ms ? timeout_ms : Y_DEF_TMO;

    memset(&r, 0, sizeof(r));
    if (out) {
        memset(out, 0, sizeof(*out));
    }
    if (io == 0) {
        r.err = OTA_YMODEM_ERR_TIMEOUT;
        goto done;
    }

    /* ── 1. 头包（连不上就继续发 'C'，直到超时/取消）────────────── */
    retry = 0;
    for (;;) {
        if (!first) {
            put_byte(io, Y_CRC_REQ);        /* 邀请：要 CRC16 */
        }
        st = recv_packet(io, first, tmo, &len, &seq);
        first = 0;
        if (st == Y_ST_DATA && seq == 0) {
            if (parse_header(len, &size, r.name, (uint8_t)sizeof(r.name))) {
                break;
            }
            /* 可能只是批结束包（size 空）：ACK 掉继续等真头包 */
            put_byte(io, Y_ACK);
            if (retry++ >= Y_MAX_RETRY) {
                r.err = OTA_YMODEM_ERR_TIMEOUT;
                goto done;
            }
            continue;
        }
        if (st == Y_ST_CAN) {
            r.err = OTA_YMODEM_ERR_CANCELLED;
            goto done;
        }
        if (st == Y_ST_EOT) {
            put_byte(io, Y_ACK);            /* 空文件：直接收尾 */
            r.ok = 1;
            goto done;
        }
        if (retry++ >= Y_MAX_RETRY) {
            r.err = OTA_YMODEM_ERR_TIMEOUT;
            goto done;
        }
        if (st == Y_ST_NOISE) {
            flush_rx(io);                   /* 清残渣再 NAK，否则重发永远错位 */
            put_byte(io, Y_NAK);
        }
    }

    r.size = size;
    if (size > cap) {
        put_byte(io, Y_CAN);
        put_byte(io, Y_CAN);
        r.err = OTA_YMODEM_ERR_SIZE;
        goto done;
    }
    if (size < 8u) {
        /* 连向量表都装不下：这不是固件镜像，别擦 Flash */
        put_byte(io, Y_CAN);
        put_byte(io, Y_CAN);
        r.err = OTA_YMODEM_ERR_SIZE;
        goto done;
    }

    /* 头包合法才开始擦 —— 主机连上又走了不能把正在跑的固件擦了 */
    printf("[ymodem] header: %s, %lu bytes -> 0x%08lX (cap %lu)\r\n",
           r.name, (unsigned long)size, (unsigned long)dst_addr, (unsigned long)cap);
    OtaFlashHal_EraseRangeFull(dst_addr, dst_addr + size);
    put_byte(io, Y_ACK);
    put_byte(io, Y_CRC_REQ);

    /* ── 2. 数据包 ──────────────────────────────────────────────── */
    crc = CRC32_Start();
    expect = 1;
    retry = 0;
    for (;;) {
        st = recv_packet(io, 0, tmo, &len, &seq);

        if (st == Y_ST_CAN) {
            r.err = OTA_YMODEM_ERR_CANCELLED;
            goto done;
        }
        if (st == Y_ST_TIMEOUT || st == Y_ST_NOISE) {
            if (retry++ >= Y_MAX_RETRY) {
                r.err = (st == Y_ST_TIMEOUT) ? OTA_YMODEM_ERR_TIMEOUT
                                             : OTA_YMODEM_ERR_CRC;
                goto done;
            }
            if (st == Y_ST_NOISE) {
                flush_rx(io);               /* 同上：错位必须清掉才能重来 */
            }
            put_byte(io, Y_NAK);
            continue;
        }
        if (st == Y_ST_EOT) {
            /* 双 EOT 与单 EOT 都要能收：先回 NAK（XMODEM 老规矩），再等
             * 300ms 看对端是否补第二个 EOT。
             * ★ 不能用整包超时（3s）去等：主机侧收到 NAK 后如果按"等 ACK"
             *   实现，双方就会互等 —— 实测主机白等 20s 才重发 EOT，人看到
             *   的就是"传完了但卡住"。 */
            uint8_t again = 0;
            put_byte(io, Y_NAK);
            (void)get_byte(io, 300u, &again);
            put_byte(io, Y_ACK);
            break;
        }

        if (seq == (uint8_t)(expect - 1u)) {
            /* 重复包（上一个 ACK 丢了）：不重写 Flash，补 ACK 即可 */
            put_byte(io, Y_ACK);
            continue;
        }
        if (seq != expect) {
            put_byte(io, Y_CAN);
            put_byte(io, Y_CAN);
            r.err = OTA_YMODEM_ERR_SEQ;
            goto done;
        }

        if (off + len > cap) {
            put_byte(io, Y_CAN);
            r.err = OTA_YMODEM_ERR_SIZE;
            goto done;
        }
        {
            /* ★ 末包按头包声明的 size 截断：YMODEM 规定最后一包固定 1024，
               不足部分用填充字节补齐（0x00/0x1A 视实现）。把填充算进"已写
               字节数"会让 off 比 size 多出最多 1023（实测 45056 vs 44320），
               最后一步 size 比对必然失败 —— 而数据其实**一字不差**。
               这是"传完了却报失败"的根因，不是传输错。 */
            uint32_t take = len;
            if (off + take > size) {
                take = size - off;
            }
            if (take > 0u) {
                /* 第一包先验向量表：这份 bin 是否按本槽地址链接 */
                if (off == 0u && take >= 8u) {
                    if (!validate_vector(s_pkt, dst_addr, cap)) {
                        put_byte(io, Y_CAN);
                        put_byte(io, Y_CAN);
                        printf("[ymodem] REJECT: reset vector not in 0x%08lX..0x%08lX "
                               "(image linked for another slot?)\r\n",
                               (unsigned long)dst_addr,
                               (unsigned long)(dst_addr + cap));
                        r.err = OTA_YMODEM_ERR_IMAGE;
                        goto done;
                    }
                }
                uint16_t n = (uint16_t)take;
                /* 末尾不足 4 字节补 0xFF：Flash 按字编程，补 0xFF 等于保持擦除态 */
                while ((n & 3u) != 0u) {
                    s_pkt[n++] = 0xFFu;
                }
                /* 记 Flash 编程耗时：吞吐不达标时唯一的归因依据。
                   实测 115200 下每 1K 包 ACK 延迟 126ms、其中线上时间只占
                   89ms —— 剩下 37ms 到底是 Flash 写得慢还是别处慢，只有把
                   这一段单独计时才说得清（见 result.flash_ms）。 */
                {
                    uint32_t t0 = (OtaDelay_Tick != 0) ? OtaDelay_Tick() : 0u;
                    OtaFlashHal_WritePacket(dst_addr + off, (const uint32_t *)s_pkt,
                                            (uint32_t)(n / 4u));
                    if (OtaDelay_Tick != 0) {
                        uint32_t t1 = OtaDelay_Tick();
                        r.flash_ms += (t1 >= t0) ? (t1 - t0) : 0u;
                    }
                }
                crc = CRC32_Update(crc, s_pkt, (uint16_t)take);
                off += take;
                report_progress(off, size, r.flash_ms);
            }
        }
        expect = (uint8_t)(expect + 1u);
        if (expect == 0u) {
            expect = 1u;                /* 0 保留给头包/批结束包 */
        }
        put_byte(io, Y_ACK);
        retry = 0;
    }

    /* ── 3. 批结束包（seq 0 全零）：ACK 掉，等不到也不算失败 ─────── */
    st = recv_packet(io, 0, 1000u, &len, &seq);
    if (st == Y_ST_DATA && seq == 0) {
        put_byte(io, Y_ACK);
    }

    r.written = off;
    r.crc32 = CRC32_Finish(crc);
    if (off != size) {
        r.err = OTA_YMODEM_ERR_FLASH;
        printf("[ymodem] size mismatch: written %lu / declared %lu\r\n",
               (unsigned long)off, (unsigned long)size);
        goto done;
    }

    /* ── 3b. 写后回读校验（"传完了" ≠ "片子对了"）────────────────── */
    {
        uint32_t got = 0u;
        if (!verify_flash(dst_addr, size, r.crc32, &got)) {
            r.verify_crc32 = got;
            r.err = OTA_YMODEM_ERR_VERIFY;
            printf("[ymodem] verify FAIL: flash crc 0x%08lX != rx crc 0x%08lX\r\n",
                   (unsigned long)got, (unsigned long)r.crc32);
            goto done;
        }
        r.verify_crc32 = got;
        r.verified = 1u;
        printf("[ymodem] verify ok: crc 0x%08lX over %lu bytes\r\n",
               (unsigned long)got, (unsigned long)size);
    }
    r.ok = 1;

done:
    if (out) {
        *out = r;
    }
    return r.ok;
}
