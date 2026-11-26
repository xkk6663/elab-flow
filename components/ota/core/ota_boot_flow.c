/**
 * @file    ota_boot_flow.c
 * @brief   Bootloader 升级流程场景层（芯片无关，从源工程 User/boot.c 提升）
 *
 * ★ 移植纪律：流程/时序/日志关键字与源工程 boot.c 逐段对应，不增删状态。
 *   与源工程的差异只有三类（均为"配置面"，见移植方案 §3.2）：
 *   ① 擦除改走 OtaFlashHal_EraseRange(start, end)（F4 扇区对齐语义在 port 内实现）
 *   ② 芯片相关 Jump_ToApp 抽到 port 的 OtaJump_ToApp(app_addr)
 *   ③ G_* 全局变量收编为本文件内部静态态
 *
 * ★★ 双槽 A/B Bank 扩展（OTA_双槽回滚技术方案 §4，全部 #if OTA_SLOT_COUNT > 1）：
 *   - 单槽芯片（芯片 yaml 无 slots:）所有双槽分支编译剔除，行为与回归基准逐字一致；
 *   - 传输目标 = INACTIVE 槽（ACTIVE 全程不动 = 回滚资本），boot 自选、协议零改动；
 *   - 完成时：active 翻转到新槽 + pending=新槽 + trial=3 → 复位；
 *   - 试运行 boot：trial 先减并落盘、再跳（时序红线，§4.2）；耗尽 → ROLLBACK 回老槽；
 *   - metadata type 0x02（§9.2）：新固件 semver 下发 + 防回滚（只管写坏的方向）。
 */

#include <stdio.h>
#include "ota_boot_flow.h"
#include "ota_protocol.h"
#include "ota_flash_store.h"
#include "ota_offset.h"
#include "ota_upgrade_state.h"
#include "ota_crc32.h"
#include "ota_transport.h"
#include "ota_flash_hal.h"
#include "ota_boot_port.h"      /* OtaJump_ToApp / OtaKey_IsPressed / OtaDelay_Ms / OtaSystemReset */
#include "ota_bank.h"           /* OTA_SLOT_COUNT 缺省 1；双槽 API 自带条件编译 */
#include "ota_ymodem.h"         /* 备用收固件通道：通用工具能直发（不改原协议） */

/* ============================================================
 * 内部态（源工程 main.c 的 G_* 全局，此处收编）
 * ============================================================ */

static uint8_t  s_RxBuffer[PACKET_SIZE];
static uint16_t s_RxCounter;
static uint32_t s_RunningCRC;
static uint32_t s_FlashWriteOffset;
/* M5.3：主机下发的预期 CRC（元数据帧 seq=0xFF 携带）。0 = 未下发（legacy
   语义：完成时不比对，维持源工程无条件 SUCCESS 行为——AT32 老板子零回归）。 */
static uint32_t s_ExpectedCRC;

/* ★ 双槽态（单槽编译剔除） */
#if OTA_SLOT_COUNT > 1
static OtaBankRecord s_BankRec;     /* 上电 Bank_Get 读一次，全程同步维护 */
static uint8_t  s_TargetSlot;       /* 本次传输目标槽（INACTIVE 槽） */
static uint8_t  s_IncomingVer[3];   /* metadata type 0x02 下发的新固件 semver */
static uint8_t  s_HaveIncomingVer;
#endif

static FrameParser s_Parser;

/* ============================================================
 * 目标区寻址（单槽 = APP 区宏；双槽 = 目标槽地址/大小）
 * ============================================================ */

static uint32_t Target_Addr(void)
{
#if OTA_SLOT_COUNT > 1
    return Bank_SlotAddr(s_TargetSlot);
#else
    return APP_START_ADDRESS;
#endif
}

static uint32_t Target_Size(void)
{
#if OTA_SLOT_COUNT > 1
    return Bank_SlotSize(s_TargetSlot);
#else
    return APP_SIZE;
#endif
}

/**
 * ★ 双槽 §4.2：跳转目标运行时化。
 * 单槽 = APP_START_ADDRESS（编译期常量，行为不变）；
 * 双槽 = bank 记录的 ACTIVE 槽地址。
 */
static uint32_t ota_app_start(void)
{
#if OTA_SLOT_COUNT > 1
    Bank_Get(&s_BankRec);           /* 读侧自带损坏回落（active=槽0） */
    return Bank_ActiveAddr(&s_BankRec);
#else
    return APP_START_ADDRESS;
#endif
}

#if OTA_SLOT_COUNT > 1
/** semver 3B 比较：-1/0/1（防回滚判据用，方案 §9.2） */
static int ota_ver_cmp(const uint8_t *a, const uint8_t *b)
{
    for (int i = 0; i < 3; i++) {
        if (a[i] != b[i]) {
            return (a[i] < b[i]) ? -1 : 1;
        }
    }
    return 0;
}

/**
 * ★ 双槽 §4.2 试运行决策（不返回）：
 *   trial 先减一并落盘 → trial>0 跳 pending 槽；trial==0 → ROLLBACK 回老槽。
 *   ★ 时序红线：必须先递减落盘、再跳转。若先跳后记，坏固件挂死在早期时
 *   计数器永远不减 → 死循环在坏固件里 = 变砖。
 */
