---
name: singing
description: 工作区 DiffSinger ONNX 歌声合成、RVC v2 音色转换与 FluidSynth 伴奏渲染环境说明
---

# 歌声合成与伴奏渲染（`singing/`）

唱歌运行环境与模型资产统一存放在工作区 `singing/` 下，可按需自行增删声色、音源或依赖包。

## 1. 目录结构

```text
singing/
├── venv/bin/python            # Python 3.12 独立环境（onnxruntime, torch+cpu, transformers,
│                              # faiss-cpu, librosa, soundfile, scipy, mido, pypinyin, pyyaml）
├── setup_venv.sh              # 幂等初始化/重建脚本（托管 Python 3.12 于 singing/.python/）
├── requirements.txt           # 除 torch+cpu 外的 Python 依赖清单
├── lib/
│   ├── ds_engine.py           # DiffSinger 5 阶段纯 ONNX 引擎（44.1 kHz，支持 import 与 CLI）
│   ├── rvc_lty_convert.py     # RVC v2 音色转换（支持 import 与 CLI）
│   └── rvc_src/               # RVC 推理依赖源码
└── models/
    ├── diffsinger/
    │   ├── Qixuan_v2.7.0_DiffSinger_OpenUtau/
    │   ├── pc_nsf_hifigan_44.1k_hop512_128bin_2025.02.onnx
    │   └── zh_dict_cache.json
    ├── rvc/
    │   ├── contentvec/
    │   ├── rmvpe.pt
    │   └── voices/luotianyi/{model.pth,model.index}
    └── soundfonts/
        ├── GeneralUser-GS.sf2 # 通用 GM/GS 音色库（287 预设）
        ├── Qudi.sf2           # 曲笛（Bank 0 / Program 0）
        ├── Beixiao.sf2        # 北箫（Bank 0 / Program 0）
        └── Khim.sf2           # 扬琴（Bank 0 / Program 15，见下方提示）
```

若 `singing/venv/bin/python` 缺失或损坏，直接运行 `bash singing/setup_venv.sh` 重建。

## 2. SoundFont 预设与实测有效音域

| 文件 | Program | 原始采样根音区 | 实测有效音域（MIDI） | 备注 |
| --- | :---: | --- | --- | --- |
| `GeneralUser-GS.sf2` | GM 标准 | 全音域 | 按乐器标准 | 钢琴、吉他、弦乐、贝斯、鼓组等 |
| `Qudi.sf2` | `0` | `A4(69)–G5(79)` | `F4(65)–F6(89)` | `C4(60)` 偏弱，`G3(55)` 及以下极弱 |
| `Beixiao.sf2` | `0` | `C4(60)–A5(81)` | `C4(60)–F6(89)` | 低至 `C3(48)` 仍可发声，最自然区 `C4–A5` |
| `Khim.sf2` | **`15`** | `A3(57)–D#6(87)` | `C3(48)–F6(89)` | **必须设 `program_change = 15`，Program 0 无声** |

## 3. 最小调用示例

### DiffSinger 干声合成（`ds_engine`）

Python 导入（默认自动定位 `singing/models/diffsinger/`）：

```bash
singing/venv/bin/python -c '
import os, sys, soundfile as sf
sys.path.insert(0, "singing/lib")
from ds_engine import NoteEvent, QixuanDiffSingerEngine, SAMPLE_RATE

eng = QixuanDiffSingerEngine(threads=4)
notes = [
    NoteEvent(0.0, 440.0, 65, "梨"),
    NoteEvent(440.0, 440.0, 67, "花"),
    NoteEvent(880.0, 880.0, 65, "香"),
]
wav, origin_ms, info = eng.render_phrase(notes)
out = os.path.join(os.environ.get("TMPDIR", "/tmp"), "dry.wav")
sf.write(out, wav, SAMPLE_RATE, subtype="PCM_16")
print(origin_ms, info)
'
```

CLI 调用（读取 `NoteEvent` JSON 数组，字段 `start_ms`/`dur_ms` 或配合 `--bpm` 使用 `start_beat`/`dur_beat`、`midi`、`lyric`，可选 `pinyin`/`slur`）：

```bash
singing/venv/bin/python singing/lib/ds_engine.py --notes "$TMPDIR/notes.json" -o "$TMPDIR/dry.wav"
```

### RVC v2 音色转换（`rvc_lty_convert`）

```bash
# 使用内置 voices/luotianyi/（默认 --voice luotianyi）
singing/venv/bin/python singing/lib/rvc_lty_convert.py "$TMPDIR/dry.wav" "$TMPDIR/vocal.wav" \
  --voice luotianyi --key 0 --index-rate 0.72 --protect 0.33 --rms-mix-rate 0.25

# 列出可用声色，或直接指定模型文件
singing/venv/bin/python singing/lib/rvc_lty_convert.py --list-voices
singing/venv/bin/python singing/lib/rvc_lty_convert.py in.wav out.wav --pth path/to/model.pth --index path/to/model.index
```

Python 导入：`from rvc_lty_convert import LuoTianyiRVC; rvc = LuoTianyiRVC(voice="luotianyi"); rvc.convert_wav(in_wav, out_wav)`。

### FluidSynth MIDI 渲染

```bash
fluidsynth -ni -g 0.78 -r 44100 -F "$TMPDIR/stem_khim.wav" singing/models/soundfonts/Khim.sf2 "$TMPDIR/khim.mid"
```

## 4. 注意事项

- `Khim.sf2` 仅含 **Program 15** 预设；生成 MIDI 时务必在该通道写入 `program_change(program=15)`。
- **自主扩展**：新增 RVC 声色直接放入 `singing/models/rvc/voices/<name>/`（优先匹配 `model.pth` / `model.index`，否则自动取首个 `*.pth` / `*.index`）；新增音源直接放入 `singing/models/soundfonts/`。
- **试听与文件存放**：中间分轨写入 `"$TMPDIR"`，成品输出到主题目录（如 `exports/`），渲染完成后可用 `workspace__read_media` 试听自检。
