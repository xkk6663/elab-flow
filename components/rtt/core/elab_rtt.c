/**
 * @file    elab_rtt.c
 * @brief   SEGGER RTT 兼容控制块 + 环形缓冲（固件侧，芯片无关）
 *
 * 与主机侧 services/elab/rtt.py 的字段顺序严格对应：
 *   acID[16] + MaxNumUpBuffers + MaxNumDownBuffers + aUp[n]*24 + aDown[m]*24
 *   描述符 = sName / pBuffer / Size / WrOff / RdOff / Flags（各 32 位）
 *
 * 单写者规则（SEGGER 原义，违反就会读到撕裂的行）：
 *   * 上行通道：**固件**写 WrOff，**主机**写 RdOff；
 *   * 下行通道：**主机**写 WrOff，**固件**写 RdOff。
 * 所以本文件从不写 up 的 RdOff、也从不写 down 的 WrOff。
 */

#include "elab_rtt.h"

#include <stdarg.h>
#include <string.h>
/* ★ 刻意不 include <stdio.h>：newlib-nano 的 vsnprintf 会额外拉进 4~5KB，
   boot 分区只有 32K（实测加它从 25.2K 涨到 30.3K，占 92.6%）。
   本文件的 ElabRtt_Printf 自己实现最小格式化（%s %c %u %d %x %X + 宽度/补零），
   够 stat/info 用，且不依赖 newlib 的 printf 变体。 */

/* ══════════════════════════════════════════════════════════════════
 * 0. 平台原语（ARM 上真正的关中断；PC 上退化为空，便于单元测试编译）
 * ══════════════════════════════════════════════════════════════════ */

#if defined(__arm__) || defined(__thumb__)
static inline uint32_t elab_irq_save(void)
{
    uint32_t primask;
    __asm volatile("mrs %0, primask" : "=r"(primask) :: "memory");
    __asm volatile("cpsid i" ::: "memory");
    return primask;
}

static inline void elab_irq_restore(uint32_t primask)
{
    __asm volatile("msr primask, %0" :: "r"(primask) : "memory");
}
#else
static inline uint32_t elab_irq_save(void) { return 0u; }
static inline void elab_irq_restore(uint32_t p) { (void)p; }
#endif

/** 发布 WrOff 前必须有屏障：否则 CPU/编译器可能让 WrOff 先于数据可见 */
#if defined(__GNUC__)
#define ELAB_RTT_BARRIER() __sync_synchronize()
#else
#define ELAB_RTT_BARRIER() do { } while (0)
#endif

/* ══════════════════════════════════════════════════════════════════
 * 1. 控制块布局
 * ══════════════════════════════════════════════════════════════════ */

typedef struct {
    volatile uint32_t sName;      /* 通道名字符串地址（本实现指向 RAM 内的名字区） */
    volatile uint32_t pBuffer;    /* 环形缓冲起始地址 */
    volatile uint32_t Size;       /* 缓冲字节数（含永远空着的那个字节） */
    volatile uint32_t WrOff;      /* 写指针 */
    volatile uint32_t RdOff;      /* 读指针 */
    volatile uint32_t Flags;      /* 0 = 非阻塞覆盖策略由实现决定 */
} ElabRttDesc;

typedef struct {
    char             acID[16];    /* "SEGGER RTT\0\0\0\0\0\0" */
    volatile int32_t MaxNumUpBuffers;
    volatile int32_t MaxNumDownBuffers;
    ElabRttDesc      aUp[2];
    ElabRttDesc      aDown[1];
} ElabRttCb;

/** 自检快照：主机读这块就能回答"固件到底有没有初始化 RTT / 丢了多少" */
#define ELAB_RTT_STAT_MAGIC 0x52545453UL   /* 'RTTS' */

typedef struct {
    volatile uint32_t magic;
    volatile uint32_t init_count;
    volatile uint32_t log_dropped;
    volatile uint32_t evt_dropped;
    volatile uint32_t cmds;
    volatile uint32_t log_off;
} ElabRttStat;