static void Boot_HandlePendingJump(OtaBankRecord *rec)
{
    if (rec->trial > 0) {
        rec->trial--;
    }
    Bank_Set(rec, STATE_RUNNING);               /* 先减后落盘 */

    if (rec->trial == 0) {
        uint8_t failed = rec->pending;
        rec->active  = (uint8_t)(1u - failed);  /* 回老槽（INACTIVE 槽全程未动） */
        rec->pending = OTA_BANK_PENDING_NONE;
        rec->trial   = 0;
        Bank_Set(rec, STATE_RUNNING);           /* 回滚记录落盘 */
        printf("\r\n=== ROLLBACK: bank%u failed trial, back to bank%u ===\r\n",
               failed, rec->active);
        printf("Rolling back, jumping to bank%u...\r\n", rec->active);
        OtaJump_ToApp(Bank_SlotAddr(rec->active));
        while (1) { /* 不可达 */ }
    }

    printf("\r\n=== Trial boot: bank%u trial=%u, jumping... ===\r\n",
           rec->pending, rec->trial);
    OtaJump_ToApp(Bank_SlotAddr(rec->pending));
    while (1) { /* 不可达 */ }
}
#endif /* OTA_SLOT_COUNT > 1 */

/* ============================================================
 * 启动流程
 * ============================================================ */

void OtaBootFlow_Init(void)
{
    s_RxCounter = 0;
    s_RunningCRC = 0;
    s_FlashWriteOffset = 0;
    Protocol_Parser_Init(&s_Parser);
#if OTA_SLOT_COUNT > 1
    s_HaveIncomingVer = 0;
#endif
}

static void Boot_EraseAppAndReset(void)
{
#if OTA_SLOT_COUNT > 1
    /* 双槽：只擦 INACTIVE 槽（ACTIVE 槽全程不动 = 回滚资本），无缝覆盖 app 区 */
    s_TargetSlot = (uint8_t)(1u - s_BankRec.active);
    printf("Erase target bank%u @0x%08lX (%luK)...\r\n",
           s_TargetSlot, (unsigned long)Bank_SlotAddr(s_TargetSlot),
           (unsigned long)(Bank_SlotSize(s_TargetSlot) / 1024));
    /* ★ 整片语义（EraseRangeFull）：start 所在擦除单元一并擦除。
       2026-10-08 实弹教训：原走向上对齐的 EraseRange，目标槽第一个单元
       （S4，含 Reset 向量）永不擦 → 0xFFFFFFFF 劫持按位与空操作 → 坏固件复活。 */
    OtaFlashHal_EraseRangeFull(Bank_SlotAddr(s_TargetSlot),
                               Bank_SlotAddr(s_TargetSlot) + Bank_SlotSize(s_TargetSlot));
#else
    /* 源工程：My_Flash_Erase(APP_START_ADDRESS, APP_PAGE_COUNT) —— 整片语义：
       擦除 [APP_START, APP_START+APP_SIZE) 覆盖的全部擦除单元（含起始单元） */
    OtaFlashHal_EraseRangeFull(APP_START_ADDRESS, APP_START_ADDRESS + APP_SIZE);
#endif
    OFFSET_Init();
    UPGRADE_SetState(STATE_UPGRADING);
#if OTA_SLOT_COUNT > 1
    /* 落传输意图（真正 trial=3 在完成时写；Bank_Set 擦扇区时恢复 UPGRADING 状态字） */
    s_BankRec.pending = s_TargetSlot;
    s_BankRec.trial = 0;
    Bank_Set(&s_BankRec, STATE_UPGRADING);
    s_HaveIncomingVer = 0;
#endif
    s_RunningCRC = CRC32_Start();
    s_ExpectedCRC = 0;  /* 新一轮升级：预期 CRC 由主机重发（元数据帧） */
}

/**
 * @brief YMODEM 备用入口：收一个文件 → 落槽 → 记状态 → 复位（成功不返回）
 *
 * ★ 与帧协议路径**共用同一套完成语义**（状态字 / bank 记录 / OFFSET 清零 /
 *   复位时机），差别只在"字节从哪来、怎么校验"。分叉一套完成逻辑会让同一块
 *   Flash 出现两套判据 —— 一条路说成功、另一条说没升，是最难查的一类事故。
 *
 * @param first 调用方已读到的包头首字节（SOH/STX）
 */
