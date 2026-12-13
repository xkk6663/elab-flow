"""串口自描述（SERIAL_META）—— 串口**词汇表**，与 ``flow.py``（流程词汇）对称。

为什么搬到内核（架构审查 2026-12-12，P2-c-1）：

* 这份表原先住在 ``cockpit/server.py``（HTTP 载体）。载体可换、词汇不变 ——
  和流程清单当年从 server.py 挪到 ``flow.py`` 是同一条理由；
* 串口面板、DSH 插件、Agent 工具都按它渲染/构造参数，谁都不该为了读词汇去
  理解 HTTP 层。

★ 表里的 ``endpoints`` 是**契约的一部分**（前端据此发请求），与 ``server.py`` 的
  路由表是同一份契约的两处表述 —— 已知的重复，后续可由路由表生成；本轮只搬迁，
  不改语义，避免"搬家 + 改结构"同时发生。

依赖方向：本模块只依赖串口/帧协议各模块的常量，不 import server、不碰 HTTP 运行时。
"""

from __future__ import annotations

from . import framelearn as framelearn_mod
from . import serialcodec as serialcodec_mod
from . import serialframes as sf
from . import serialmon as serialmon_mod
from . import serialport as serialport_mod
from . import serialterm as serialterm_mod
from . import serialtransport as serialtransport_mod
from . import serialwidgets as serialwidgets_mod