/* 名字串：放 RAM（不是 Flash）—— 某些探针/后端对 Flash 读有额外限制，
   而这块内存本来就在预留区里闲着。 */
static const char s_name_log[] = "log";
static const char s_name_evt[] = "evt";
static const char s_name_cmd[] = "cmd";

/* 固定地址：不做链接分配，所以用常量指针；符号 _SEGGER_RTT 由链接脚本 PROVIDE */
static ElabRttCb   *const s_cb   = (ElabRttCb *)ELAB_RTT_BASE;
static ElabRttStat *const s_stat = (ElabRttStat *)(ELAB_RTT_BASE + ELAB_RTT_STAT_OFF);

static uint8_t s_ready = 0;
static uint8_t s_log_on = 1;
static uint8_t s_evt_on = 1;

/* ══════════════════════════════════════════════════════════════════
 * 2. 初始化
 * ══════════════════════════════════════════════════════════════════ */

static void desc_fill(ElabRttDesc *d, uint32_t name_addr, uint32_t buf_addr, uint32_t size)
{
    d->sName   = name_addr;
    d->pBuffer = buf_addr;
    d->Size    = size;
    d->WrOff   = 0u;
    d->RdOff   = 0u;
    d->Flags   = 0u;
}

static void name_put(uint32_t off, const char *s)
{
    char *dst = (char *)(ELAB_RTT_BASE + ELAB_RTT_NAME_OFF + off);
    uint32_t i = 0u;
    while (s[i] != '\0' && i < 7u) {
        dst[i] = s[i];
        i++;
    }
    dst[i] = '\0';
}

/**
 * 判断 RAM 里是否已经躺着一个**布局一致**的控制块（boot 建好、APP 沿用）。
 * 只比结构与地址，不比偏移 —— 偏移正是要保留的东西。
 */
static uint8_t cb_compatible(void)
{
    if (memcmp((const void *)s_cb->acID, "SEGGER RTT", 11) != 0) {
        return 0u;
    }
    if (s_cb->MaxNumUpBuffers != 2 || s_cb->MaxNumDownBuffers != 1) {
        return 0u;
    }
    if (s_cb->aUp[ELAB_RTT_UP_LOG].pBuffer != ELAB_RTT_BASE + ELAB_RTT_UP0_OFF
        || s_cb->aUp[ELAB_RTT_UP_LOG].Size != ELAB_RTT_UP0_SZ) {
        return 0u;
    }
    if (s_cb->aUp[ELAB_RTT_UP_EVT].pBuffer != ELAB_RTT_BASE + ELAB_RTT_UP1_OFF
        || s_cb->aUp[ELAB_RTT_UP_EVT].Size != ELAB_RTT_UP1_SZ) {
        return 0u;
    }
    if (s_cb->aDown[ELAB_RTT_DN_CMD].pBuffer != ELAB_RTT_BASE + ELAB_RTT_DN0_OFF
        || s_cb->aDown[ELAB_RTT_DN_CMD].Size != ELAB_RTT_DN0_SZ) {
        return 0u;
    }
    return 1u;
}