static void Boot_TryYmodem(uint8_t first)
{
    OtaYmodemResult r;
    uint32_t dst;
    uint32_t cap;

#if OTA_SLOT_COUNT > 1
    /* ★ YMODEM = 救砖/通用工具通道：**直写当前 ACTIVE 槽**，写完在同址运行。
     *
     * 为什么不写 INACTIVE 槽（与私有帧协议相反）：
     *   双槽要求"每个槽各有一份按各自地址链接的 bin"。本工程只产出一份
     *   （链接在 0x08010000）。把它写进槽 B(0x08040000) 再跳过去，槽 B 的
     *   向量表里 Reset_Handler 仍是绝对的 0x0801xxxx —— 实测复现：CPU 一头
     *   扎回槽 A 跑老固件，pc 落在槽 A 内部，串口照常有心跳。**"升级成功"
     *   其实是假的**，比失败危险得多。
     *   所以这里先落一个硬判据（见下方 reset 向量检查），并且只做"同址覆盖"
     *   —— YMODEM 没有续传、没有试运行、没有回滚资本，直写是它唯一诚实的语义。
     */
    Bank_Get(&s_BankRec);                              /* 上电未读过，先取一次 */
    s_TargetSlot = s_BankRec.active;
#endif
    dst = Target_Addr();
    cap = Target_Size();

    printf("\r\n=== YMODEM receive (target 0x%08lX, cap %luK) ===\r\n",
           (unsigned long)dst, (unsigned long)(cap / 1024));

    if (!OtaYmodem_Receive(g_Transport, dst, cap, first, 3000u, &r)) {
        /* 失败一律回到帧协议主循环：不清状态、不复位、不动 ACTIVE 槽 */
        printf("=== YMODEM failed (err=%u, written=%lu/%lu), back to frame protocol ===\r\n",
               (unsigned)r.err, (unsigned long)r.written, (unsigned long)r.size);
        /* 把人需要知道的下一步说清楚：这些错误码各自意味着完全不同的处置 */
        switch (r.err) {
        case OTA_YMODEM_ERR_IMAGE:
            printf("    image is linked for another slot — build one for 0x%08lX\r\n",
                   (unsigned long)dst);
            break;
        case OTA_YMODEM_ERR_VERIFY:
            printf("    flash read-back mismatched — the part may be worn; "
                   "send again, or erase+fulla-flash from debugger\r\n");
            break;
        case OTA_YMODEM_ERR_SIZE:
            printf("    file too large for this slot (%lu > %lu)\r\n",
                   (unsigned long)r.size, (unsigned long)cap);
            break;
        default:
            break;
        }
        return;
    }

    /* 启动可行性判据：Reset 向量必须落在**刚写的这个槽**内。
     * 落不进去 = 这份 bin 不是按本槽地址链接的，跳过去只会跑另一槽的代码。
     * 宁可当场拒绝（保留旧状态，人还能重发），也不留一个假成功。 */
    {
        uint32_t rv = *(const volatile uint32_t *)(dst + 4u);
        if (rv < dst || rv >= dst + cap) {
            printf("=== YMODEM REJECT: reset vector 0x%08lX outside 0x%08lX..0x%08lX ===\r\n",
                   (unsigned long)rv, (unsigned long)dst, (unsigned long)(dst + cap));
            printf("    this image is linked for another slot; build one for this address\r\n");
            return;
        }
    }

    printf("=== YMODEM done: %s, %lu bytes, CRC32 0x%08lX (verified=%u, readback 0x%08lX) ===\r\n",
           r.name, (unsigned long)r.written, (unsigned long)r.crc32,
           (unsigned)r.verified, (unsigned long)r.verify_crc32);
    /* 把"花在 Flash 上多少毫秒"直接报出来：吞吐不满意时，第一件事就是分清
       "串口慢"还是"Flash 慢"。115200 下 1K 包线上时间 89ms，若 flash_ms/包
       远小于 (实测 ACK 延迟 - 89ms)，那瓶颈就不在编程。 */
    printf("[ymodem] flash time: %lu ms (%lu bytes, %lu B/ms)\r\n",
           (unsigned long)r.flash_ms, (unsigned long)r.written,
           (unsigned long)(r.flash_ms ? (r.written / r.flash_ms) : 0u));
    OFFSET_Init();          /* YMODEM 不做续传：清偏移，下次仍从 0 开始 */
#if OTA_SLOT_COUNT > 1
    /* 直写 ACTIVE：不置 pending/trial（那是试运行语义，YMODEM 不参与），
       只把 bank 记录刷成"active=本槽、无 pending"，复位后直接跑新固件。 */
    s_BankRec.active  = s_TargetSlot;
    s_BankRec.pending = OTA_BANK_PENDING_NONE;
    s_BankRec.trial   = 0;
    /* 前面刚用 WritePacket 写过整片 Flash，SR 里可能残留 PGPERR/PGSERR：
       不清掉的话下面写 bank 记录会走 HAL_FLASH_Program 的早退分支，静默丢写
       （表现为"YMODEM done"打出来了，复位后状态区还是 0xFFFFFFFF）。 */
    OtaFlashHal_ClearFlags();
    Bank_Set(&s_BankRec, STATE_RUNNING);
    UPGRADE_SetState(STATE_RUNNING);
    printf("Bank: active=%u pending=none (YMODEM direct-write, no rollback)\r\n",
           (unsigned)s_BankRec.active);
#else
    UPGRADE_SetState(STATE_RUNNING);
#endif
    printf("Reset to run APP.\r\n");
    OtaDelay_Ms(50);        /* 排空 UART，避免最后一行被复位截断 */
    OtaSystemReset();
    while (1) { /* 不可达 */ }
}

void OtaBootFlow_EnterYmodem(void)
{
#if OTA_SLOT_COUNT > 1
    /* 与上电路径同源：ACTIVE 槽就是落点，别在两条入口里各判一次 */
    Bank_Get(&s_BankRec);
    s_TargetSlot = s_BankRec.active;
#endif
    Boot_TryYmodem(0);      /* first=0：自己先发 'C' 再等头包 */
}

/**
 * @brief 2 秒升级邀请窗口（RUNNING 分支用）
 *
 * 返回 1 = 收到私有帧协议的触发信号（调用方去擦除并进主循环）；
 * 返回 0 = 窗口内无人应答（调用方跳 APP）。
 * YMODEM 成功时 Boot_TryYmodem 内部复位，不会返回。
 *
 * ★ 擦片（状态区全 0xFF）同样会走到这里：FlashStore_ReadRange 的缺省值就是
 *   STATE_RUNNING，所以"全 0xFF"读出来就是 RUNNING，走的是本分支。
 *   default 分支只兜"写了非法值"这种真损坏，不需要再开一次窗口。
 */
/**
 * @brief 读一次输入：按键 / 私有帧协议触发 / YMODEM 包头
 *
 * 抽出来是因为邀请窗口出现了两种时长（2 秒常规、30 秒 RTT 预约），
 * 两份重复的字节分派逻辑迟早会分叉 —— 一处认 SOH、一处忘了认，就会变成
 * "某种入口下 YMODEM 永远进不去"。
 *
 * @return 1 = 收到私有帧协议触发（调用方去擦除并进主循环）
 */
