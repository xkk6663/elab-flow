/**
 * @file    elab_rtt.h
 * @brief   固件侧 SEGGER RTT 兼容实现（C38l）—— 让 `elab rtt` / serialmon 有真数据可读
 *
 * 为什么自己做而不是拷 SEGGER RTT
 * ------------------------------
 * 我们只需要"控制块 + 环形缓冲 + 一个下行命令口"这三件事，官方实现带
 * 完整的 printf 变体、锁、日志级别与颜色，Flash/栈代价对 boot（32K）不划算。
 * 但**线上格式必须与 SEGGER 完全一致**：`elab rtt`、J-Link RTT Viewer、
 * pyocd rtt 都按 ``_SEGGER_RTT`` 的固定布局解析，差一个字段就全是垃圾。
 *
 * 三条硬约束（不是风格问题）
 * -------------------------
 * 1. **控制块地址固定**：``ELAB_RTT_BASE = 0x2001F000``。三个链接脚本把 RAM
 *    从 128K 缩到 124K，尾部 4K 专门留给 RTT，并用 ``PROVIDE(_SEGGER_RTT=…)``
 *    导出符号。这样 boot 跳到 APP 后地址不变 —— 主机不必重定位就能连续读到
 *    "boot 升级过程 → APP 启动"的整段日志。
 * 2. **写入必须中断安全且不阻塞**：日志在任务、中断、boot 主循环里都会打。
 *    实现只做 memcpy + 一次 WrOff 发布，临界区用 PRIMASK 保存/恢复；
 *    缓冲区满时**丢新数据而不是覆盖未读数据**（覆盖会让主机读到撕裂的行）。
 * 3. **Init 幂等**：复位后 RAM 不清零，boot 建好的控制块 APP 要沿用
 *    （保留 WrOff/RdOff）。重建会把主机已消费位置打回 0，跳转瞬间的日志
 *    直接消失 —— 而"boot 最后说了什么"恰恰是 OTA 排障最想看的一段。
 *
 * 通道分配
 * --------
 * =========  =====  ======  ==============================================
 * 通道        方向   大小    用途
 * =========  =====  ======  ==============================================
 * up[0] log  上行   2048    printf 镜像（串口同款文本）
 * up[1] evt  上行   1024    波形/事件行（``0.031,-0.031\\r\\n``），不吃串口带宽
 * dn[0] cmd  下行   256     主机 → 固件命令（stat / log / evt / reset / 自定义）
 * =========  =====  ======  ==============================================
 */

#ifndef ELAB_RTT_H
#define ELAB_RTT_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ── 通道号 ──────────────────────────────────────────────────────── */
#define ELAB_RTT_UP_LOG   0   /**< 日志（printf 镜像） */
#define ELAB_RTT_UP_EVT   1   /**< 事件/波形行 */
#define ELAB_RTT_DN_CMD   0   /**< 主机下行命令 */

/* ── 固定地址布局（★ 与三个 .ld 强绑定，改这里必须同步改链接脚本）──── */
#define ELAB_RTT_BASE       0x2001F000UL   /**< _SEGGER_RTT 符号值 */
#define ELAB_RTT_REGION_SZ  0x00001000UL   /**< RAM 尾部预留 4K */
#define ELAB_RTT_CB_OFF     0x00000000UL   /**< 控制块 96B（2 up + 1 down） */
#define ELAB_RTT_NAME_OFF   0x000000A0UL   /**< 三个通道名串 */
#define ELAB_RTT_UP0_OFF    0x00000100UL
#define ELAB_RTT_UP0_SZ     2048UL
#define ELAB_RTT_UP1_OFF    0x00000900UL
#define ELAB_RTT_UP1_SZ     1024UL
#define ELAB_RTT_DN0_OFF    0x00000D00UL
#define ELAB_RTT_DN0_SZ     256UL
#define ELAB_RTT_STAT_OFF   0x00000E00UL   /**< 自检快照（主机可读，便于定位"没输出"） */
#define ELAB_RTT_MB_OFF     0x00000FF0UL   /**< 启动请求邮筒（复位不清 RAM，掉电才丢） */

/* 邮筒取值 */
#define ELAB_RTT_MB_MAGIC   0x424F4F54UL   /**< 'BOOT'：低字有效 */
#define ELAB_RTT_MB_NONE    0x00000000UL
#define ELAB_RTT_MB_YMODEM  0x594D4F44UL   /**< 'YMOD'：进 boot 后直接长等待 YMODEM */

/**
 * @brief 控制块初始化（幂等，可在 main 早期反复调用）
 *
 * 第一次调用写入标识串与三个描述符；若检测到**同一个**控制块已由上一级
 * 固件（boot）建好且布局一致，则只补名字指针、**保留读写偏移**。
 */
void ElabRtt_Init(void);

/**
 * @brief 往上行通道写数据（中断安全、非阻塞、满则丢）
 * @return 实际写入字节数（< len 表示缓冲满被截断）
 */
uint32_t ElabRtt_Write(int ch, const void *data, uint32_t len);

/** @brief 写 C 字符串（``ElabRtt_Write`` 的便捷封装） */
uint32_t ElabRtt_WriteStr(int ch, const char *s);

/** @brief 格式化写入（★ 需要栈 ≥ 256B；boot 主循环可用，512B 任务栈不要用） */
uint32_t ElabRtt_Printf(int ch, const char *fmt, ...);

/** @brief 通道剩余可写字节数 */
uint32_t ElabRtt_Free(int ch);

/**
 * @brief 处理下行命令（主循环/低优先级任务里周期调用，建议 20~100ms）
 * @return 本次处理的完整命令行数
 *
 * 内置命令：``ping`` / ``stat`` / ``log on|off`` / ``evt on|off`` / ``reset``，
 * 其余交给弱符号 :func:`ElabRtt_OnCommand`（业务自定义）。
 */
uint32_t ElabRtt_Poll(void);

/** @brief 日志镜像开关（``log off`` 后 ``_write`` 不再写 RTT，串口不受影响） */
uint8_t  ElabRtt_LogEnabled(void);

/** @brief RTT 是否已初始化（未初始化时 ``_write`` 不该白跑一趟） */
uint8_t  ElabRtt_Ready(void);

/**
 * @brief 写启动请求邮筒（APP 用：让 boot 下次上电直接进某个模式）
 *
 * 存在 RAM 尾部预留区（复位不清、掉电才丢），不写 Flash —— 一个临时意图
 * 不值得消耗一次擦写寿命。
 */
void     ElabRtt_RequestBoot(uint32_t what);

/**
 * @brief 取出并清除启动请求（boot 用：读一次就消费掉，避免以后每次上电都进）
 * @return 当前请求（0 = 没有）
 */
uint32_t ElabRtt_TakeBootRequest(void);

/* ── 业务可覆盖的弱符号（默认实现见 .c）────────────────────────── */

/** @brief 自定义命令；返回 1 表示已处理（返回 0 会得到 ``err unknown`` 应答） */
int  ElabRtt_OnCommand(const char *line);

/** @brief ``reset`` 命令；实现方执行复位并返回 1。默认返回 0（应答 "reset unsupported"） */
int  ElabRtt_Reset(void);

/** @brief 给 ``stat`` 用的运行时长（ms）；默认返回 0 */
uint32_t ElabRtt_UptimeMs(void);

#ifdef __cplusplus
}
#endif

#endif /* ELAB_RTT_H */