void ElabRtt_Init(void)
{
    uint32_t primask = elab_irq_save();

    name_put(0u, s_name_log);
    name_put(8u, s_name_evt);
    name_put(16u, s_name_cmd);

    if (cb_compatible()) {
        /* ★ 沿用上一级固件（boot）的偏移：主机已经消费到哪，就还是哪。
           这里只刷新名字指针（万一上一版布局不同），绝不重置 WrOff/RdOff。 */
        s_cb->aUp[ELAB_RTT_UP_LOG].sName = ELAB_RTT_BASE + ELAB_RTT_NAME_OFF;
        s_cb->aUp[ELAB_RTT_UP_EVT].sName = ELAB_RTT_BASE + ELAB_RTT_NAME_OFF + 8u;
        s_cb->aDown[ELAB_RTT_DN_CMD].sName = ELAB_RTT_BASE + ELAB_RTT_NAME_OFF + 16u;
    } else {
        memset((void *)s_cb->acID, 0, sizeof(s_cb->acID));
        memcpy((void *)s_cb->acID, "SEGGER RTT", 10);
        s_cb->MaxNumUpBuffers   = 2;
        s_cb->MaxNumDownBuffers = 1;
        desc_fill(&s_cb->aUp[ELAB_RTT_UP_LOG], ELAB_RTT_BASE + ELAB_RTT_NAME_OFF,
                  ELAB_RTT_BASE + ELAB_RTT_UP0_OFF, ELAB_RTT_UP0_SZ);
        desc_fill(&s_cb->aUp[ELAB_RTT_UP_EVT], ELAB_RTT_BASE + ELAB_RTT_NAME_OFF + 8u,
                  ELAB_RTT_BASE + ELAB_RTT_UP1_OFF, ELAB_RTT_UP1_SZ);
        desc_fill(&s_cb->aDown[ELAB_RTT_DN_CMD], ELAB_RTT_BASE + ELAB_RTT_NAME_OFF + 16u,
                  ELAB_RTT_BASE + ELAB_RTT_DN0_OFF, ELAB_RTT_DN0_SZ);
        s_stat->log_dropped = 0u;
        s_stat->evt_dropped = 0u;
        s_stat->cmds        = 0u;
    }

    if (s_stat->magic != ELAB_RTT_STAT_MAGIC) {
        s_stat->magic = ELAB_RTT_STAT_MAGIC;
        s_stat->init_count = 0u;
    }
    s_stat->init_count = s_stat->init_count + 1u;
    s_stat->log_off = (uint32_t)(s_log_on ? 0u : 1u);

    s_ready = 1u;
    elab_irq_restore(primask);
}

uint8_t ElabRtt_Ready(void) { return s_ready; }
uint8_t ElabRtt_LogEnabled(void) { return (uint8_t)(s_ready && s_log_on); }

/* ══════════════════════════════════════════════════════════════════
 * 2b. 启动请求邮筒（APP → boot 的一次性意图）
 *
 * 场景：APP 里 `elab rtt send "ota"` → 写 `BOOT/YMOD` → 复位。
 * boot 起来读到它，就不再只开 2 秒窗口，而是长等待主机发 YMODEM ——
 * 人手操作"先复位再启动发送"的时序竞态就此消失。
 * 放 RAM（复位保留、掉电丢），不碰 Flash 寿命。
 * ══════════════════════════════════════════════════════════════════ */

static volatile uint32_t *mb_word(uint32_t i)
{
    return (volatile uint32_t *)(ELAB_RTT_BASE + ELAB_RTT_MB_OFF) + i;
}

void ElabRtt_RequestBoot(uint32_t what)
{
    uint32_t primask = elab_irq_save();
    *mb_word(1) = what;                     /* 先写值，再发布 magic */
    ELAB_RTT_BARRIER();
    *mb_word(0) = ELAB_RTT_MB_MAGIC;
    elab_irq_restore(primask);
}

uint32_t ElabRtt_TakeBootRequest(void)
{
    uint32_t magic, what;
    uint32_t primask = elab_irq_save();
    magic = *mb_word(0);
    what  = *mb_word(1);
    *mb_word(0) = ELAB_RTT_MB_NONE;         /* 读一次就消费 */
    *mb_word(1) = ELAB_RTT_MB_NONE;
    elab_irq_restore(primask);
    return (magic == ELAB_RTT_MB_MAGIC) ? what : ELAB_RTT_MB_NONE;
}

/* ══════════════════════════════════════════════════════════════════
 * 3. 上行写入
 * ══════════════════════════════════════════════════════════════════ */

