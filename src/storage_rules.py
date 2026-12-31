"""Ubuntu 存储空间知识库、安全分级与受保护路径规则。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

SAFE = "safe"
REVIEW = "review"
PROTECTED = "protected"

SAFETY_LABELS = {
    SAFE: "放心清理",
    REVIEW: "按需清理",
    PROTECTED: "重要保留",
}

LARGE_FILE_CATEGORIES = {
    "all": "全部类型",
    "installer": "安装包与镜像",
    "archive": "压缩归档",
    "media": "视频与媒体",
    "model": "模型与数据",
    "log": "日志与缓存",
    "other": "其他文件",
}

_INSTALLER_EXTS = frozenset({
    ".deb", ".rpm", ".appimage", ".iso", ".img", ".run", ".whl", ".snap", ".flatpak", ".exe", ".msi", ".dmg",
})
_ARCHIVE_EXTS = frozenset({
    ".zip", ".tar", ".gz", ".tgz", ".xz", ".bz2", ".zst", ".7z", ".rar", ".lz4",
})
_MEDIA_EXTS = frozenset({
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".m4v", ".ts",
    ".wav", ".flac", ".mp3", ".aac", ".ogg", ".psd", ".xcf", ".blend",
})
_MODEL_EXTS = frozenset({
    ".pt", ".pth", ".onnx", ".safetensors", ".gguf", ".ckpt", ".h5", ".hdf5",
    ".parquet", ".npz", ".npy", ".pkl", ".pickle", ".usd", ".usda", ".usdc",
    ".bag", ".mcap", ".db", ".sqlite", ".sqlite3", ".bin", ".weights",
})
_LOG_EXTS = frozenset({".log", ".out", ".core", ".dmp", ".dump", ".trace", ".prof", ".cache"})

# Chromium / Electron 应用常把数 GB 缓存写在 ~/.config/<App>/ 里，和账号设置混在一起。
# 只把明确属于缓存的子目录列为安全清理项，绝不碰 Cookies、Local Storage、Login Data、Preferences 等。
ELECTRON_CACHE_SUBDIRS = (
    "Cache",
    "Code Cache",
    "GPUCache",
    "GrShaderCache",
    "ShaderCache",
    "DawnCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "CachedData",
    "CachedExtensionVSIXs",
    "CachedProfilesData",
    "Crashpad/completed",
    "Crashpad/pending",
    "Crashpad/new",
    "Service Worker/CacheStorage",
    "Service Worker/ScriptCache",
    "Cache/Cache_Data",
    "Default/Cache",
    "Default/Code Cache",
    "Default/GPUCache",
    "Default/Service Worker/CacheStorage",
    "Default/Service Worker/ScriptCache",
)

# 禁止在界面中整目录移入回收站的关键路径（相对于 HOME）。
_PROTECTED_REL_PATHS = frozenset({
    ".",
    ".config",
    ".local",
    ".local/share",
    ".local/bin",
    ".local/state",
    ".ssh",
    ".gnupg",
    ".pki",
    ".mozilla",
    ".thunderbird",
    ".kube",
    ".aws",
    ".docker",
    ".local/share/Trash",
    ".local/share/keyrings",
    ".local/share/applications",
    ".local/share/ubuntu-app-manager",
    ".config/ubuntu-app-manager",
    ".config/dconf",
    ".config/autostart",
    ".config/pulse",
    ".config/systemd",
    ".config/ibus",
    ".config/fcitx",
    ".config/fcitx5",
    "Desktop",
    "桌面",
    "Documents",
    "文档",
    "Downloads",
    "下载",
    "Pictures",
    "图片",
    "Music",
    "音乐",
    "Videos",
    "视频",
    "Public",
    "公共",
    "Templates",
    "模板",
})


# 递归保护的关键子树（其内部子文件也不允许在界面中直接移除）。
_PROTECTED_SUBTREES: tuple[tuple[str, ...], ...] = (
    (".ssh",),
    (".gnupg",),
    (".pki",),
    (".kube",),
    (".aws",),
    (".local", "share", "keyrings"),
    (".local", "share", "Trash"),
    (".local", "share", "ubuntu-app-manager"),
    (".config", "dconf"),
    (".config", "ubuntu-app-manager"),
)
@dataclass(frozen=True)
class PathExplanation:
    title: str
    category: str
    safety: str
    summary: str
    impact: str
    is_hidden: bool = False


@dataclass(frozen=True)
class KnownCacheRule:
    id: str
    title: str
    group: str  # "cache" | "dev" | "trash" | "system"
    rel_paths: tuple[str, ...]
    safety: str
    summary: str
    impact: str
    icon: str = "folder"
    app_hint: str = ""


@dataclass(frozen=True)
class AppStorageSpec:
    key: str
    name: str
    icon: str
    match_tokens: tuple[str, ...]
    config_dirs: tuple[str, ...] = ()
    cache_dirs: tuple[str, ...] = ()
    data_dirs: tuple[str, ...] = ()
    extra_safe_subpaths: tuple[str, ...] = ()
    note: str = ""


# 顶层主目录中常见隐藏目录和文件夹的通俗中文说明。
_TOP_LEVEL_EXPLANATIONS: dict[str, tuple[str, str, str, str, str]] = {
    ".cache": (
        "应用临时缓存目录", "缓存", SAFE,
        "各类浏览器、开发工具和桌面软件存放临时缓存的地方。",
        "其中的子目录大多可放心清理，删掉后软件会自动重新生成，不丢失账号和文档。",
    ),
    ".config": (
        "软件设置与账号配置", "配置", PROTECTED,
        "存放绝大多数软件的设置、登录状态、浏览器配置和部分 Electron 缓存。",
        "切勿整目录删除！如需瘦身，请在「清理建议」中只清理里面的缓存子目录。",
    ),
    ".local": (
        "用户本地程序与数据", "应用数据", PROTECTED,
        "包含回收站、用户级安装程序、Python 用户包和各类软件本地数据。",
        "切勿整目录删除，请点进子目录按具体软件核对。",
    ),
    ".ssh": (
        "SSH 密钥与主机配置", "密钥", PROTECTED,
        "保存连接服务器和 Git 仓库所需的私钥、公钥和配置。",
        "极其重要，删除后将无法登录对应服务器或推送代码。",
    ),
    ".gnupg": (
        "GPG 加密与签名密钥", "密钥", PROTECTED,
        "保存系统加密和提交签名密钥。",
        "极其重要，请勿删除。",
    ),
    ".npm": (
        "npm (Node.js) 包缓存", "开发缓存", REVIEW,
        "存放 npm 下载过的依赖包缓存（主要在 _cacache 目录）。",
        "其中的 _cacache 缓存可在「清理建议」中放心清理，下次安装会自动重新拉取。",
    ),
    ".nv": (
        "NVIDIA 显卡着色器缓存", "缓存", SAFE,
        "NVIDIA 驱动为 CUDA 和 OpenGL/Vulkan 生成的编译缓存。",
        "可安全清理，下次运行 GPU 程序时会自动重建（首次启动可能略慢几秒）。",
    ),
    ".vscode": (
        "VS Code 已安装扩展", "开发工具", REVIEW,
        "保存 VS Code 安装的所有插件扩展文件。",
        "删除后需要重新下载所有插件，设置本身保存在 ~/.config/Code。",
    ),
    ".vscode-server": (
        "VS Code 远程服务组件", "开发工具", REVIEW,
        "VS Code Remote SSH/WSL 服务端程序及远程扩展。",
        "如果不再远程连接本机可清理，需要时会自动重新安装。",
    ),
    ".cargo": (
        "Rust Cargo 工具与缓存", "开发工具", REVIEW,
        "存放 Rust 包索引、源码缓存和 cargo 安装的命令行工具。",
        "其中的 registry/cache 可放心清理，bin/ 下的工具请勿整目录删除。",
    ),
    ".rustup": (
        "Rust 工具链", "开发工具", PROTECTED,
        "存放已安装的 Rust 编译器与标准库版本。",
        "删除后无法编译 Rust 项目，建议通过 rustup 命令管理旧版本。",
    ),
    ".gradle": (
        "Gradle 构建缓存", "开发缓存", REVIEW,
        "存放 Java/Android 项目的 Gradle 依赖和构建缓存。",
        "caches/ 可安全清理，下次构建时会重新下载依赖。",
    ),
    ".m2": (
        "Maven 依赖仓库缓存", "开发缓存", REVIEW,
        "存放 Maven 下载的本地依赖 jar 包。",
        "repository/ 可按需清理，下次构建会自动重新下载。",
    ),
    "anaconda3": (
        "Anaconda Python 环境", "开发工具", PROTECTED,
        "包含 Conda 基础环境和所有虚拟环境，通常占用数十 GB。",
        "请勿直接删除整个目录！其中的 pkgs/ 安装包缓存可在「清理建议」安全清理，旧环境建议用 conda env remove 移除。",
    ),
    "miniconda3": (
        "Miniconda Python 环境", "开发工具", PROTECTED,
        "包含 Conda 虚拟环境和包缓存。",
        "请勿直接删除整个目录，可在「清理建议」中清理 pkgs/ 缓存。",
    ),
    "miniforge3": (
        "Miniforge Python 环境", "开发工具", PROTECTED,
        "包含 Conda/Mamba 虚拟环境和包缓存。",
        "请勿直接删除整个目录，可在「清理建议」中清理 pkgs/ 缓存。",
    ),
    "mambaforge": (
        "Mambaforge Python 环境", "开发工具", PROTECTED,
        "包含 Mamba 虚拟环境和包缓存。",
        "请勿直接删除整个目录，可在「清理建议」中清理 pkgs/ 缓存。",
    ),
    "snap": (
        "Snap 应用用户数据", "应用数据", REVIEW,
        "每个 Snap 应用在这里保存个人配置和用户级数据。",
        "请进入内部按具体应用核对；已卸载的 Snap 应用目录可考虑清理。",
    ),
    ".docker": (
        "Docker 客户端配置", "开发工具", PROTECTED,
        "保存 Docker 登录凭据和 CLI 插件配置。",
        "镜像与容器数据通常在 /var/lib/docker，请使用 docker system prune 清理。",
    ),
    ".mozilla": (
        "Firefox 浏览器配置", "浏览器", PROTECTED,
        "保存书签、密码、历史记录和扩展插件。",
        "重要个人数据，切勿整目录删除；缓存位于 ~/.cache/mozilla。",
    ),
    ".xwechat": (
        "微信本地数据目录", "聊天数据", PROTECTED,
        "保存 Linux 版微信的聊天记录、图片、文件和缓存。",
        "可能包含重要聊天文件，请进入内部核对或先在微信设置中清理缓存。",
    ),
    ".t3": (
        "T3 Code 本地数据与缓存", "开发工具", REVIEW,
        "保存 T3 Code 的运行环境、工作区数据和会话缓存。",
        "请进入子目录核对后再清理，避免误删工作历史。",
    ),
    ".codex": (
        "Codex 本地数据目录", "开发工具", REVIEW,
        "保存 Codex CLI 的会话、配置和缓存。",
        "请进入子目录核对后再清理。",
    ),
    ".gemini": (
        "Gemini / Antigravity 工具目录", "开发工具", REVIEW,
        "保存 Gemini/AGY 工具配置、技能和本地组件。",
        "请进入子目录核对，勿整目录误删。",
    ),
    ".trae-cn": (
        "TRAE CN 本地数据", "开发工具", REVIEW,
        "保存 TRAE 编辑器插件与本地状态。",
        "请进入子目录核对，如已卸载对应软件可移至回收站。",
    ),
    ".qoder": (
        "Qoder 本地数据", "开发工具", REVIEW,
        "保存 Qoder 插件与运行数据。",
        "请进入子目录核对，如已卸载对应软件可移至回收站。",
    ),
    ".qoder-cn": (
        "Qoder CN 本地数据", "开发工具", REVIEW,
        "保存 Qoder CN 插件与运行数据。",
        "请进入子目录核对，如已卸载对应软件可移至回收站。",
    ),
    ".marscode": (
        "MarsCode 本地数据", "开发工具", REVIEW,
        "保存 MarsCode 插件和缓存数据。",
        "请进入子目录核对，如已卸载对应软件可移至回收站。",
    ),
    ".workbuddy": (
        "WorkBuddy 本地数据", "开发工具", REVIEW,
        "保存 WorkBuddy 工具本地数据。",
        "请进入子目录核对。",
    ),
    ".gazebo": (
        "Gazebo 仿真模型缓存", "开发缓存", REVIEW,
        "保存 Gazebo 下载的 3D 模型和仿真缓存。",
        "如果不做仿真或可重新下载模型，可按需清理。",
    ),
    "下载": (
        "下载文件夹", "个人文件", REVIEW,
        "浏览器和聊天软件默认下载位置，最容易堆积用完即忘的安装包与压缩包。",
        "请进入内部挑选不需要的安装包、压缩包或旧文件清理。",
    ),
    "Downloads": (
        "下载文件夹", "个人文件", REVIEW,
        "浏览器和聊天软件默认下载位置，最容易堆积用完即忘的安装包与压缩包。",
        "请进入内部挑选不需要的安装包、压缩包或旧文件清理。",
    ),
    "文档": ("个人文档", "个人文件", PROTECTED, "存放个人文档与资料。", "重要个人文件，请逐个文件核对。"),
    "Documents": ("个人文档", "个人文件", PROTECTED, "存放个人文档与资料。", "重要个人文件，请逐个文件核对。"),
    "桌面": ("桌面文件", "个人文件", PROTECTED, "桌面上的快捷方式和文件。", "请进入内部逐项核对。"),
    "Desktop": ("桌面文件", "个人文件", PROTECTED, "桌面上的快捷方式和文件。", "请进入内部逐项核对。"),
    "图片": ("个人图片", "个人文件", PROTECTED, "存放照片、截图等图片。", "重要个人文件，请逐项核对。"),
    "Pictures": ("个人图片", "个人文件", PROTECTED, "存放照片、截图等图片。", "重要个人文件，请逐项核对。"),
    "视频": ("个人视频", "个人文件", PROTECTED, "存放录屏和视频文件。", "请进入内部按需清理旧视频。"),
    "Videos": ("个人视频", "个人文件", PROTECTED, "存放录屏和视频文件。", "请进入内部按需清理旧视频。"),
    "音乐": ("个人音乐", "个人文件", PROTECTED, "存放音频和音乐文件。", "重要个人文件，请逐项核对。"),
    "Music": ("个人音乐", "个人文件", PROTECTED, "存放音频和音乐文件。", "重要个人文件，请逐项核对。"),
}

# ~/.cache 下常见子目录的友好中文名与说明。
CACHE_SUBDIR_INFO: dict[str, tuple[str, str, str]] = {
    "thumbnails": ("系统缩略图缓存", "文件管理器为图片和视频生成的预览缩略图。", "清理后浏览文件夹会自动重新生成，无任何数据损失。"),
    "pip": ("Python pip 下载缓存", "pip 安装 Python 包时缓存的 wheel 与源码包。", "清理后不影响已安装的包，下次安装相同包时会重新下载。"),
    "uv": ("Python uv 包缓存", "uv 工具下载和解压的 Python 依赖缓存。", "清理后不影响已有虚拟环境，下次用 uv 安装时会重新拉取。"),
    "google-chrome": ("Chrome 网页缓存", "Chrome 浏览器缓存的网页资源和脚本。", "不会删除书签、密码或登录状态，重新访问网页时自动重建。"),
    "microsoft-edge": ("Edge 网页缓存", "Edge 浏览器缓存的网页资源和脚本。", "不会删除书签、密码或登录状态，重新访问网页时自动重建。"),
    "chromium": ("Chromium 网页缓存", "Chromium 浏览器缓存的网页资源。", "不会删除书签、密码或登录状态。"),
    "mozilla": ("Firefox 网页缓存", "Firefox 浏览器缓存的网页资源。", "不会删除书签、密码或登录状态。"),
    "RoxyBrowser": ("RoxyBrowser 缓存", "RoxyBrowser 浏览器临时缓存文件。", "不影响浏览器配置与书签，建议关闭浏览器后清理。"),
    "LarkShell": ("飞书 (Lark) 缓存", "飞书客户端的临时缓存文件。", "清理后不影响云端消息和账号，图片需重新加载。"),
    "copilot": ("GitHub Copilot 缓存", "Copilot 语言服务与补全组件缓存。", "清理后重启编辑器会按需重新下载组件。"),
    "codex-runtimes": ("Codex 运行时缓存", "Codex 本地下载的运行时环境缓存。", "清理后如果再次使用对应版本会自动重新下载。"),
    "Codex": ("Codex 缓存", "Codex 应用缓存文件。", "可安全清理，不影响账号。"),
    "vscode-cpptools": ("VS Code C/C++ 索引缓存", "C/C++ 插件为代码补全生成的 IntelliSense 缓存。", "清理后打开 C/C++ 项目时会自动重建索引。"),
    "ov": ("Omniverse / Isaac Sim 缓存", "Omniverse 资产、着色器和运行缓存。", "清理后下次启动仿真器会重新编译着色器和拉取缓存。"),
    "huggingface": ("Hugging Face 模型缓存", "下载过的开源大模型权重与数据集缓存。", "如果不再需要本地缓存的模型可清理；再次加载需重新下载。"),
    "torch": ("PyTorch 缓存", "PyTorch 下载的预训练权重和编译缓存。", "清理后再次调用对应模型会重新下载。"),
    "ms-playwright": ("Playwright 浏览器内核", "Playwright 自动化测试下载的浏览器副本。", "清理后若需要运行 Playwright 需重新执行 playwright install。"),
    "mesa_shader_cache": ("Mesa 图形着色器缓存", "Linux 图形驱动生成的着色器编译缓存。", "可安全清理，程序运行时自动重建。"),
    "mesa_shader_cache_db": ("Mesa 图形着色器缓存", "Linux 图形驱动生成的着色器数据库缓存。", "可安全清理，程序运行时自动重建。"),
    "yarn": ("Yarn 包缓存", "Yarn 下载的 JavaScript 依赖缓存。", "不影响已有项目，下次安装时重新下载。"),
    "pnpm": ("pnpm 缓存", "pnpm 临时缓存文件。", "可安全清理。"),
    "npm": ("npm 缓存", "npm 临时缓存文件。", "可安全清理。"),
    "go-build": ("Go 编译缓存", "Go 编译器生成的构建中间缓存。", "清理后不影响已编译程序，下次 go build 会稍慢一次。"),
    "typescript": ("TypeScript 类型缓存", "编辑器自动拉取的 TypeScript 类型定义缓存。", "清理后按需自动重建。"),
    "electron": ("Electron 下载缓存", "构建 Electron 应用时缓存的二进制包。", "清理后仅影响下次重新下载 Electron。"),
    "fontconfig": ("字体索引缓存", "系统字体渲染索引缓存。", "清理后系统会自动快速重建。"),
    "gstreamer-1.0": ("多媒体插件缓存", "GStreamer 音视频解码器注册缓存。", "清理后自动重建。"),
    "ubuntu-report": ("Ubuntu 报告缓存", "系统信息汇报临时缓存。", "可安全清理。"),
    "tracker3": ("文件搜索索引缓存", "GNOME 文件内容搜索索引。", "清理后系统会在空闲时重建索引。"),
}

# 明确声明的固定安全/按需清理规则（用户目录内）。
KNOWN_USER_CACHE_RULES: tuple[KnownCacheRule, ...] = (
    KnownCacheRule(
        id="user:trash",
        title="系统回收站",
        group="trash",
        rel_paths=(".local/share/Trash/files", ".local/share/Trash/info"),
        safety=REVIEW,
        summary="此前删除但尚未彻底释放磁盘空间的文件都停留在回收站中。",
        impact="清空回收站会永久删除里面的文件，无法再还原。请先确认没有需要找回的资料。",
        icon="user-trash",
    ),
    KnownCacheRule(
        id="user:thumbnails",
        title="系统缩略图缓存",
        group="cache",
        rel_paths=(".cache/thumbnails",),
        safety=SAFE,
        summary="文件管理器为图片、PDF 和视频生成的缩略图缓存。",
        impact="清理后不会影响任何原文件，打开文件夹时会按需重新生成。",
        icon="image-x-generic",
    ),
    KnownCacheRule(
        id="dev:pip",
        title="Python pip 下载缓存",
        group="dev",
        rel_paths=(".cache/pip",),
        safety=SAFE,
        summary="使用 pip 安装 Python 包时留下的历史安装包缓存。",
        impact="不影响已安装的 Python 环境，下次重装相同包时会重新下载。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:uv",
        title="Python uv 包缓存",
        group="dev",
        rel_paths=(".cache/uv",),
        safety=SAFE,
        summary="uv 包管理器下载和解压的依赖缓存。",
        impact="不影响已有虚拟环境，下次用 uv 安装依赖时会重新拉取。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:npm",
        title="npm (Node.js) 下载缓存",
        group="dev",
        rel_paths=(".npm/_cacache", ".npm/_logs", ".cache/npm"),
        safety=SAFE,
        summary="npm 下载过的 JavaScript 依赖缓存与日志，不触碰全局命令或配置。",
        impact="不影响已安装的 npm 全局工具或项目依赖。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:pnpm",
        title="pnpm 全局存储缓存",
        group="dev",
        rel_paths=(".cache/pnpm", ".local/share/pnpm/store"),
        safety=REVIEW,
        summary="pnpm 内容寻址依赖存储和下载缓存。",
        impact="若当前有使用 pnpm 硬链接的项目，清理 store 不会破坏已有文件，但新装依赖需重新下载。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:yarn",
        title="Yarn 下载缓存",
        group="dev",
        rel_paths=(".cache/yarn",),
        safety=SAFE,
        summary="Yarn 包管理器缓存的离线包文件。",
        impact="不影响已有项目依赖。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:conda-pkgs",
        title="Conda 安装包缓存 (pkgs)",
        group="dev",
        rel_paths=("anaconda3/pkgs", "miniconda3/pkgs", "miniforge3/pkgs", "mambaforge/pkgs", ".conda/pkgs"),
        safety=SAFE,
        summary="Anaconda/Miniconda 安装包时保留的原始压缩包与解包副本，只清缓存，不动虚拟环境。",
        impact="不影响已创建的 Conda 虚拟环境运行（Linux 硬链接保留在各环境目录中），新装包时需重新下载。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:cargo",
        title="Rust Cargo 下载缓存",
        group="dev",
        rel_paths=(".cargo/registry/cache", ".cargo/registry/src"),
        safety=SAFE,
        summary="Cargo 编译项目时缓存的 crate 压缩包和解压源码。",
        impact="不影响已安装的 Rust 工具，下次构建时会重新拉取。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:go-build",
        title="Go 编译缓存",
        group="dev",
        rel_paths=(".cache/go-build",),
        safety=SAFE,
        summary="Go 编译器生成的中间构建产物缓存。",
        impact="不影响已编译程序，下次编译时自动重建。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:gradle",
        title="Gradle 依赖缓存",
        group="dev",
        rel_paths=(".gradle/caches",),
        safety=SAFE,
        summary="Gradle 下载的依赖和构建缓存。",
        impact="下次构建 Java/Android 项目时会自动重新下载。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:nvidia",
        title="NVIDIA 显卡着色器缓存",
        group="cache",
        rel_paths=(".nv/ComputeCache", ".nv/GLCache"),
        safety=SAFE,
        summary="NVIDIA 驱动编译的 CUDA 和图形着色器缓存。",
        impact="可放心清理，运行 GPU 程序时会自动重建。",
        icon="video-display",
    ),
    KnownCacheRule(
        id="dev:vscode-cpptools",
        title="VS Code C/C++ 代码索引缓存",
        group="dev",
        rel_paths=(".cache/vscode-cpptools",),
        safety=SAFE,
        summary="VS Code C/C++ 插件生成的 IntelliSense 符号索引缓存。",
        impact="清理后再次打开 C/C++ 项目时会自动重建。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:copilot",
        title="GitHub Copilot 缓存",
        group="dev",
        rel_paths=(".cache/copilot",),
        safety=SAFE,
        summary="Copilot 扩展下载的本地服务组件与缓存。",
        impact="清理后重启编辑器会按需自动恢复。",
        icon="utilities-terminal",
    ),
    KnownCacheRule(
        id="dev:huggingface",
        title="Hugging Face 本地模型缓存",
        group="dev",
        rel_paths=(".cache/huggingface",),
        safety=REVIEW,
        summary="之前通过 Hugging Face 下载的大模型权重与数据集，通常占用数 GB。",
        impact="清理后会释放大量空间，但下次使用这些模型需要重新从网络下载。",
        icon="drive-harddisk",
    ),
    KnownCacheRule(
        id="dev:torch",
        title="PyTorch 模型与编译缓存",
        group="dev",
        rel_paths=(".cache/torch",),
        safety=REVIEW,
        summary="PyTorch 下载的预训练权重与内核缓存。",
        impact="清理后再次加载对应预训练模型需重新下载。",
        icon="drive-harddisk",
    ),
    KnownCacheRule(
        id="dev:playwright",
        title="Playwright 浏览器缓存",
        group="dev",
        rel_paths=(".cache/ms-playwright",),
        safety=REVIEW,
        summary="Playwright 自动化工具下载的独立浏览器内核。",
        impact="如不再运行 Playwright 自动化脚本可清理。",
        icon="web-browser",
    ),
    KnownCacheRule(
        id="dev:omniverse",
        title="Omniverse / Isaac Sim 缓存",
        group="dev",
        rel_paths=(".cache/ov",),
        safety=SAFE,
        summary="Omniverse / Isaac Sim 运行时生成的着色器与资源缓存。",
        impact="清理后下次启动仿真器会重新编译缓存，不影响项目代码。",
        icon="applications-graphics",
    ),
)

# 常见桌面/开发应用的分散存储位置映射，用于「按应用」视图。
APP_STORAGE_SPECS: tuple[AppStorageSpec, ...] = (
    AppStorageSpec(
        "vscode", "Visual Studio Code", "com.visualstudio.code",
        ("code", "vscode", "visual studio code"),
        config_dirs=(".config/Code",),
        cache_dirs=(".cache/vscode-cpptools",),
        data_dirs=(".vscode", ".vscode-server"),
        note="扩展位于 ~/.vscode，配置和 Electron 缓存在 ~/.config/Code。",
    ),
    AppStorageSpec(
        "chrome", "Google Chrome", "google-chrome",
        ("google-chrome", "chrome"),
        config_dirs=(".config/google-chrome", ".config/google-chrome-headless"),
        cache_dirs=(".cache/google-chrome",),
        note="书签和密码在 ~/.config/google-chrome，网页缓存在 ~/.cache/google-chrome。",
    ),
    AppStorageSpec(
        "edge", "Microsoft Edge", "microsoft-edge",
        ("microsoft-edge", "msedge", "edge"),
        config_dirs=(".config/microsoft-edge",),
        cache_dirs=(".cache/microsoft-edge",),
        note="书签和密码在 ~/.config/microsoft-edge，网页缓存在 ~/.cache/microsoft-edge。",
    ),
    AppStorageSpec(
        "firefox", "Firefox 浏览器", "firefox",
        ("firefox", "mozilla"),
        config_dirs=(".mozilla/firefox",),
        cache_dirs=(".cache/mozilla",),
        data_dirs=("snap/firefox",),
        note="书签与配置保存在 ~/.mozilla/firefox，网页缓存在 ~/.cache/mozilla。",
    ),
    AppStorageSpec(
        "roxybrowser", "RoxyBrowser", "web-browser",
        ("roxybrowser", "roxy"),
        config_dirs=(".config/RoxyBrowser",),
        cache_dirs=(".cache/RoxyBrowser",),
        note="配置在 ~/.config/RoxyBrowser，缓存在 ~/.cache/RoxyBrowser。",
    ),
    AppStorageSpec(
        "lark", "飞书 (Lark)", "bytedance-feishu",
        ("feishu", "lark", "larkshell"),
        config_dirs=(".config/LarkShell", ".config/bytedance-feishu"),
        cache_dirs=(".cache/LarkShell",),
        note="客户端缓存和本地数据主要分布在 ~/.config/LarkShell 和 ~/.cache/LarkShell。",
    ),
    AppStorageSpec(
        "qq", "QQ", "qq",
        ("qq", "linuxqq"),
        config_dirs=(".config/QQ",),
        cache_dirs=(".cache/QQ",),
        note="聊天数据与图片缓存位于 ~/.config/QQ，建议仅清理缓存或先备份聊天文件。",
    ),
    AppStorageSpec(
        "wechat", "微信", "wechat",
        ("wechat", "xwechat"),
        config_dirs=(".config/wechat",),
        cache_dirs=(".cache/wechat",),
        data_dirs=(".xwechat",),
        note="微信聊天记录和文件通常位于 ~/.xwechat。",
    ),
    AppStorageSpec(
        "trae", "TRAE CN", "utilities-terminal",
        ("trae", "trae-cn", "traecli"),
        config_dirs=(".config/Trae CN", ".config/Trae"),
        cache_dirs=(".cache/Trae CN", ".cache/Trae"),
        data_dirs=(".trae-cn", ".local/share/traecli"),
        note="编辑器数据分布在 ~/.config/Trae CN 和 ~/.trae-cn。",
    ),
    AppStorageSpec(
        "qoder", "Qoder", "utilities-terminal",
        ("qoder", "qodercn"),
        config_dirs=(".config/com.qodercn.app.stable", ".config/Qoder"),
        cache_dirs=(".cache/com.qodercn.app.stable", ".cache/Qoder"),
        data_dirs=(".qoder", ".qoder-cn"),
        note="配置在 ~/.config，扩展和状态在 ~/.qoder 与 ~/.qoder-cn。",
    ),
    AppStorageSpec(
        "t3code", "T3 Code", "utilities-terminal",
        ("t3code", "t3-code"),
        config_dirs=(".config/t3code-v2", ".config/t3-code"),
        cache_dirs=(".cache/t3code-v2",),
        data_dirs=(".t3",),
        note="工作区和运行数据分布在 ~/.t3 与 ~/.config/t3code-v2。",
    ),
    AppStorageSpec(
        "conda", "Anaconda / Miniconda", "utilities-terminal",
        ("anaconda", "miniconda", "conda"),
        data_dirs=("anaconda3", "miniconda3", "miniforge3", "mambaforge"),
        extra_safe_subpaths=("anaconda3/pkgs", "miniconda3/pkgs", "miniforge3/pkgs", "mambaforge/pkgs"),
        note="虚拟环境在主目录的 anaconda3/miniconda3 中，pkgs/ 是可安全清理的安装包缓存。",
    ),
    AppStorageSpec(
        "steam", "Steam", "steam",
        ("steam",),
        cache_dirs=(".cache/Steam",),
        data_dirs=(".local/share/Steam", ".steam"),
        note="客户端和游戏库位于 ~/.local/share/Steam。",
    ),
    AppStorageSpec(
        "telegram", "Telegram", "telegram",
        ("telegram",),
        data_dirs=(".local/share/TelegramDesktop",),
        cache_dirs=(".cache/TelegramDesktop",),
        note="媒体缓存和本地会话位于 ~/.local/share/TelegramDesktop。",
    ),
    AppStorageSpec(
        "discord", "Discord", "discord",
        ("discord",),
        config_dirs=(".config/discord",),
        cache_dirs=(".cache/discord",),
        note="Discord 缓存和配置位于 ~/.config/discord。",
    ),
    AppStorageSpec(
        "obsidian", "Obsidian", "obsidian",
        ("obsidian",),
        config_dirs=(".config/obsidian",),
        cache_dirs=(".cache/obsidian",),
        note="仅包含应用配置和缓存，你的笔记仓库不受影响。",
    ),
    AppStorageSpec(
        "cursor", "Cursor", "cursor",
        ("cursor",),
        config_dirs=(".config/Cursor",),
        cache_dirs=(".cache/Cursor",),
        data_dirs=(".cursor",),
        note="扩展位于 ~/.cursor，设置与缓存位于 ~/.config/Cursor。",
    ),
    AppStorageSpec(
        "omniverse", "NVIDIA Omniverse / Isaac Sim", "applications-graphics",
        ("isaacsim", "omniverse", "ov"),
        cache_dirs=(".cache/ov",),
        data_dirs=("isaacsim", ".local/share/ov"),
        note="仿真器程序在 ~/isaacsim，可清理缓存位于 ~/.cache/ov。",
    ),
)


def is_hidden_rel(rel: Path) -> bool:
    return any(part.startswith(".") for part in rel.parts if part not in (".", ".."))


def is_protected_path(path: Path, home: Path | None = None) -> bool:
    """判断路径是否属于绝不允许直接整目录移入回收站的关键路径。"""
    home_root = (home or Path.home()).resolve()
    try:
        # 使用绝对路径词法判断，不解引用目标本身；调用方另会检查路径链路不含符号链接。
        abs_path = Path(os.path.abspath(str(path)))
        rel = abs_path.relative_to(home_root)
    except ValueError:
        return True
    rel_str = "." if not rel.parts else "/".join(rel.parts)
    if rel_str in _PROTECTED_REL_PATHS:
        return True
    for prefix in _PROTECTED_SUBTREES:
        if rel.parts[:len(prefix)] == prefix:
            return True
    return False


def classify_large_file(path: Path) -> str:
    name = path.name.casefold()
    if name.endswith((".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst")):
        return "archive"
    suffix = path.suffix.casefold()
    if suffix in _INSTALLER_EXTS:
        return "installer"
    if suffix in _ARCHIVE_EXTS:
        return "archive"
    if suffix in _MEDIA_EXTS:
        return "media"
    if suffix in _MODEL_EXTS:
        return "model"
    if suffix in _LOG_EXTS:
        return "log"
    return "other"


def describe_path(path: Path, home: Path | None = None) -> PathExplanation:
    """为任意用户目录或文件返回通俗中文说明和安全等级。"""
    home_root = (home or Path.home()).resolve()
    abs_path = Path(os.path.abspath(str(path)))
    try:
        rel = abs_path.relative_to(home_root)
    except ValueError:
        return PathExplanation(
            title=abs_path.name or str(abs_path),
            category="系统路径",
            safety=PROTECTED,
            summary="位于当前用户主目录之外的系统路径。",
            impact="系统目录请通过系统清理功能或包管理器处理，切勿手动删除。",
            is_hidden=False,
        )

    parts = rel.parts
    hidden = is_hidden_rel(rel)
    if not parts:
        return PathExplanation(
            title="个人主目录 (~)",
            category="主目录",
            safety=PROTECTED,
            summary="当前用户的个人主目录，包含可见文件夹和大量以点号开头的隐藏目录。",
            impact="点击下方文件夹可逐层查看占用，切勿整目录删除。",
            is_hidden=False,
        )

    # 精确匹配顶层目录。
    if len(parts) == 1 and parts[0] in _TOP_LEVEL_EXPLANATIONS:
        title, category, safety, summary, impact = _TOP_LEVEL_EXPLANATIONS[parts[0]]
        return PathExplanation(title, category, safety, summary, impact, hidden)

    # ~/.local/share 及其常见子目录。
    if parts[:2] == (".local", "share"):
        if len(parts) == 2:
            return PathExplanation(
                "应用本地数据与回收站", "应用数据", PROTECTED,
                "存放回收站、应用数据库和用户级安装的软件。",
                "切勿整目录删除，请按子目录核对。", True,
            )
        sub = parts[2]
        if sub == "Trash":
            return PathExplanation(
                "系统回收站", "回收站", REVIEW,
                "存放你之前删除但还未清空的文件。",
                "可在「清理建议」中一键清空以立即释放空间。", True,
            )
        if sub in {"keyrings", "applications", "ubuntu-app-manager"}:
            return PathExplanation(
                f"{sub}（系统/应用关键数据）", "关键数据", PROTECTED,
                "保存系统密钥环、应用菜单入口或应用管家自身程序。",
                "受保护目录，切勿直接删除。", True,
            )
        if sub.endswith((".bak", ".old")) or ".bak" in sub:
            return PathExplanation(
                f"{sub}（疑似旧版备份）", "旧备份", REVIEW,
                "看起来是软件升级或手动留下的备份目录。",
                "如果新版本已正常运行，可确认后移入回收站。", True,
            )
        return PathExplanation(
            f"{sub} 本地数据", "应用数据", REVIEW,
            f"软件 {sub} 保存在 ~/.local/share 中的本地数据或组件。",
            "如果该软件仍在用，请先进入内部核对；若已卸载可考虑清理。", True,
        )

    # ~/.cache 下的子目录。
    if parts[0] == ".cache" and len(parts) >= 2:
        sub = parts[1]
        if sub in CACHE_SUBDIR_INFO:
            title, summary, impact = CACHE_SUBDIR_INFO[sub]
            safety = REVIEW if sub in {"huggingface", "torch", "ms-playwright"} else SAFE
            return PathExplanation(title, "缓存", safety, summary, impact, True)
        return PathExplanation(
            f"{sub} 缓存", "缓存", SAFE,
            f"软件 {sub} 放在 ~/.cache 下的临时缓存目录。",
            "通常可放心清理，软件下次运行时会按需自动重建。", True,
        )

    # ~/.config/<App> 及其内部 Electron 缓存子目录。
    if parts[0] == ".config" and len(parts) >= 2:
        app_dir = parts[1]
        if len(parts) == 2:
            protected_cfg = app_dir in {
                "ubuntu-app-manager", "dconf", "autostart", "pulse", "systemd", "ibus", "fcitx", "fcitx5",
            }
            return PathExplanation(
                f"{app_dir} 配置与数据", "应用配置", PROTECTED if protected_cfg else REVIEW,
                f"软件 {app_dir} 的设置、登录状态或客户端缓存所在目录。",
                "受保护的系统/桌面配置，禁止直接删除。" if protected_cfg else
                "直接删除可能丢失账号登录和设置；建议点进去只清 Cache/Code Cache/GPUCache，或在「清理建议」中安全清理。",
                True,
            )
        tail = "/".join(parts[2:])
        if tail in ELECTRON_CACHE_SUBDIRS or parts[-1] in {
            "Cache", "Cache_Data", "Code Cache", "GPUCache", "GrShaderCache",
            "ShaderCache", "CachedData", "CachedExtensionVSIXs",
        }:
            return PathExplanation(
                f"{app_dir} 内部缓存", "应用缓存", SAFE,
                f"{app_dir} 藏在 ~/.config 中的临时缓存子目录，不包含账号和密码。",
                "关闭该应用后清理最稳妥，删掉后会自动重新生成。", True,
            )
        return PathExplanation(
            f"{app_dir} / {parts[-1]}", "应用配置", REVIEW,
            f"软件 {app_dir} 的配置或数据子目录。",
            "删除前建议打开文件夹确认用途，避免清除账号或聊天记录。", True,
        )

    # 下载目录中的内容。
    if parts[0] in {"下载", "Downloads"} and len(parts) >= 2:
        kind = classify_large_file(abs_path)
        if kind == "installer":
            return PathExplanation(
                parts[-1], "遗留安装包", REVIEW,
                "下载目录中的安装包或系统镜像，安装完成后通常不再需要。",
                "移到回收站不影响已安装的软件。", hidden,
            )
        if kind == "archive":
            return PathExplanation(
                parts[-1], "下载压缩包", REVIEW,
                "下载目录中的压缩归档文件，若已解压可考虑清理。",
                "移到回收站后如有需要仍可还原。", hidden,
            )
        return PathExplanation(
            parts[-1], "下载文件", REVIEW,
            "位于下载文件夹中的个人文件或目录。",
            "请确认不再需要后再移到回收站。", hidden,
        )

    # Conda pkgs 缓存。
    if len(parts) >= 2 and parts[0] in {"anaconda3", "miniconda3", "miniforge3", "mambaforge"} and parts[1] == "pkgs":
        return PathExplanation(
            "Conda 安装包缓存", "开发缓存", SAFE,
            "Conda 下载并解压的包缓存，不会影响已建好的虚拟环境。",
            "可放心清理以释放数 GB 空间。", hidden,
        )

    # 通用兜底说明。
    name = parts[-1]
    if name.endswith((".bak", ".old")):
        return PathExplanation(
            f"{name}（旧备份）", "旧备份", REVIEW,
            "名称带有备份后缀，通常是旧版本残留。",
            "确认不再需要后可移入回收站。", hidden,
        )
    if is_protected_path(abs_path, home_root):
        return PathExplanation(
            name, "受保护目录", PROTECTED,
            "系统或个人关键目录，已开启保护。",
            "切勿整目录删除，请点进内部按需核对。", hidden,
        )
    if hidden:
        return PathExplanation(
            name, "隐藏目录" if abs_path.is_dir() else "隐藏文件", REVIEW,
            "以点号开头的隐藏路径，通常由软件或开发工具自动创建。",
            "建议先点进内部查看或打开文件夹确认归属，再决定是否清理。", True,
        )
    return PathExplanation(
        name, "用户文件夹" if abs_path.is_dir() else "用户文件", REVIEW,
        "个人主目录下的文件或项目目录。",
        "可能包含你的代码、项目或个人资料，请确认后再清理。", False,
    )


@dataclass(frozen=True)
class ArtifactRule:
    label: str
    title: str
    safety: str
    summary: str
    hint: str


CONDA_ROOTS = frozenset({"anaconda3", "miniconda3", "miniforge3", "mambaforge", ".conda"})
ARTIFACT_RULES = {
    "conda_env": ArtifactRule(
        "Conda 环境", "Conda 环境 · {name}", REVIEW,
        "独立的运行环境和依赖。请先确认没有项目在使用，并导出环境配置。",
        "退出环境后，在对应的 Conda 安装中运行 conda env remove -n {name}。",
    ),
    "venv": ArtifactRule(
        "Python 虚拟环境", "Python 虚拟环境 ({name})", REVIEW,
        "项目的 Python 解释器和依赖。移除前请先保存依赖清单。",
        "在项目目录运行 python3 -m venv {name}，激活后按依赖清单重新安装。",
    ),
    "node_modules": ArtifactRule(
        "Node 依赖", "Node 依赖 ({name})", REVIEW,
        "项目安装的依赖包。请确认依赖清单完整，且未直接修改包内文件。",
        "在项目目录运行 npm install，或使用项目原有的包管理器安装。",
    ),
    "rust_target": ArtifactRule(
        "Rust 构建", "Rust 构建产物 ({name})", SAFE,
        "Cargo 生成的编译产物和增量缓存。请先确认已保存需要分发的程序。",
        "在项目目录运行 cargo build 重新编译。",
    ),
    "cmake_build": ArtifactRule(
        "CMake 构建", "CMake 构建目录 ({name})", SAFE,
        "通常包含编译产物和构建配置。请先确认没有手写文件，并保存自定义编译选项。",
        "在项目目录运行 cmake -S . -B {name}，再运行 cmake --build {name}。",
    ),
    "vscode_db": ArtifactRule(
        "IDE 索引缓存", "VS Code C++ 索引 ({name})", SAFE,
        "C++ 扩展为代码补全和跳转生成的索引。请先关闭编辑器。",
        "用 VS Code 打开项目自动重建。",
    ),
    "build_cache": ArtifactRule(
        "项目缓存", "项目缓存 ({name})", SAFE,
        "开发工具生成的中间缓存。清理后首次运行可能较慢。",
        "重新打开项目或再次运行对应的测试、类型检查工具即可重建。",
    ),
}