SERIAL_META = {
    "views": ["lines", "bytes", "terminal", "wave"],
    # 「自动」不是一个编码，而是「让内核替你选」—— 但它确实能被
    # resolve_payload 接受，所以作为可选项一起自描述，前端不用写死。
    "formats": [*serialterm_mod.SEND_FORMATS, serialterm_mod.AUTO_FORMAT],
    "encodings": ["utf-8", "gbk"],
    "eols": list(serialterm_mod.EOLS.keys()),
    "directions": ["all", "rx", "tx"],
    "decoders": [*serialcodec_mod.DECODERS,
                 {"id": "profile", "label": "项目帧协议",
                  "channels": "fields",
                  "desc": "按 projects/<name>.frames.json 的字段表解码"}],
    # 帧协议配置（M5）：限制与校验目标由内核给出，面板不写死
    "frames": {"max_profiles": sf.MAX_PROFILES, "max_fields": sf.MAX_FIELDS,
               "max_frame_bytes": sf.MAX_FRAME, "max_file_bytes": sf.MAX_FILE,
               "max_variants": sf.MAX_VARIANTS,
               "types": list(sf.TYPES), "endians": list(sf.ENDIANS),
               "checksums": list(sf.CHECKS),
               "crc_presets": list(serialcodec_mod.CRC_PRESETS),
               "cover_anchors": list(serialcodec_mod.COVER_ANCHORS),
               "encodings": list(sf.ENCODINGS),
               "escape_applies": list(sf.ESCAPE_APPLIES),
               "max_array": sf.MAX_ARRAY,
               "bit_orders": list(sf.BIT_ORDERS),
               "length_field_types": list(sf.LENGTH_FIELD_TYPES),
               # 声明式 schema：Agent/前端按此自行构造 profile，不猜字段
               "schema": {
                   "profile": {
                       "id": "[a-z0-9_-]{1,32}",
                       "label": "string",
                       "kind": "binary",
                       "frame": "frame（见下）",
                       "checksum": ("{kind: none|sum8|xor8|crc8|crc16|crc32|"
                                    "crc16modbus, at: tail|head, "
                                    "preset?, poly?, init?, xorout?, refin?, "
                                    "refout?, size?, endian?, offset?, "
                                    "cover?: {from,to}}"),
                       "escape": "{escape_byte, xor, targets[], applies}（可选）",
                       "fields": "[field]（可选，variant 未命中时的兜底）",
                       "variants": "[variant]（可选，最多 max_variants）",
                       "allow_overlap": "bool=false（字段区间重叠必须显式允许）",
                   },
                   "frame": {
                       "head_hex": "hex（可选；与 heads 互斥）",
                       "heads": "[hex]（可选，1..4 个帧头，最长匹配优先）",
                       "tail_hex": "hex（可选）",
                       "length": "int|null（固定帧长，与 length_field 互斥）",
                       "idle_gap_ms": "int（可选，1..5000；按空闲间隔切帧）",
                       "max_bytes": "int（默认 256）",
                       "length_field": {
                           "offset": "int（从帧首字节算）",
                           "type": "u8|u16",
                           "endian": "le|be",
                           "mul": "number=1（总长 = raw * mul + add）",
                           "add": "number=0（可为负）",
                       },
                       "id_field": {
                           "offset": "int",
                           "type": "整数类型",
                           "endian": "le|be",
                           "bit_offset": "0..7（可选）",
                           "bit_length": "1..32（可选）",
                           "bit_order": "lsb0|msb0（可选）",
                       },
                   },
                   "escape": {
                       "escape_byte": "0x 字节",
                       "xor": "0x 字节（转义后与原字节异或）",
                       "targets": "[0x 字节]（需要转义的字节，含 escape_byte 自身）",
                       "applies": "payload（默认，校验字节不转义）|body",
                   },
                   "field": {
                       "name": "string（profile 内唯一）",
                       "type": "u8|u16|u24|u32|i8|i16|i24|i32|f16|f32|f64|ascii|str|bytes",
                       "offset": "int",
                       "endian": "le|be",
                       "length": "ascii/str/bytes 必填",
                       "encoding": "utf-8|gbk|ascii|latin-1（ascii/str）",
                       "scale": "number=1",
                       "bias": "number=0",
                       "unit": "string",
                       "enum": "{raw: label}（可选；有 enum 时不做波形通道）",
                       "bits": "{bit: label}（可选，位标志；原始值仍保留）",
                       "array": "{count: int, stride: int}（重复块，展开为 name[i]）",
                       "plot": "bool",
                       "bit_offset": "0..7（可选，需同时给 bit_length）",
                       "bit_length": "1..32（可选；只对整型）",
                       "bit_order": "lsb0|msb0（默认 lsb0）",
                   },
                   "variant": {
                       "id": "int 或 0x 十六进制字符串",
                       "label": "string",
                       "fields": "[field]",
                       "checksum": "可选；不写则用 profile.checksum",
                   },
               },
               "templates": {"path": str(sf.TEMPLATE_SUBDIR),
                             "list": "/api/serial/frames/templates",
                             "import": "/api/serial/frames/templates/import"},
               "endpoints": {"load": "/api/serial/frames",
                             "save": "/api/serial/frames",
                             "preview": "/api/serial/frames/preview",
                             "encode": "/api/serial/frames/encode",
                             "learn": "/api/serial/frames/learn",
                             "verify": "/api/serial/frames/verify",
                             "auto": "/api/serial/frames/auto",
                             "codegen": "/api/serial/frames/codegen",
                             "templates": "/api/serial/frames/templates",
                             "template_import":
                                 "/api/serial/frames/templates/import"},
               "learn": {"min_head_hits": framelearn_mod.MIN_HEAD_HITS,
                         "auto_min_score": framelearn_mod.AUTO_MIN_SCORE,
                         "auto_margin": framelearn_mod.AUTO_MARGIN,
                         "checksum_probes": list(framelearn_mod.LEARN_CHECKSUMS),
                         "note": ("learn 只产草稿（不落盘）：保存仍走 save 的 "
                                  "rev 乐观锁；草稿可直接喂 preview/verify")}},
    "features": ["hex", "search", "clear", "pause", "epoch", "lease",
                 "capture", "capture_export", "waveform",
                 # 通用发送面板（P1）：自动格式识别 + 服务端字节预览
                 "auto_format", "send_preview",
                 # 会话级共享解码：agent 选的 decoder 与面板同图（P3.5）
                 "decoder_share", "decoded_frames",
                 # 自定义发送组件（M1）：chips / 参数 / 预览 / 单条发送
                 "send_widgets", "widget_dry_run", "widget_jobs",
                 # 序列 / 周期（M2）：send+delay+wait、固定节拍、暂停/取消
                 "widget_sequence", "widget_wait", "widget_repeat", "widget_pause",
                 # 发送框的瞬态周期任务（不落盘，与组件同一引擎）
                 "raw_loop",
                 # 线参数（M1）：7E1/2 停止位/流控 —— 打开时生效
                 "line_config",
                 # DTR/RTS 原始控制 + 包内数据驱动的复位/下载序列（M1）
                 "dtr_rts", "reset_presets",
                 # 会话韧性（M2）：掉线自动重连 + 闭环让位/回归 + 速率统计
                 "reconnect", "conn_state", "run_yield", "rate_stats",
                 # 日志诊断（M6）：结构化 panic + 地址符号化
                 "log_profiles", "panic_issues", "symbolize",
                 # 帧协议（M5）：配置读写 + 无硬件预览 + 实时字段表
                 "frame_profiles", "frame_preview", "frame_fields",
                 # 帧协议增强（P0/P1）：位域 / 变长 / 多 ID / 反向组帧 / 模板
                 "frame_bitfields", "frame_length_field", "frame_variants",
                 "frame_encode", "frame_templates", "agent_frame_edit",
                 # 帧协议补强（P2.2）：校验预设/覆盖范围、转义、多帧头、
                 # 空闲分包、数组/字符串/f16/位标志、重叠校验、错误分类
                 "frame_checksum_presets", "frame_escape", "frame_multi_head",
                 "frame_idle_gap", "frame_arrays", "frame_strings",
                 "frame_half_float", "frame_flag_bits", "frame_overlap_check",
                 "frame_error_reasons",
                 # Agent 生产力（P4）：抓包学习 / round-trip / 自动匹配 / C 头
                 "frame_learn", "frame_verify", "frame_auto", "frame_codegen",
                 # 观测（P3）：帧级健康度 + 触发式录制
                 "frame_stats", "capture_trigger",
                 # 网络传输（M4）：TCP 客户端/服务端 + UDP，默认只绑回环
                 "net_transport", "udp", "allow_remote",
                 # Modbus RTU 主站（协议计划 §5.5）：事务、寄存器映射、轮询
                 "modbus_rtu", "modbus_poll", "modbus_map", "modbus_write"],
    # 传输种类（M4，内核自描述）：面板按此渲染「连接方式」，不写死业务名词
    "transports": {
        "kinds": list(serialtransport_mod.KINDS),
        "default": "serial",
        "net": {
            "defaults": serialtransport_mod.netio.NET_DEFAULTS,
            "loopback_only": True,
            "note": ("默认只允许 127.0.0.1 / localhost；跨机连接需显式 "
                     "allow_remote（面板首次放开要弹警告）。TCP 服务端一次"
                     "只服务一个客户端，客户端断开视为链路断开并触发重连。"),
        },
        # RTT（C38）：走调试线读目标 RAM，无 COM、无波特率。面板据此把
        # 「端口/线参数」替换成「通道号 + 停核策略」，而不是显示成空下拉框。
        "rtt": {
            "note": "SEGGER RTT：用调试探针读目标 RAM 里的环形缓冲，不占串口",
            "fields": ["project", "channel", "symbol", "addr", "scan", "halt",
                       "ram_image", "base"],
            "halt_modes": ["auto", "running", "halt"],
            "no_baud": True,
        },
    },
    # 组件词汇与限制（内核自描述；工具层/前端只渲染，不写死）
    "widget": serialwidgets_mod.meta(),
    # 线参数（M1）：面板只渲染这些枚举；默认 8N1 = 旧行为
    "line": {
        "data_bits": [5, 6, 7, 8],
        "parity": list(serialport_mod.PARITIES),
        "stop_bits": list(serialport_mod.STOP_BITS),
        "flow": list(serialport_mod.FLOWS),
        "default": serialport_mod.LineConfig().as_dict(),
        "text_forms": ["8N1", "7E1", "8O2", "5N1.5"],
        "note": "线参数是打开时属性 —— 改后需重开监视/发送才生效",
    },
    # 重连（M2）：默认开、200ms→5s 无限退避（附录 B）
    "reconnect": {
        "default": dict(serialmon_mod.RECONNECT_DEFAULT),
        "backoff_ms": [200, 400, 800, 1600, 3200, 5000],
        "states": ["live", "reconnecting", "suspended", "closed"],
    },
    # 缓冲上限（M2 统计）：面板只渲染，不写死数字
    "buffer": serialmon_mod.limits(),
    # 日志诊断（M6）：profile 来自包/工程数据；内核只有通用解释器
    "log_profiles": {"source": "/api/serial/log-profiles",
                     "issues": "/api/serial/monitor/issues",
                     "symbolize": "/api/serial/symbolize",
                     "kinds": ["panic", "assert", "hardfault", "reset"],
                     "session_scoped": True},
    # 闭环前后监视的处理：open（默认）/ restore / off
    "run_yield": {"resume_after_run": ["open", "restore", "off"],
                  "default": "open",
                  "note": "闭环占用串口时监视自动让位；run 结束按此策略回归"},
    # 定时发送的限制（不写死在面板里）：间隔下限、单任务最长时长、count 语义
    "loop": {
        "min_interval_ms": serialwidgets_mod.MIN_REPEAT_MS,
        "max_duration_s": serialwidgets_mod.MAX_REPEAT_S,
        "count_zero_means": "until_stop",
        "interleaving": "exclusive",
    },
}