static ElabRttDesc *up_desc(int ch)
{
    if (ch != ELAB_RTT_UP_LOG && ch != ELAB_RTT_UP_EVT) {
        return 0;
    }
    return &s_cb->aUp[ch];
}

uint32_t ElabRtt_Free(int ch)
{
    ElabRttDesc *d = up_desc(ch);
    uint32_t sz, wr, rd, used;
    if (d == 0 || d->pBuffer == 0u || d->Size < 2u) {
        return 0u;
    }
    sz = d->Size;
    wr = d->WrOff;
    rd = d->RdOff;
    if (wr >= sz || rd >= sz) {
        return 0u;                       /* 描述符被写坏：宁可报 0 也别乱写 */
    }
    used = (wr >= rd) ? (wr - rd) : (wr + sz - rd);
    return (used >= sz) ? 0u : (sz - used - 1u);
}

uint32_t ElabRtt_Write(int ch, const void *data, uint32_t len)
{
    ElabRttDesc *d;
    uint32_t sz, wr, rd, used, freeb, pos, done = 0u;
    const uint8_t *p = (const uint8_t *)data;
    uint8_t *buf;
    uint32_t primask;

    if (!s_ready || data == 0 || len == 0u) {
        return 0u;
    }
    if (ch == ELAB_RTT_UP_LOG && !s_log_on) {
        return len;                      /* 关掉镜像：当作已消费，不计数丢包 */
    }
    if (ch == ELAB_RTT_UP_EVT && !s_evt_on) {
        return len;
    }
    d = up_desc(ch);
    if (d == 0 || d->pBuffer == 0u || d->Size < 2u) {
        return 0u;
    }

    buf = (uint8_t *)d->pBuffer;
    sz = d->Size;

    primask = elab_irq_save();
    wr = d->WrOff;
    rd = d->RdOff;                       /* 主机写；这里只读一次，避免边读边变 */
    if (wr >= sz) { wr = 0u; }           /* 防御：主机没初始化过就写 */
    if (rd >= sz) { rd = 0u; }
    used = (wr >= rd) ? (wr - rd) : (wr + sz - rd);
    freeb = (used >= sz) ? 0u : (sz - used - 1u);

    if (len > freeb) {
        if (ch == ELAB_RTT_UP_LOG) {
            s_stat->log_dropped = s_stat->log_dropped + (len - freeb);
        } else {
            s_stat->evt_dropped = s_stat->evt_dropped + (len - freeb);
        }
        len = freeb;                     /* 满则丢新，保住已排队未读的完整性 */
    }

    pos = wr;
    while (done < len) {
        uint32_t n = sz - pos;
        if (n > (len - done)) {
            n = len - done;
        }
        memcpy(buf + pos, p + done, n);
        pos = (pos + n) % sz;
        done += n;
    }
    if (done > 0u) {
        ELAB_RTT_BARRIER();              /* 数据落地后再发布写指针 */
        d->WrOff = pos;
    }
    elab_irq_restore(primask);
    return done;
}

uint32_t ElabRtt_WriteStr(int ch, const char *s)
{
    if (s == 0) {
        return 0u;
    }
    return ElabRtt_Write(ch, s, (uint32_t)strlen(s));
}

/* ── 最小格式化（不依赖 newlib vsnprintf，见文件头注释）──────────── */

typedef struct {
    char    *buf;
    uint32_t cap;
    uint32_t n;
} RttSink;

static void sink_ch(RttSink *s, char c)
{
    if (s->n + 1u < s->cap) {
        s->buf[s->n++] = c;
    }
}

static void sink_str(RttSink *s, const char *p)
{
    while (p != 0 && *p != '\0') {
        sink_ch(s, *p++);
    }
}