static uint8_t Boot_PollInput(void)
{
    uint8_t detected = OtaKey_IsPressed();
    if (!detected && g_Transport->available() > 0) {
        uint8_t byte;
        /* 清空 RX 缓冲区，直到遇到 '!'、帧头 0xAA 或 YMODEM 包头 */
        while (g_Transport->available() > 0) {
            g_Transport->read(&byte);
            if (byte == '!' || byte == 0xAA) {
                detected = 1;
                break;
            }
            if (byte == 0x01 || byte == 0x02) {   /* SOH / STX */
                Boot_TryYmodem(byte);             /* 成功不返回 */
                break;                            /* 失败：回帧协议 */
            }
        }
    }
    return detected;
}

/** RTT 预约的"长等待 YMODEM"标记（与 components/rtt 的邮筒常量一致） */
#define BOOT_MB_YMODEM 0x594D4F44ul

/*: 上电默认邀请窗口：只够"人正好在按复位并已点开始发送"。 */
#define OTA_BOOT_SHORT_WAIT_MS   2000

/*: RTT `ota` 命令预约后的窗口：**上限**，见到第一个字节立刻结束。
 *
 *  60s 的由来（实测）：`elab rtt send "ota"` 这条命令自身要 ~5s（起停 openocd
 *  + 停核读 + 回显），人再切一条命令起 `xfer send` 又是几秒；30s 版本实测
 *  出现过"探针连上去时窗口刚好走完，只能干等 100s 超时"。
 *  加长**没有代价**：窗口一收到 SOH/STX 就返回，真发数据时一秒都不多等；
 *  代价只有"点了 ota 却没发文件时，这次上电多等 55s 才进 APP"。 */
#define OTA_BOOT_YMODEM_WAIT_MS  60000

/**
 * @brief 取启动请求（弱引用：没接 rtt 组件时链接为 0，本函数返回 0）
 *
 * 为什么用弱符号而不是 include：ota 是不依赖 rtt 的通用组件（AT32/STM32F1
 * 都可能不用 RTT），硬依赖会让它在别的工程里必须多接一个组件。
 */
static uint32_t Boot_TakeRttRequest(void)
{
    extern uint32_t ElabRtt_TakeBootRequest(void) __attribute__((weak));
    if (ElabRtt_TakeBootRequest == 0) {
        return 0u;
    }
    return ElabRtt_TakeBootRequest();
}

/**
 * @brief 2 秒升级邀请窗口（RTT 预约时为 30 秒）
 *
 * 返回 1 = 收到私有帧协议的触发信号（调用方去擦除并进主循环）；
 * 返回 0 = 窗口内无人应答（调用方跳 APP）。
 * YMODEM 成功时 Boot_TryYmodem 内部复位，不会返回。
 *
 * ★ 擦片（状态区全 0xFF）同样会走到这里：FlashStore_ReadRange 的缺省值就是
 *   STATE_RUNNING，所以"全 0xFF"读出来就是 RUNNING，走的是本分支。
 *   default 分支只兜"写了非法值"这种真损坏，不需要再开一次窗口。
 */
static uint8_t Boot_InviteWindow(void)
{
    /* ★ APP 里 `elab rtt send "ota"` 会写一个 BOOT/YMOD 邮筒再复位。
       读到它就把窗口拉到 30 秒：手工"先点复位、再去点发送"永远抢不过
       那 2 秒，而这不是使用者的问题，是入口设计的问题。 */
    uint8_t long_wait = (Boot_TakeRttRequest() == BOOT_MB_YMODEM) ? 1u : 0u;
    /* ★ 60 秒而不是 30 秒（2026-11-26 实测）：
       RTT 触发那条链路上，`elab rtt send "ota"` **自己**就要 ~30s
       （openocd 起停 + 停核轮询 + 回显窗口 + 关会话），等它退出、人再切到
       另一条命令起 `xfer send`，30 秒窗口已经所剩无几 —— 实测探针连上去时
       窗口刚好走完，只能干等 100s 超时。
       窗口长一点**没有代价**：Boot_PollInput 见到 SOH/STX 立刻返回，真有人
       发数据时一秒都不会多等；空等的代价只是"下次上电少 30s 进 APP"，
       而这本来就只在人明确点了 `ota` 的时候发生。 */
    const int total_ms = long_wait ? OTA_BOOT_YMODEM_WAIT_MS : OTA_BOOT_SHORT_WAIT_MS;

    printf("\r\n=== Bootloader Ready ===\r\n");
    if (long_wait) {
        printf("RTT request: long YMODEM listen for %ds (no need to race the window)\r\n",
               total_ms / 1000);
    } else {
        printf("Press KEY or send \"!!!!!\" within 2s to enter upgrade mode...\r\n");
    }
    /* ★ 提示语里**绝对不能出现字面 'C'**：主机侧的握手就是"看到 0x43 才发头包"，
       一句话里带个 'C' 会让我们在自己还没进接收循环时被喂进一个头包 ——
       实测表现是主机干等 200s、boot 已在跑却再也不应答。 */
    printf("(or start a YMODEM send now; boot is inviting)\r\n");

    for (int ms = 0; ms < total_ms; ms += 100) {
        OtaDelay_Ms(100);
        if ((ms % 300) == 0) {
            /* YMODEM 邀请：通用工具（sb / elab xfer send）只认这个 'C'。
               私有帧协议的主机会把它当噪声丢掉（收到后 reset_input_buffer），
               所以两条入口互不干扰。 */
            g_Transport->write('C');
        }
        if (long_wait && (ms % 5000) == 4900) {
            /* 长等待要让人知道还活着，否则 30 秒静默看起来就是死机 */
            printf("[boot] still listening: %ds left\r\n", (total_ms - ms) / 1000);
        }
        if (Boot_PollInput()) {
            return 1u;
        }
    }
    return 0u;
}

