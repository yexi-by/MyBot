---
name: media-workflow
description: GIF/视频抽帧审阅、SVG/图表光栅化与工作区临时文件规范
---

# 媒体解析与渲染作业规范

## 1. 临时与成品目录
- 单次 `workspace__exec` 内的抽帧、拼图、中间音频与临时转换文件写入 `"$TMPDIR"`（命令结束自动清理）。
- 调用 `qq__save_media_to_workspace` 下载群内媒体时省略 `destination`，默认存入 `.scratch/`。
- 需跨多轮留存或发回群聊的成品放入主题子目录（如 `exports/`），不散放在工作区根目录。

## 2. 动图（GIF / WebP）与视频审阅
- 先用 `ffprobe -v error -show_entries format=duration:stream=width,height,nb_frames -of json <file>` 查看时长与帧数。
- 抽取关键帧拼接为单张网格预览图到 `"$TMPDIR/grid.png"`，减少多图读取开销：
  ```bash
  ffmpeg -y -i .scratch/input.gif -vf "fps=2,scale=320:-1,tile=4x3" -frames:v 1 "$TMPDIR/grid.png"
  ```

## 3. SVG 与图表渲染
- 运行环境已预装 `cairosvg`、`resvg-py`、`matplotlib` 与 Noto CJK/Emoji 字体：
  - 优先用 `resvg-py` 或 `cairosvg.svg2png(url=..., write_to=..., scale=2.0)` 导出高分屏 PNG，避免手算像素坐标。
  - 通过 `qq__send_message` 的 `workspace_path` 发送前，检查分辨率与留白是否正常。