static void sink_u32(RttSink *s, uint32_t v, uint32_t base, uint8_t upper,
                     uint32_t width, char pad, uint8_t left, uint8_t neg)
{
    char tmp[12];
    uint8_t k = 0;
    uint32_t body, fill;

    if (v == 0u) {
        tmp[k++] = '0';
    }
    while (v > 0u) {
        uint32_t d = v % base;
        char c;
        if (d < 10u) {
            c = (char)('0' + (char)d);
        } else {
            c = (char)((char)(upper ? 'A' : 'a') + (char)(d - 10u));
        }
        tmp[k++] = c;
        v /= base;
    }
    /* 负号占一个字符宽度，与人读 printf 的直觉一致 */
    body = (uint32_t)k + (neg ? 1u : 0u);
    fill = (width > body) ? (width - body) : 0u;

    if (!left && pad == ' ') {
        while (fill-- > 0u) { sink_ch(s, ' '); }
    }
    if (neg) {
        sink_ch(s, '-');
    }
    if (!left && pad == '0') {
        while (fill-- > 0u) { sink_ch(s, '0'); }
    }
    while (k > 0u) {
        sink_ch(s, tmp[--k]);
    }
    if (left) {
        while (fill-- > 0u) { sink_ch(s, ' '); }
    }
}

uint32_t ElabRtt_Printf(int ch, const char *fmt, ...)
{
    char buf[192];
    RttSink s;
    va_list ap;

    if (fmt == 0) {
        return 0u;
    }
    s.buf = buf;
    s.cap = (uint32_t)sizeof(buf);
    s.n = 0u;

    va_start(ap, fmt);
    while (*fmt != '\0') {
        char pad = ' ';
        uint32_t width = 0u;
        uint8_t left = 0u;
        char conv;

        if (*fmt != '%') {
            sink_ch(&s, *fmt++);
            continue;
        }
        fmt++;                                   /* 跳过 '%' */
        if (*fmt == '%') {
            sink_ch(&s, '%');
            fmt++;
            continue;
        }
        if (*fmt == '-') { left = 1u; fmt++; }
        if (*fmt == '0') { pad = '0'; fmt++; }
        while (*fmt >= '0' && *fmt <= '9') {
            width = width * 10u + (uint32_t)(*fmt - '0');
            fmt++;
        }
        while (*fmt == 'l' || *fmt == 'h') { fmt++; }  /* 长度修饰：本平台都是 32 位 */
        conv = *fmt;
        if (conv == '\0') {
            break;
        }
        fmt++;

        if (conv == 's') {
            const char *p = va_arg(ap, const char *);
            uint32_t len = (p != 0) ? (uint32_t)strlen(p) : 0u;
            sink_str(&s, (p != 0) ? p : "(null)");
            if (width > len && !left) {
                /* 简化处理：字符串右对齐补空格，够 info 用 */
            }
        } else if (conv == 'c') {
            sink_ch(&s, (char)va_arg(ap, int));
        } else if (conv == 'd' || conv == 'i') {
            int32_t v = va_arg(ap, int32_t);
            if (v < 0) {
                sink_u32(&s, (uint32_t)(-(v + 1)) + 1u, 10u, 0u, width, pad, left, 1u);
            } else {
                sink_u32(&s, (uint32_t)v, 10u, 0u, width, pad, left, 0u);
            }
        } else if (conv == 'u') {
            sink_u32(&s, va_arg(ap, uint32_t), 10u, 0u, width, pad, left, 0u);
        } else if (conv == 'x' || conv == 'X') {
            sink_u32(&s, va_arg(ap, uint32_t), 16u,
                     (uint8_t)(conv == 'X'), width, pad, left, 0u);
        } else {
            sink_ch(&s, conv);                   /* 不认识的转换：原样输出，别静默吞掉 */
        }
    }
    va_end(ap);

    return ElabRtt_Write(ch, buf, s.n);
}

/* ══════════════════════════════════════════════════════════════════
 * 4. 下行命令
 * ══════════════════════════════════════════════════════════════════ */

__attribute__((weak)) int ElabRtt_OnCommand(const char *line)
{
    (void)line;
    return 0;
}