/**
 * @brief 邀请窗口命中后的共同收尾：擦 APP、清偏移、丢弃触发后的残留字节
 */
static void Boot_EnterUpgrade(void)
{
    printf("Signal detected, entering upgrade mode...\r\n");
    Boot_EraseAppAndReset();
    s_FlashWriteOffset = 0;
    {
        uint8_t dummy;
        while (g_Transport->available() > 0) {
            g_Transport->read(&dummy);
        }
    }
}

void OtaBootFlow_CheckState(void)
{
    UpgradeState state = UPGRADE_GetState();
    printf("\r\n=== Bootloader Start ===\r\n");
    printf("Current upgrade state: 0x%08lX\r\n", (unsigned long)state);

#if OTA_SLOT_COUNT > 1
    /* bank 记录读侧底线（§4.1）：损坏/无记录 → 默认 active=槽0，永不无法启动 */
    Bank_Get(&s_BankRec);
    s_TargetSlot = (s_BankRec.pending != OTA_BANK_PENDING_NONE)
                 ? s_BankRec.pending                       /* 续传沿用传输目标槽 */
                 : (uint8_t)(1u - s_BankRec.active);
    printf("Bank: active=%u pending=0x%02X trial=%u\r\n",
           s_BankRec.active, s_BankRec.pending, s_BankRec.trial);
#endif

    /* 清空 DMA 环形缓冲区，防止残留数据（如升级后的 'U' 字符）误触发升级 */
    uint8_t dummy;
    while (g_Transport->available() > 0) {
        g_Transport->read(&dummy);
    }

    switch (state) {

    case STATE_UPGRADE_READY:
        /* APP 请求升级：一次性擦除目标区，避免接收中阻塞 */
        printf("\r\n=== Upgrade requested. Erasing APP flash (%d pages)... ===\r\n",
               (int)(Target_Size() / 1024));
        Boot_EraseAppAndReset();
        printf("Erase done, ready to receive firmware.\r\n");
        break;

    case STATE_UPGRADE_SUCCESS:
#if OTA_SLOT_COUNT > 1
        /* 双槽：bank 已在完成时落盘（active=新槽,pending=新槽,trial=3）。
           本分支只兜"掉电落在 SUCCESS 状态字"的边缘态（此时 pending 可能
           还没写 → 回落跳 active 槽 = 老固件，安全）。 */
        printf("\r\n=== Upgrade verified OK ===\r\n");
        UPGRADE_SetState(STATE_RUNNING);
        if (s_BankRec.pending != OTA_BANK_PENDING_NONE) {
            Boot_HandlePendingJump(&s_BankRec);     /* 不返回 */
        }
        OtaJump_ToApp(ota_app_start());
#else
        /* 上次升级校验通过，跳转 APP */
        printf("\r\n=== Upgrade verified OK. Jumping to APP... ===\r\n");
        UPGRADE_SetState(STATE_RUNNING);
        OtaJump_ToApp(ota_app_start());
#endif
        break;

    case STATE_CRC_FAIL:
        printf("\r\n=== WARNING: Previous upgrade CRC failed! ===\r\n");
        printf("Press KEY or send \"!!!!!\" to retry upgrade...\r\n");
        while (1) {
            uint8_t detected = OtaKey_IsPressed();
            if (!detected && g_Transport->available() > 0) {
                uint8_t byte;
                g_Transport->read(&byte);
                detected = (byte == '!');
            }
            if (detected) {
                printf("Signal detected, erasing and restarting upgrade...\r\n");
                Boot_EraseAppAndReset();
                s_FlashWriteOffset = 0;
                break;
            }
        }
        break;

    case STATE_UPGRADING: {
        /* 断电续传：读已完成的页数，重算 CRC，擦除剩余区（F4 扇区对齐） */
        uint16_t done_pages;
        uint32_t done_bytes;
#if OTA_SLOT_COUNT > 1
        uint8_t rec_bank = 0xFF;
        done_pages = OFFSET_GetAt(&rec_bank);
        if (rec_bank != s_TargetSlot) {
            /* §4.4：offset 记录的 bank 与本次目标槽不符 → 宁全量重传不写穿 */
            done_pages = 0;
        }
#else
        done_pages = OFFSET_Get();
#endif
        done_bytes = (uint32_t)done_pages * 1024;

        if (done_pages > 0 && done_bytes <= Target_Size()) {
            printf("\r\n=== Resuming from page %u (%lu bytes already written) ===\r\n",
                   (unsigned)done_pages, (unsigned long)done_bytes);
            s_RunningCRC = CRC32_Start();
            s_RunningCRC = CRC32_Update(s_RunningCRC,
                                        (const uint8_t *)Target_Addr(), done_bytes);
            /* 擦除起点向上对齐到擦除单元边界（port 内实现）——
               done_bytes 所在单元的已写前段不能被抹掉 */
            OtaFlashHal_EraseRange(Target_Addr() + done_bytes,
                                   Target_Addr() + Target_Size());
            s_FlashWriteOffset = done_bytes;
        } else {
            printf("\r\n=== No valid resume point, starting fresh... ===\r\n");
            /* ★ 先给通用工具一个入口（2026-11-26 实测教训）。
               "状态还在 UPGRADING、却没有可续传的偏移" 通常意味着上次升级传到
               一半主机就跑了/掉电了。此时人手上可能只有 sb / elab xfer send ——
               若不给窗口，YMODEM 这条通道在**最需要它的时候恰好不存在**，
               只能拆机接调试器。实测就是这样卡住的：状态停在 0xA5A5A5A2，
               上电直接进私有协议主循环，串口只打 [alive]。
               窗口内收到 '!' 也照旧走私有协议（返回值不改变后续擦除路径）。 */
            (void)Boot_InviteWindow();
            Boot_EraseAppAndReset();
        }
        break;
    }

    case STATE_RUNNING:
#if OTA_SLOT_COUNT > 1
        if (s_BankRec.pending != OTA_BANK_PENDING_NONE) {
            /* 试运行（§4.2）：立即先减后跳，不走 2s 升级窗口 */
            Boot_HandlePendingJump(&s_BankRec);     /* 不返回 */
        }
#endif
        if (Boot_InviteWindow()) {
            Boot_EnterUpgrade();
            break;
        }
        printf("No upgrade request, jumping to APP...\r\n");
        OtaJump_ToApp(ota_app_start());
        break;
    default:
        /* ★ elab 健壮性补丁（场景层，非 core 功能改动）：
           工厂烧录场景下状态扇区可能残留非 0xFF 垃圾（f411 实测 0x08008000
           有脏数据），FlashStore_Read 只认「非 0xFF 即有效」→ 垃圾值透传，
           switch 落空 → 永不跳 APP。源工程隐含假设状态页干净（default=
           STATE_RUNNING），这里对齐该意图：擦净状态页 → 写 RUNNING → 跳转。 */
        printf("Invalid state 0x%08lX, resetting to RUNNING...\r\n",
               (unsigned long)state);
        OtaFlashHal_Unlock();
        OtaFlashHal_ClearFlags();
        OtaFlashHal_ErasePage(UPGRADE_STATE_ADDR);
        OtaFlashHal_Lock();
        UPGRADE_SetState(STATE_RUNNING);
        /* 状态区全 0xFF（擦片/工厂首启）本来就等于 RUNNING —— FlashStore_ReadRange
           的缺省值就是它，走的是上面的 STATE_RUNNING 分支，YMODEM 窗口自然可用。
           default 只兜"写了非法值"这种真损坏，这里不必再开一次窗口。 */
        printf("\r\n=== Bootloader Ready ===\r\n");
        printf("Press key or send \"!!!!!\" within 2s to enter upgrade mode...\r\n");
        OtaJump_ToApp(ota_app_start());
        break;
    }

    /* 初始化帧解析器，准备主循环收包（Jump_To_App 路径不会到达这里） */
    Protocol_Parser_Init(&s_Parser);
}

