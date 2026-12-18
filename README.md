# shear

Two composable, reproducible UX enhancements for the **[niri](https://github.com/niri-wm/niri)** scrollable-tiling Wayland compositor:

为 **[niri](https://github.com/niri-wm/niri)** 滚动平铺 Wayland 合成器提供两项可自由组合、完全可复现的交互增强：

1. **Overview 2D 全方向地图平移 + 统一固定壁纸背景**（源码补丁 + KDL 配置）
2. **单实例应用窗口自动抽离与就位聚焦**（零外部依赖纯 Python 3 标准库 IPC 调度器 + 应用包装器 + `fuzzel` 全局接入）

---

## 一、功能特性 | Features

### 1. Overview 2D Omnidirectional Map Panning & Unified Backdrop
- **零死区、零锁轴 2D 自由平移**：在 Overview（如鼠标划入左上角热区、四指上滑或 `Mod+O`）下，触控板**双指滑动**、**三指滑动**及**鼠标右键拖拽**均可同时驱动整个画面的水平滚动与工作区垂直切换，指哪滑哪、支持中途任意拐弯。
- **1:1 等向手速校准**：校准了触控板在 Overview 缩放比例下的 X/Y 屏幕像素移动速度，斜向滑动方向与手指轨迹一致。
- **同步柔和弹簧缓冲**：松手保留惯性速度并统一限制 X/Y 弹簧刚度（`stiffness <= 450`）同步柔和落位；较短工作区被连带拖出边界时自动衰减向外速度并平滑弹回。
- **防误跳焦点与退出逻辑**：纯上下滑（水平位移与速度接近 `0`）时保留原有 `active_column_idx`；按 `Enter` 会先结算最近工作区与聚焦窗口再退出 Overview，鼠标左键依然点哪进哪；非 Overview 桌面操作保持原版不变。
- **统一全屏大壁纸背景（[config/overview-backdrop.kdl](config/overview-backdrop.kdl)）**：通过透明工作区底色、关闭工作区阴影及 `place-within-backdrop true`，将壁纸固定在整张 Overview 底层，窗口直接浮于统一画布上自由移动。

### 2. Smart Single-Instance Window Pulling (`niri-pull-window` / `niri-launch-or-focus`)
- **解决痛点**：在 niri 下从文件管理器（如 Thunar）、终端或 `fuzzel` 打开第二个文件 / 再次点击已运行的单实例应用（如 ONLYOFFICE、Firefox、Zed、微信等）时，旧窗口常停留在别的工作区或只标 `urgent` 而没有切到眼前。
- **自动单独抽离并调至眼前下一列**：
  - 仅使用 Python 3 标准库直连 `$NIRI_SOCKET`（**零新增第三方依赖**，兼容 OpenRC 与 systemd）。
  - 检测到单实例应用已有窗口且未新开窗口时，自动把目标窗口从原工作区或堆叠列中**单独抽离**（`MoveWindowToWorkspace(..., focus: false)` + 必要时 `ConsumeOrExpelWindowRight`），放到当前聚焦窗口右侧下一列（`anchor_col + 1`）并聚焦。
  - 若目标应用尚未运行、传入 `--new-window` / `--new` / `--help` 等新窗/帮助参数、或实际监听到创建了新窗口，则直接放行原程序，不干预。
- **Firefox 复用自动开新标签**：[wrappers/firefox-bin](wrappers/firefox-bin) 在检测到无 URL/动作参数且 Firefox 已运行时，通过 `--existing-append-arg '--new-tab' --existing-append-arg 'about:newtab'` 直接在已有窗口新建标签页并拉至当前窗口右侧聚焦。
- **全局 `fuzzel` 启动器接入**：[bin/niri-launch-or-focus](bin/niri-launch-or-focus) 可作为 `fuzzel.ini` 的 `launch-prefix`，自动依据 `DESKTOP_ENTRY_ID`、`StartupWMClass`、`Terminal=true` 子进程与 `/proc` 匹配已有窗口，同时显式放行 `foot`、`thunar`、`DESKTOP_ENTRY_ACTION` 等多窗入口。

---

## 二、仓库结构 | Repository Layout

```text
shear/
├── bin/
│   ├── niri-pull-window          # 纯 Python 3 标准库 IPC 窗口调度器
│   └── niri-launch-or-focus      # 指向 niri-pull-window 的 fuzzel 启动器入口软链
├── config/
│   ├── overview-backdrop.kdl     # Overview 统一大壁纸 KDL 配置片段
│   └── fuzzel-snippet.ini        # fuzzel launch-prefix 配置示例
├── patches/
│   └── niri-26.04-overview-2d-pan.patch  # niri 26.04 源码补丁（含 Rust 单元测试）
├── scripts/
│   ├── install.sh                # 模块化安装脚本（支持 --dry-run）
│   ├── uninstall.sh              # 模块化卸载与 Gentoo 原版快速回退脚本
│   └── verify.sh                 # 语法、脱敏检查与 27 项 Mock IPC 单元测试
├── tests/
│   └── test_niri_pull_window.py  # 基于 Mock niri IPC 服务器的离线单测套件
├── wrappers/                     # 可移植应用包装脚本（firefox-bin, onlyoffice, zedit 等）
└── .github/workflows/ci.yml      # GitHub Actions 自动化验证与上游 v26.04 补丁校验
```

---

## 三、环境要求 | Compatibility

- **Compositor**: `niri 26.04`（补丁针对 `v26.04` 制作并通过 Rust 单元测试；`niri-pull-window` 适用于支持标准 JSON IPC 的 `niri` 版本）
- **Python**: Python 3.10+（仅使用标准库）
- **Init / Distro**: 完全兼容 Gentoo（OpenRC / systemd）及其他任意 Linux 发行版

---

## 四、可复现安装指南 | Reproducible Installation

```bash
git clone https://github.com/THwo0t/shear.git
cd shear
```

### 方式 A：Gentoo（Portage 自动快照 + 用户补丁，一键安装与秒级回退）

先演练检查：

```bash
./scripts/install.sh --dry-run --all
```

正式安装全部功能（会提示输入一次 `sudo` 密码；在覆盖系统包前会自动用 `quickpkg` 备份原版 `=gui-wm/niri-26.04`）：

```bash
./scripts/install.sh --all
```

> 安装 `--gentoo-patch` 后，注销并重新登录即可启用新版 `niri`。若只想要其中部分能力，可按需组合：`--window-pull`、`--fuzzel`、`--backdrop`、`--gentoo-patch`。

如需完整卸载并**秒级恢复未打补丁的原版 `niri-26.04`**：

```bash
./scripts/uninstall.sh --all
```

### 方式 B：其他发行版 / 手动源码编译 niri

1. **安装窗口调度器、包装器与统一大壁纸配置**：

   ```bash
   ./scripts/install.sh --window-pull --fuzzel --backdrop
   ```

   确保 `${XDG_BIN_HOME:-$HOME/.local/bin}` 位于你的 `PATH` 最前方（位于 `/usr/bin` 之前）。

2. **将 2D Overview 补丁打到上游 `niri v26.04` 源码并测试编译**：

   ```bash
   git clone --depth 1 --branch v26.04 https://github.com/niri-wm/niri.git
   cd niri
   git apply /path/to/shear/patches/niri-26.04-overview-2d-pan.patch
   RAYON_NUM_THREADS=2 cargo test --lib -- --test-threads=2 --skip=::egl
   cargo build --release
   ```

---

## 五、本地验证 | Verification

运行仓库自带的语法检查、可移植性检查与 27 项 Mock niri IPC 单元测试：

```bash
./scripts/verify.sh
```

若使用 Gentoo 本地源码或上游 `niri v26.04` 源码树验证 Rust 侧补丁：

```bash
patch --dry-run -d /path/to/niri-26.04 -p1 < patches/niri-26.04-overview-2d-pan.patch
```

---

## 六、License

Licensed under **GNU General Public License v3.0 or later** ([LICENSE](LICENSE)), matching upstream `niri`.