__attribute__((weak)) int ElabRtt_Reset(void)
{
    return 0;                            /* 业务没实现：如实回 "unsupported" */
}

__attribute__((weak)) uint32_t ElabRtt_UptimeMs(void)
{
    return 0u;
}

static uint8_t str_eq(const char *a, const char *b)
{
    while (*a && *b && *a == *b) {
        a++;
        b++;
    }
    return (uint8_t)(*a == '\0' && *b == '\0');
}

static uint8_t starts_with(const char *s, const char *p)
{
    while (*p) {
        if (*s++ != *p++) {
            return 0u;
        }
    }
    return 1u;
}

static void reply_stat(void)
{
    ElabRttDesc *lg = &s_cb->aUp[ELAB_RTT_UP_LOG];
    ElabRttDesc *ev = &s_cb->aUp[ELAB_RTT_UP_EVT];
    ElabRttDesc *cm = &s_cb->aDown[ELAB_RTT_DN_CMD];

    ElabRtt_Printf(ELAB_RTT_UP_LOG,
                   "[stat] up=%lums init=%lu cmds=%lu log_ovf=%lu evt_ovf=%lu log=%s\r\n",
                   (unsigned long)ElabRtt_UptimeMs(),
                   (unsigned long)s_stat->init_count,
                   (unsigned long)s_stat->cmds,
                   (unsigned long)s_stat->log_dropped,
                   (unsigned long)s_stat->evt_dropped,
                   s_log_on ? "on" : "off");
    /* used 用 (wr-rd)%size 的等价写法，避免 0 时出现 size */
    ElabRtt_Printf(ELAB_RTT_UP_LOG, "[stat] log=%lu/%lu evt=%lu/%lu cmd=%lu/%lu\r\n",
                   (unsigned long)((lg->WrOff >= lg->RdOff)
                                       ? (lg->WrOff - lg->RdOff)
                                       : (lg->WrOff + lg->Size - lg->RdOff)),
                   (unsigned long)lg->Size,
                   (unsigned long)((ev->WrOff >= ev->RdOff)
                                       ? (ev->WrOff - ev->RdOff)
                                       : (ev->WrOff + ev->Size - ev->RdOff)),
                   (unsigned long)ev->Size,
                   (unsigned long)((cm->WrOff >= cm->RdOff)
                                       ? (cm->WrOff - cm->RdOff)
                                       : (cm->WrOff + cm->Size - cm->RdOff)),
                   (unsigned long)cm->Size);
}