/* ============================================================
 * 主循环：协议解帧 → 提取载荷 → 满包写 Flash
 * ============================================================ */

void OtaBootFlow_ProcessRX(void)
{
    uint8_t byte;
    while (g_Transport->read(&byte)) {

        uint8_t result = Protocol_Parser_Feed(&s_Parser, byte);

        if (result == FRAME_CRC_ERROR) {
            /* CRC 校验失败 → 通知主机重传 */
            uint8_t pages = (uint8_t)(s_FlashWriteOffset / 1024);
            uint8_t param[3] = {1, s_Parser.seq, pages};  /* STATUS=1(ERR), SEQ, PAGES */
            Protocol_SendAck(g_Transport, RSP_ACK, param, 3);
            Protocol_Parser_Init(&s_Parser);
            continue;
        }

        if (result == FRAME_TYPE_DATA) {
            uint8_t frame_len = s_Parser.len;       /* 先保存帧信息，再复位 */
            uint8_t frame_seq = s_Parser.seq;       /* 帧序号用于 ACK */

            /* ── 元数据帧（seq=0xFF 保留，正常数据帧永不占用 0xFF）──────
             * type 0x01（M5.3）：[0x01][预期 CRC32 4B LE] —— 不写 flash、
             *   不推进 RunningCRC，CRC_FAIL 才有判据。
             * type 0x02（双槽 §9.2）：[0x02][镜像CRC32 4B][maj][min][pat]
             *   [build LE32] —— 新固件版本 + 防回滚判据。 */
            if (frame_seq == 0xFF) {
                uint8_t meta_ok = 0;
                uint32_t expect = 0;
                if (frame_len == 5 && s_Parser.data[0] == 0x01) {
                    expect = (uint32_t)s_Parser.data[1]
                           | ((uint32_t)s_Parser.data[2] << 8)
                           | ((uint32_t)s_Parser.data[3] << 16)
                           | ((uint32_t)s_Parser.data[4] << 24);
                    s_ExpectedCRC = expect;
                    meta_ok = 1;
                    printf("META EXPECTED_CRC: 0x%08lX\r\n",
                           (unsigned long)s_ExpectedCRC);
                }
#if OTA_SLOT_COUNT > 1
                else if (frame_len == 12 && s_Parser.data[0] == 0x02) {
                    uint8_t new_ver[3];
                    new_ver[0] = s_Parser.data[5];
                    new_ver[1] = s_Parser.data[6];
                    new_ver[2] = s_Parser.data[7];
                    /* 防回滚（§9.2）：只管写坏的方向 —— 新镜像 version <
                       ACTIVE 槽版本 → 拒收（active 版本未知 0.0.0 时放行）。
                       跑的方向不管：回滚落旧槽不受限。 */
                    const uint8_t *act = s_BankRec.ver[s_BankRec.active];
                    if ((act[0] | act[1] | act[2]) != 0 &&
                        ota_ver_cmp(new_ver, act) < 0) {
                        printf("META VERSION REJECT: %u.%u.%u < active %u.%u.%u\r\n",
                               new_ver[0], new_ver[1], new_ver[2],
                               act[0], act[1], act[2]);
                    } else {
                        s_IncomingVer[0] = new_ver[0];
                        s_IncomingVer[1] = new_ver[1];
                        s_IncomingVer[2] = new_ver[2];
                        s_HaveIncomingVer = 1;
                        meta_ok = 1;
                        printf("META VERSION: %u.%u.%u build %lu\r\n",
                               new_ver[0], new_ver[1], new_ver[2],
                               (unsigned long)(
                                   (uint32_t)s_Parser.data[8]
                                 | ((uint32_t)s_Parser.data[9] << 8)
                                 | ((uint32_t)s_Parser.data[10] << 16)
                                 | ((uint32_t)s_Parser.data[11] << 24)));
                    }
                }
#endif
                Protocol_Parser_Init(&s_Parser);
                {
                    uint8_t pages = (uint8_t)(s_FlashWriteOffset / 1024);
                    uint8_t ack_param[3] = { meta_ok ? 0 : 1, 0xFF, pages };
                    Protocol_SendAck(g_Transport, RSP_ACK, ack_param, 3);
                }
                continue;
            }

            Protocol_Parser_Init(&s_Parser);        /* 复位解析器，下一帧 SOF 从 IDLE 开始 */

            /* 提取数据帧的载荷，逐字节拷贝到组包缓冲区 */
            for (uint8_t i = 0; i < frame_len; i++) {
                s_RxBuffer[s_RxCounter++] = s_Parser.data[i];

                if (s_RxCounter >= PACKET_SIZE) {
                    /* 满一包 → 写 Flash */
                    uint32_t currentAddr = Target_Addr() + s_FlashWriteOffset;

                    s_RunningCRC = CRC32_Update(s_RunningCRC, s_RxBuffer, PACKET_SIZE);

                    OtaFlashHal_WritePacket(currentAddr, (const uint32_t *)s_RxBuffer,
                                            PACKET_SIZE / 4);
                    s_FlashWriteOffset += PACKET_SIZE;

                    /* 每写完一页 (1024 字节) 记录偏移，用于断电续传 */
                    if (s_FlashWriteOffset % 1024 == 0) {
#if OTA_SLOT_COUNT > 1
                        OFFSET_SaveAt((uint16_t)(s_FlashWriteOffset / 1024), s_TargetSlot);
#else
                        OFFSET_Save((uint16_t)(s_FlashWriteOffset / 1024));
#endif
                    }

                    printf("Addr 0x%08lX | RUN_CRC 0x%08lX | RBUF %u\r\n",
                           (unsigned long)currentAddr,
                           (unsigned long)s_RunningCRC,
                           (unsigned)g_Transport->available());

                    s_RxCounter = 0;
                }
            }

            /* 回 ACK = {STATUS(0=OK), SEQ, PAGES} */
            {
                uint8_t ack_pages = (uint8_t)(s_FlashWriteOffset / 1024);
                uint8_t ack_param[3] = {0, frame_seq, ack_pages};
                Protocol_SendAck(g_Transport, RSP_ACK, ack_param, 3);
            }

            /* 最后一帧（载荷不足 128 字节）或零长度帧（结束标记）→ 自动结束升级 */
            if (frame_len < PACKET_SIZE) {
                if (s_RxCounter > 0) {
                    /* 残余数据补 0xFF 写满一包 */
                    while (s_RxCounter < PACKET_SIZE) {
                        s_RxBuffer[s_RxCounter++] = 0xFF;
                    }
                    uint32_t currentAddr = Target_Addr() + s_FlashWriteOffset;
                    s_RunningCRC = CRC32_Update(s_RunningCRC, s_RxBuffer, PACKET_SIZE);
                    OtaFlashHal_WritePacket(currentAddr, (const uint32_t *)s_RxBuffer,
                                            PACKET_SIZE / 4);
                    s_FlashWriteOffset += PACKET_SIZE;
                    s_RxCounter = 0;
                }

                s_RunningCRC = CRC32_Finish(s_RunningCRC);
                /* ── M5.3：预期 CRC 比对（主机经元数据帧下发）────────
                 * 不匹配 → STATE_CRC_FAIL + 复位：重启后 CheckState 命中
                 * CRC_FAIL 分支（WARNING + 等 '!' 重升）。未下发（=0，
                 * legacy 主机）保持源工程无条件 SUCCESS——零回归。 */
                if (s_ExpectedCRC != 0 && s_RunningCRC != s_ExpectedCRC) {
                    printf("\r\n=== CRC mismatch! expected 0x%08lX, got 0x%08lX ===\r\n",
                           (unsigned long)s_ExpectedCRC, (unsigned long)s_RunningCRC);
                    UPGRADE_SetState(STATE_CRC_FAIL);
                    OFFSET_Init();  /* 清偏移：重升从 0 开始（CRC_FAIL 分支还会整片擦除） */
                    printf("State=CRC_FAIL. Press KEY or send \"!\" to retry upgrade.\r\n");
                    printf("Resetting...\r\n");
                    OtaDelay_Ms(50);            /* 排空 UART，避免打印被复位截断 */
                    OtaSystemReset();
                    while (1) { /* 不可达 */ }
                }
                printf("\r\n=== Upgrade complete. Final CRC: 0x%08lX ===\r\n",
                       (unsigned long)s_RunningCRC);
                OFFSET_Init();      /* 清空偏移记录，下次升级从头开始 */
#if OTA_SLOT_COUNT > 1
                /* ── 双槽完成（§4.2）：SUCCESS 状态字作掉电检查点 →
                 * bank{active=新槽, pending=新槽, trial=3} → RUNNING → 复位。
                 * 复位后 boot 命中 pending 分支：trial 3→2 先减后跳 = 试运行第 1 次。 */
                UPGRADE_SetState(STATE_UPGRADE_SUCCESS);
                s_BankRec.active  = s_TargetSlot;
                s_BankRec.pending = s_TargetSlot;
                s_BankRec.trial   = 3;
                if (s_HaveIncomingVer) {
                    s_BankRec.ver[s_TargetSlot][0] = s_IncomingVer[0];
                    s_BankRec.ver[s_TargetSlot][1] = s_IncomingVer[1];
                    s_BankRec.ver[s_TargetSlot][2] = s_IncomingVer[2];
                }
                Bank_Set(&s_BankRec, STATE_UPGRADE_SUCCESS);
                UPGRADE_SetState(STATE_RUNNING);
                printf("Bank: active=%u pending=%u trial=3 (trial run)\r\n",
                       s_BankRec.active, s_BankRec.pending);
                printf("Reset to run APP (trial)...\r\n");
                OtaDelay_Ms(50);            /* 排空 UART，避免打印被复位截断 */
                OtaSystemReset();
                while (1) { /* 不可达 */ }
#else
                UPGRADE_SetState(STATE_UPGRADE_SUCCESS);
                printf("Reset to run APP.\r\n");
                while (1);  /* 防止后续串口噪声意外冲写 Flash */
#endif
            }

        } else if (result == FRAME_TYPE_CMD) {
            if (s_Parser.cmd == CMD_QUERY_OFFSET) {
                /* 查询当前写入页数 */
                uint16_t pages = OFFSET_Get();
                uint8_t param[2] = { (uint8_t)(pages & 0xFF), (uint8_t)((pages >> 8) & 0xFF) };
                printf("CMD_QUERY_OFFSET: %u pages\r\n", (unsigned)pages);
                Protocol_SendAck(g_Transport, RSP_OFFSET, param, 2);

            } else if (s_Parser.cmd == CMD_QUERY_STATE) {
                /* 查询当前升级状态 */
                UpgradeState st = UPGRADE_GetState();
                uint8_t param[4] = {
                    (uint8_t)(st & 0xFF),
                    (uint8_t)((st >> 8) & 0xFF),
                    (uint8_t)((st >> 16) & 0xFF),
                    (uint8_t)((st >> 24) & 0xFF)
                };
                printf("CMD_QUERY_STATE: 0x%08lX\r\n", (unsigned long)st);
                Protocol_SendAck(g_Transport, RSP_STATE, param, 4);

            } else if (s_Parser.cmd == CMD_RESET_UPGRADE) {
                /* 重置升级：清空偏移、擦除目标区、从头开始 */
                printf("\r\n=== CMD_RESET_UPGRADE: Restarting from scratch ===\r\n");
                Boot_EraseAppAndReset();
                s_FlashWriteOffset = 0;
                s_RxCounter = 0;
                {
                    uint8_t ack_param[3] = {0, 0, 0};  /* STATUS=OK, SEQ=0, PAGES=0 */
                    Protocol_SendAck(g_Transport, RSP_ACK, ack_param, 3);
                }
                printf("Erase done, ready to receive firmware.\r\n");

#if defined(OTA_VER_MAJOR)
            } else if (s_Parser.cmd == CMD_QUERY_VERSION) {
                /* ★ 双槽方案 §9.2：版本查询（7B：maj/min/patch + build LE32）。
                   仅当工程声明 version（gen 头注入 OTA_VER_*）时编译本命令；
                   未声明版本 → 命令不存在 → 走 NAK，协议面零变化。 */
                uint8_t param[7];
#if defined(OTA_VER_BUILD)
                uint32_t build_no = OTA_VER_BUILD;
#else
                uint32_t build_no = 0;
#endif
                param[0] = OTA_VER_MAJOR;
                param[1] = OTA_VER_MINOR;
                param[2] = OTA_VER_PATCH;
                param[3] = (uint8_t)(build_no & 0xFF);
                param[4] = (uint8_t)((build_no >> 8) & 0xFF);
                param[5] = (uint8_t)((build_no >> 16) & 0xFF);
                param[6] = (uint8_t)((build_no >> 24) & 0xFF);
                printf("CMD_QUERY_VERSION: %u.%u.%u build %lu\r\n",
                       OTA_VER_MAJOR, OTA_VER_MINOR, OTA_VER_PATCH,
                       (unsigned long)build_no);
                Protocol_SendAck(g_Transport, RSP_VERSION, param, 7);
#endif /* OTA_VER_MAJOR */

            } else if (!OtaProtocol_DispatchExt(g_Transport, &s_Parser)) {
                /* 未知命令 → 回复 NAK + 未知的命令字（扩展命令未注册时同样走这里） */
                Protocol_SendAck(g_Transport, RSP_NAK, &s_Parser.cmd, 1);
            }

            Protocol_Parser_Init(&s_Parser);
        }
    }
}

void OtaBootFlow_Run(void)
{
    OtaBootFlow_CheckState();
    while (1) {
        OtaBootFlow_ProcessRX();
    }
}
