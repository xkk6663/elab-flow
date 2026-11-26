#ifndef OTA_YMODEM_H
#define OTA_YMODEM_H

#include <stdint.h>
#include "ota_transport.h"

/**
 * @file    ota_ymodem.h
 * @brief   YMODEM-1K 接收端（芯片无关，只依赖 Transport + Flash HAL）
 *
 * 为什么要第二条收固件通道
 * ------------------------
 * 现有 IAP 是私有帧协议（0xAA 头 + 序号 + CRC32 + ACK），好处是能断点续传、
 * 能带元数据；代价是**任何通用工具都发不了**——只有我们自己的
 * ``iap_host_tool`` 会用。YMODEM 是 bootloader 世界的普通话：
 * ``sb`` / SecureCRT / ``elab xfer send`` 都能直接发。
 *
 * 定位：**备用入口**，不改原协议一字节。boot 在 RUNNING 的 2s 窗口里发 ``C``
 * 邀请 YMODEM（同时仍认 ``!`` / ``0xAA``），主机一旦回 SOH/STX 就整段交给
 * 本模块；没回就照旧走原帧协议 —— 两条路的判据互不影响。
 *
 * 边界（刻意不做的事）
 * -------------------
 * * **不做断点续传**：YMODEM 协议本身没有"我已收到第 N 包"的语义。要续传仍走
 *   原协议（它有 OFFSET 记录）。
 * * **不做回滚/双槽决策**：本模块只负责"把一个文件完整、正确地落进 dst"，
 *   槽选择、试运行计数、状态字全由 ``ota_boot_flow`` 决定 —— 否则同一块
 *   Flash 会有两套状态机。
 * * **不做版本门禁**：YMODEM 头包没有版本字段，防回滚只能走私有帧协议的
 *   0x02 元数据。
 *
 * ★ 但**必须做回读校验**（2026-11-26 加）：逐包 CRC16 只证明"线上没误码"，
 *   不证明"Flash 真的写进去了"。F411 实测过 ``WritePacket`` 之后 SR 残留
 *   错误标志、``HAL_FLASH_Program`` 静默早退、主机显示 100% 而槽里是空的。
 *   所以写完要把目标区读回来重算 CRC32，与接收时累加的值比对 —— 这一条把
 *   "传输成功"和"固件真的在片子里"分开了。
 */

/*: 结果码（``OtaYmodemResult.err``） */
#define OTA_YMODEM_OK            0u
#define OTA_YMODEM_ERR_TIMEOUT   1u   /* 等不到包头/数据包 */
#define OTA_YMODEM_ERR_CANCELLED 2u   /* 对端发了 CAN */
#define OTA_YMODEM_ERR_CRC       3u   /* 包 CRC 反复错（超过重试） */
#define OTA_YMODEM_ERR_SEQ       4u   /* 序号错乱且无法恢复 */
#define OTA_YMODEM_ERR_SIZE      5u   /* 超过目标容量 / 头包 size 非法 */
#define OTA_YMODEM_ERR_FLASH     6u   /* 实际写入字节数与声明不符 */
#define OTA_YMODEM_ERR_VERIFY    7u   /* 写后回读 CRC 与收到的不一致（Flash 没写对） */
#define OTA_YMODEM_ERR_IMAGE     8u   /* 镜像本身不可运行（Reset 向量不落在目标区） */

typedef struct {
    uint8_t  ok;            /* 1 = 文件已完整写入且回读校验通过 */
    uint8_t  err;           /* OTA_YMODEM_ERR_* */
    uint8_t  retries;       /* 累计 NAK 次数（诊断用） */
    uint8_t  verified;      /* 1 = 回读 CRC 与接收 CRC 一致 */
    uint32_t size;          /* 头包声明的文件大小 */
    uint32_t written;       /* 实际写进 Flash 的字节（含末包 0xFF 补齐） */
    uint32_t crc32;         /* 接收时累加的文件 CRC32 */
    uint32_t verify_crc32;  /* 写后从 Flash 回读重算的 CRC32（未做校验时为 0） */
    uint32_t flash_ms;      /* 累计花在 Flash 编程上的毫秒（吞吐归因用，可为 0） */
    char     name[32];      /* 头包里的文件名（已截断） */
} OtaYmodemResult;

/**
 * @brief  接收一个文件到 ``dst_addr``。
 *
 * @param  io          传输层（阻塞读字节 + 写字节）
 * @param  dst_addr    目标起始地址（须 4 字节对齐）
 * @param  cap         目标容量（字节）；头包 size 超过它直接拒收
 * @param  first       调用方已经读到的首字节（SOH/STX），0 = 还没读
 * @param  timeout_ms  等单个包的静默超时（毫秒）
 * @param  out         结果（可为 NULL）
 * @return 1 = 成功（out->ok 同时为 1）
 *
 * 调用前不要擦 Flash —— 本函数收到**合法头包**后才 ``EraseRangeFull``，
 * 这样"主机连上又走了"不会白擦掉正在运行的固件。
 */
uint8_t OtaYmodem_Receive(const Transport *io, uint32_t dst_addr, uint32_t cap,
                          uint8_t first, uint32_t timeout_ms,
                          OtaYmodemResult *out);

#endif /* OTA_YMODEM_H */