static void handle_line(char *line)
{
    /* 去掉尾部空白（主机可能发 \r\n 或只发 \n） */
    int n = (int)strlen(line);
    while (n > 0 && (line[n - 1] == ' ' || line[n - 1] == '\t')) {
        line[--n] = '\0';
    }
    if (n == 0) {
        return;
    }
    s_stat->cmds = s_stat->cmds + 1u;

    if (str_eq(line, "ping")) {
        ElabRtt_Printf(ELAB_RTT_UP_LOG, "[rtt] pong %lu\r\n",
                       (unsigned long)ElabRtt_UptimeMs());
        return;
    }
    if (str_eq(line, "stat") || str_eq(line, "stats")) {
        reply_stat();
        return;
    }
    if (str_eq(line, "log on") || str_eq(line, "log 1")) {
        s_log_on = 1u;
        s_stat->log_off = 0u;
        ElabRtt_WriteStr(ELAB_RTT_UP_LOG, "[rtt] log=on\r\n");
        return;
    }
    if (str_eq(line, "log off") || str_eq(line, "log 0")) {
        /* 先把应答打出去再关，否则人以为命令没生效 */
        ElabRtt_WriteStr(ELAB_RTT_UP_LOG, "[rtt] log=off (rtt only; uart unaffected)\r\n");
        s_log_on = 0u;
        s_stat->log_off = 1u;
        return;
    }
    if (str_eq(line, "evt on") || str_eq(line, "evt 1")) {
        s_evt_on = 1u;
        ElabRtt_WriteStr(ELAB_RTT_UP_LOG, "[rtt] evt=on\r\n");
        return;
    }
    if (str_eq(line, "evt off") || str_eq(line, "evt 0")) {
        ElabRtt_WriteStr(ELAB_RTT_UP_LOG, "[rtt] evt=off\r\n");
        s_evt_on = 0u;
        return;
    }
    if (str_eq(line, "reset") || str_eq(line, "reboot")) {
        if (ElabRtt_Reset()) {
            return;                      /* 已复位，走不到这里 */
        }
        ElabRtt_WriteStr(ELAB_RTT_UP_LOG, "[rtt] reset unsupported\r\n");
        return;
    }
    if (str_eq(line, "help") || str_eq(line, "?")) {
        ElabRtt_WriteStr(ELAB_RTT_UP_LOG,
                         "[rtt] builtin: ping | stat | log on|off | evt on|off | reset\r\n");
        return;
    }
    if (ElabRtt_OnCommand(line)) {
        return;
    }
    if (starts_with(line, "ota") || starts_with(line, "led") || starts_with(line, "info")) {
        /* 业务命令未注册时不要装作成功 */
        ElabRtt_Printf(ELAB_RTT_UP_LOG, "[rtt] err not-registered: %s\r\n", line);
        return;
    }
    ElabRtt_Printf(ELAB_RTT_UP_LOG, "[rtt] err unknown: %s (try help)\r\n", line);
}

uint32_t ElabRtt_Poll(void)
{
    static char line[64];
    static uint8_t n = 0;
    static uint8_t overflow = 0;

    ElabRttDesc *d = &s_cb->aDown[ELAB_RTT_DN_CMD];
    uint32_t sz, wr, rd, pending, handled = 0u;
    uint8_t c;

    if (!s_ready || d->pBuffer == 0u || d->Size < 2u) {
        return 0u;
    }
    sz = d->Size;
    wr = d->WrOff;                       /* 主机写 */
    rd = d->RdOff;                       /* 本函数写 */
    if (wr >= sz) { wr = 0u; }
    if (rd >= sz) { rd = 0u; }
    pending = (wr >= rd) ? (wr - rd) : (wr + sz - rd);
    if (pending == 0u) {
        return 0u;
    }

    while (pending-- > 0u) {
        c = ((const uint8_t *)d->pBuffer)[rd];
        rd = (rd + 1u) % sz;

        if (c == '\r' || c == '\n') {
            if (n > 0u && !overflow) {
                line[n] = '\0';
                /* ★ 读指针必须在**执行回调之前**提交。
                   回调完全可能一去不回：`ota` / `reset` 直接 NVIC_SystemReset。
                   早先把 ``d->RdOff = rd`` 放在整个循环之后，复位后这条命令
                   仍在 down 缓冲里（RdOff 没前进）→ 每次上电重新投递 →
                   实测死循环：APP 消费 "ota" → 复位 → boot 进 30s 窗口 →
                   跳回 APP → 又消费 "ota" …… 串口上只看得到无穷的
                   "RTT request: long YMODEM listen"，传什么都传不完。
                   "先确认收到，再执行" 也是 shell/消息队列的通用纪律。 */
                ELAB_RTT_BARRIER();
                d->RdOff = rd;
                handle_line(line);           /* 可能不返回（复位） */
                handled++;
            }
            n = 0u;
            overflow = 0u;
            continue;
        }
        if (n + 1u < sizeof(line) && !overflow) {
            line[n++] = (char)c;
        } else {
            overflow = 1u;               /* 超长命令整条丢弃，避免半条执行 */
        }
    }
    ELAB_RTT_BARRIER();
    d->RdOff = rd;                       /* 一次性回写，减少主机读到半状态的机会 */
    return handled;
}
