# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：图片分辨率检测修改工具

体积控制思路
------------
1. excludes：砍掉本程序用不到的大件（科学计算、TLS/加密库、单元测试与文档工具）。
2. DROP：从 Tcl/Tk 运行时数据里剔除时区库、旧版 http 包、示例脚本与多语言消息，
   只保留界面真正要用的编码表与 ttk 主题。
"""

EXCLUDES = [
    # 科学计算 / 数据分析（anaconda 环境里体积巨大，本程序完全不用）
    "numpy", "scipy", "mkl", "pandas", "matplotlib", "sympy",
    "IPython", "jupyter", "notebook", "nbformat", "nbconvert",
    # 网络与加密：只做本地文件处理，不联网
    "ssl", "_ssl", "_hashlib", "hashlib", "socket", "http", "email",
    "urllib", "ftplib", "smtplib", "imaplib", "telnetlib", "xmlrpc",
    # 开发期工具
    "unittest", "doctest", "pdb", "pydoc", "lib2to3", "test",
    "setuptools", "pkg_resources", "distutils", "pip",
    "tkinter.test", "tkinter.tix",
    # Pillow 里未用到的后端
    "PIL.ImageGrab", "PIL.ImageQt", "PIL.ImageShow", "PIL.ImageCms",
]

# Tcl/Tk 数据目录里可以安全删除的子项
DROP = (
    "_tcl_data/tzdata",     # 时区数据库（只显示本地文件时间，不做时区换算）
    "_tcl_data/opt0.4",     # 老式命令行解析扩展
    "_tcl_data/http1.0",    # 旧版 http 包
    "_tcl_data/msgs",       # Tcl 多语言消息（界面文案全部自带）
    "_tk_data/msgs",        # Tk 多语言消息
    "_tk_data/images",      # 内置位图（未使用）
)


a = Analysis(
    ["image_resolution_checker.py"],
    pathex=[],
    binaries=[],
    datas=[
        ("app_icon.ico", "."),
        ("app_icon.png", "."),
        ("icon_sliders.png", "."),
    ],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)

a.datas = [
    d for d in a.datas
    if not any(k in d[0].replace("\\", "/").lower() for k in DROP)
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="图片分辨率检测修改工具",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=["app_icon.ico"],
)
