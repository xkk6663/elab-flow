# 贡献与二次开发（Contributing）

> 一句话：**Apache-2.0，fork 随便改、商用也行**。合规只有三条硬要求——
> 保留 `LICENSE` 与 `NOTICE`、标注你改过什么、别用 elab-Flow 的名字/图标暗示官方背书。

本仓是**单仓两层**：业务层（Python 内核 `services/elab/**`、`cockpit/**`）+
工具层（DSH 插件 `packages/dsh-elab-cockpit/**`）。两层之间只有 loopback HTTP ICD，
不 import 彼此。改任何一边之前，先读 [AGENTS.md](AGENTS.md) 的分层规则。

---

## 1. 先选你属于哪条路

| 你想做的事 | 走哪一节 | 要不要提 PR |
|---|---|---|
| 自己/公司内部改一版用（不合并回来） | [§3 Fork 二次开发](#3-fork-二次开发) | 不要 |
| 改的东西想进上游、让所有人受益 | [§5 提 PR](#5-提-pr) | 要 |
| 只做一个新芯片的适配包 | [§6 做芯片适配包](#6-做芯片适配包独立仓库) | 到市场索引仓提 |
| 只报问题 | Issues（附日志/串口抓包/复现步骤） | 不要 |

---

## 2. 许可：你能做什么，必须做什么

**Apache License 2.0**（v4.0.0 起；插件 `1.0.0` 起）。正文见 [LICENSE](LICENSE)，
归属与逐文件改写清单见 [NOTICE](NOTICE)。

| 你被允许 | 你必须做到 |
|---|---|
| 阅读、修改、商用、再分发、**闭源衍生** | 随分发携带 `LICENSE` 与 `NOTICE`（含 Lissio 上游归属，**不得删除**） |
| 把改后的版本装进自己机器或交付给客户 | 在改动文件或文档中**声明"已修改"**（§4(b)） |
| 用自己的品牌发布衍生版 | 不得用 elab-Flow 名称/图标暗示官方来源（§6 不授商标权） |
| 免费获得贡献者的专利授权 | 若就本作品发起专利诉讼，该专利授权自动终止（§3） |

- **无 CLA，inbound = outbound**：你提的 PR 按 Apache-2.0 进入本仓。
- 历史版本授权不可追溯：仓库 `v1.0.0 – v3.1.0`、插件 `0.1.0 – 0.4.0` 是 **MIT**，
  该授权永久有效；只有新版本适用 Apache-2.0。
- 本项目含来自 [Lissio](https://codeberg.org/Horldsence/Lissio)（Apache-2.0）的移植代码。
  你**改这些文件时**仍受上游归属约束：`NOTICE` 里的条目只能增、不能减。

---

## 3. Fork 二次开发

### 3.1 最短路径（源码路，推荐）

```bash
git clone https://github.com/<you>/elab-flow.git
cd elab-flow/packages/dsh-elab-cockpit
npm ci                # 严格按锁文件
npm test              # 单测 + 分层/主题门禁
npm run build         # Host 半 tsc → lib/，Client 半打包 + 槽位契约校验
```

装进自己的 DSH profile（不必发布到 npm）：

```bash
dsh plugin --profile <profile> add "link:<绝对路径>/elab-flow/packages/dsh-elab-cockpit"
```

> **为什么不建议只从 npm 包改**：npm tarball 的 `files` 只含 `lib/`（编译产物）与物料，
> **不含 `src/`**。直接改 `node_modules/.../lib/*.js` 能跑，但升级即冲突、且没有类型与门禁保护。
> 要改逻辑就 clone 仓库。

### 3.2 想改什么，改哪里

| 你的目标 | 落点 |
|---|---|
| 面板 UI / 组件 / 交互 | `packages/dsh-elab-cockpit/src/adapters/dsh-web/**` |
| 新增或修改 agent 工具 | `src/domain/tools.ts`（契约）+ `src/adapters/dsh-tools/tools.ts`（注册） |
| `/elab/*` 路由、准入、SSE 透传 | `src/adapters/kernel-http/**` |
| 流程步骤标签、三档定义 | `services/elab/flow.py` 的 `STEP_META` / `KERNEL_PLANS`（唯一事实源） |
| 编译/烧录/调试/串口/OTA 行为 | `services/elab/**` |
| 芯片参数、厂商指纹、平台坑位 | `packs/**`（**不要**写进内核或插件） |
| 工具链命令模板 | `providers/**` |

### 3.3 发布你自己的版本

```bash
cd packages/dsh-elab-cockpit
npm version patch --no-git-tag-version   # 同步 lockfile，不打 git tag
npm publish --registry=https://registry.npmjs.org
```

三条容易踩的：

1. **必须改名**。npm 上 `dsh-elab-cockpit` 已是本仓包名，衍生版用
   `@your-scope/dsh-elab-cockpit` 或 `dsh-elab-cockpit-<you>`；DSH 市场条目按
   `owner/repo#path` 定位，不会和上游冲突。
2. **不要拆散目录结构**。`prepack`（`scripts/copy-license.mjs`）从 `../../LICENSE`、
   `../../NOTICE` 复制到包根；把插件目录单独拿出来发布会导致 `prepack` 找不到许可文件。
3. **`lib/` 是入库产物**。改源码必须重建并一起提交，否则你发的是旧逻辑
   （CI 用 `git diff --exit-code -- lib` 拦这件事，但 fork 没接 CI 就得自己记得）。

### 3.4 合规最小清单（发布前逐条打勾）

- [ ] 包内含 `LICENSE` 与 `NOTICE`，且 `package.json#files` **显式列出 `NOTICE`**
      （npm 只自动带 README/LICENSE，NOTICE 不进 files 就不会进 tarball）
- [ ] `NOTICE` 里的上游归属（Lissio）与协议沿革段落**未被删除**
- [ ] README / CHANGELOG 写明"based on elab-Flow `<commit>`，并已修改"
- [ ] 未使用 elab-Flow 名称、图标（`icon.svg` / `market-icon.png` / `cockpit.ico`）暗示官方
- [ ] 若改了内核字段，`capabilities.meta` 仍可被插件解析（缺失会被判成"内核过旧"）

### 3.5 结构性约束（是门禁，不是风格洁癖）

| 约束 | 谁在拦 |
|---|---|
| 工具层不 import 内核源码，只走 loopback HTTP ICD | `test/boundary.test.mjs` |
| 组件只用 `--elab-*` 令牌；`--dsw-*` 只在 `theme/dsw-map.ts` | `test/style-rules.test.mjs` |
| 芯片知识只写 `packs/**`；内核不为某厂商开分支 | 评审 + `pack.yaml` 协议 |
| 改适配包后重生成 `market/index.json` | `elab pkg index --check` |
| 外置适配包仓库带 `.gitattributes`（`* -text`） | 内容哈希按字节算，换行转换会导致 `sha256` 校验失败 |
| `.github/workflows/elab.yml` 与 `ci/workflows/elab.yml` 逐字一致 | 内核 CI 第一步 diff 两份 |

---

## 4. 本地门禁（提 PR 前自己先跑）

**插件**（cwd = `packages/dsh-elab-cockpit`）：

```bash
npm test
npx tsc -p tsconfig.host.json --noEmit
npx tsc -p tsconfig.client.json --noEmit
npm run build
git diff --exit-code -- lib        # 必须为空
```

> `npm run build` 走 esbuild 打包，**不做完整类型检查**；两条 `tsc --noEmit` 不能省，
> 否则会出现"本地全绿、CI 红"。

**内核**（cwd = 仓库根）：

```bash
python tests/test_serialwidgets.py -v      # 仓库未装 pytest，用 unittest
.\elab.cmd doctor                          # 或 PYTHONPATH=services python -m elab doctor
```

> `elab doctor` 报 `proj.at32_* 未知芯片` 是因为本机没装 `artery/at32` 适配包，**不是代码缺陷**。

---

## 5. 提 PR

1. 从 `main` 切分支，改动尽量小、单一目的（一个 PR 只解决一件事）。
2. 提交信息用 `type(scope): 摘要`，例如 `fix(plugin): 准入改走传输层`、
   `docs(release): 发布复验记录`。**不要**一次提交里混入无关格式化。
3. `git add <具体路径>`，不要 `git add -A`。
4. PR 描述照这四段写——**验证证据比描述重要**：
   - **现象**：什么操作、什么现象（贴日志/抓包/截图）
   - **根因**：结合源码位置说明，别停在"看起来是版本问题"
   - **改动**：改了哪些文件、为什么是这里
   - **验证**：跑了哪些门禁、有没有真机证据（芯片型号 / 端口 / 观察到的输出）
5. 会跑到哪些 CI：

| 改了哪里 | 触发的 workflow |
|---|---|
| `packages/dsh-elab-cockpit/**` | `plugin`（npm ci → test → 双 tsc → build + lib 同步） |
| 其它所有路径 | `elab-flow`（含 workflow 双源一致性守卫 + 内核门禁） |

**不会接受的改动**：把业务逻辑写进工具层、为某一家厂商在核心里开 `if vendor == ...`、
纯格式重排、改 `lib/` 却没改 `src/`（或反之）。

---

## 6. 做芯片适配包（独立仓库）

芯片知识只住在数据层，且**外置包必须是独立 GitHub 仓库**（不能放进 `packs/official/**`）：

1. 按 [★ 市场适配包贡献教程](docs/tutorials/02-市场适配包贡献.md) 写 `pack.yaml` + 芯片 YAML；
2. 仓库带 `.gitattributes`：`* -text`；
3. 到市场索引仓 `xkk6663/elab-pack-market` 提 PR 登记 `name/version/source/sha256/requires/license`；
4. 本地验证：`elab pkg install <source>` → `elab doctor` 不再报未知芯片。

---

## 7. 上游与归属

- 串口监视与调试可视化的部分实现移植自 [Lissio](https://codeberg.org/Horldsence/Lissio)
  （Apache-2.0，commit `edf17b5`）；逐文件改写映射见
  [`docs/design/技术迁移方案_串口监视与调试可视化.md`](docs/design/技术迁移方案_串口监视与调试可视化.md) §11 与 [NOTICE](NOTICE)。
- 你在这些文件上继续修改时，需同时保留上游归属声明。

## 8. 沟通

优先走 GitHub Issues（附版本号：插件 `package.json#version`、内核 `elab doctor` 输出的版本）。
**不要在 issue / PR 里贴 token、私钥、公司内网地址或完整固件**。
