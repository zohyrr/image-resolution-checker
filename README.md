# 图片分辨率检测工具

批量扫描文件夹里的图片，一眼看清每张的分辨率、格式、色彩模式、DPI 和体积，并支持 TGA 原色预览。为游戏美术查贴图、资源整理、打包前检查这类场景写的 Windows 小工具。

![主界面](main.png)

## 功能

- **批量扫描**：选择文件夹（可含子文件夹），一次读取上千张图片的分辨率与元信息
- **列表总览**：序号 / 文件名 / 宽 / 高 / 宽高比 / 百万像素 / 格式 / 色彩模式 / DPI / 文件大小 / 修改时间，任意列点击排序
- **分辨率汇总**：按尺寸分组统计数量与占比，**双击某一行只显示该分辨率的图片**，工具条出现「显示全部」可一键恢复
- **四种预览模式**（与 TGA 原色查看器一致）：
  - 透明效果：保留 Alpha，透明区透出棋盘格
  - RGB 原色：忽略 Alpha，直接铺 RGB
  - 50/50 混合：Alpha 减半
  - Alpha：单独显示 Alpha 通道
- **独立预览窗口**：双击列表行或预览图打开，滚轮以鼠标为锚点缩放（2%~4000%）、左键拖动平移、双击适应窗口、`1:1` 查看原始像素、`F11` 全屏、鼠标移动实时读像素 `X Y R G B A #RRGGBBAA`
- **导出 CSV**：导出当前视图（含筛选后的结果）

![独立预览窗口](preview.png)

![分辨率汇总](summary.png)

![按分辨率筛选](filter.png)

## 支持格式

JPEG、PNG、TGA、BMP、GIF、TIFF、WebP、ICO、PSD、DDS、HDR、EXR 等 Pillow 能解码的格式；缺少 Pillow 时退回纯标准库读文件头取尺寸。

## 使用

1. 双击 `图片分辨率检测工具.exe`（单文件，无需安装）
2. 「选择文件夹…」或「添加文件…」
3. 左表点选图片，右侧即时预览；双击行打开独立放大窗口

快捷键：`Ctrl+O` 选文件夹、`Enter` 放大预览、`Ctrl+E` 导出 CSV、`Esc` 关闭预览。

## 从源码运行 / 打包

```bash
pip install pillow

# 直接运行
python image_resolution_checker.py

# 打包成单文件 exe
pip install pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed ^
  --name "图片分辨率检测工具" ^
  --icon app.ico ^
  image_resolution_checker.py
```

> 注意：打包要用装了 tcl/tk 的完整 Python（如官方安装包或 Anaconda），某些精简运行时缺少 tcl 库会启动失败。

## 说明

- TGA 的 RLE 压缩、32bpp、bottom-left 原点都能正确解析
- 缩放带 Alpha 的图时 RGB 与 Alpha 分开重采样，避免透明区被预乘清成黑色
- 预览渲染会把透明区合成到棋盘格后再交给 Tk 显示（Tk 处理含全透明像素的大图会慢上千倍）

## License

MIT

