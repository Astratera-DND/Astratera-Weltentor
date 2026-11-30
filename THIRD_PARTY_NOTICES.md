# Third-party software

The WeltenWeber DM Tool **source code** is MIT-licensed (see `LICENSE`).

The **Windows download** is a PyInstaller build that bundles the components below. They keep their own licenses.
Because the bundle includes PyQt6, which is available under GPL-3.0 (or a commercial license from Riverbank Computing),
the bundled Windows binaries are distributed under the terms of the GPL-3.0. The corresponding source code of this
program is available at <https://github.com/Astratera-DND/WeltenWeber-DM-Tool>.

| Component | License | Where to get it / its source |
|---|---|---|
| PyQt6 | GPL-3.0 or commercial (Riverbank Computing) | <https://www.riverbankcomputing.com/software/pyqt/> |
| Qt 6 (shipped with PyQt6) | LGPL-3.0 / GPL-3.0 | <https://www.qt.io/> |
| python-vlc | LGPL-2.1-or-later | <https://github.com/oaubert/python-vlc> |
| VLC / libVLC 3.0.21 | libVLC and libVLCcore: LGPL-2.1-or-later. The VLC player and some of the bundled plugins (for example the x264 and x265 codec plugins) are GPL. | <https://www.videolan.org/> — source: <https://download.videolan.org/pub/videolan/vlc/3.0.21/> |
| FFmpeg (via imageio-ffmpeg) | The bundled Windows binary is a gyan.dev "essentials" build of FFmpeg 9.0.2, configured with `--enable-gpl --enable-version3` (it includes x264, x265 and other GPL libraries), so it is GPL-3.0-or-later. FFmpeg runs as a separate program (`ffmpeg.exe`) that the tool starts to decode audio. Wrapper `imageio-ffmpeg`: BSD-2-Clause. | <https://ffmpeg.org/> — build and source: <https://www.gyan.dev/ffmpeg/builds/> — wrapper: <https://github.com/imageio/imageio-ffmpeg> |
| sounddevice, PortAudio | MIT | <https://github.com/spatialaudio/python-sounddevice> |
| soundfile, libsndfile | BSD-3-Clause, LGPL-2.1-or-later | <https://github.com/bastibe/python-soundfile> |
| windows-capture (Python package with a Rust native module) | MIT, (c) NiiightmareXD. Used for "Show window on projector" (Windows Graphics Capture, video only). Installed without its OpenCV dependency; OpenCV is not shipped. | <https://github.com/NiiightmareXD/windows-capture> |
| NumPy | BSD-3-Clause (the wheel also carries 0BSD, MIT, Zlib and CC0-1.0 parts) | <https://numpy.org/> |
| PyInstaller (build tool) | GPL-2.0-or-later with a bootloader exception | <https://pyinstaller.org/> |

The release zip also contains the full VLC license text as `VLC-COPYING.txt`.

## Transcription (downloaded by the user inside the app; not bundled in the exe)

| Component | Used for | License | Source |
|---|---|---|---|
| whisper.cpp (ggml-org) | Speech engine (`whisper-cli`) | MIT | <https://github.com/ggml-org/whisper.cpp> |
| OpenAI Whisper models, ggml conversions | Speech recognition models | MIT | <https://github.com/openai/whisper> , <https://huggingface.co/ggerganov/whisper.cpp> |
| Silero VAD (ggml conversion) | Skips silence | MIT | <https://github.com/snakers4/silero-vad> , <https://huggingface.co/ggml-org/whisper-vad> |
| sherpa-onnx (k2-fsa) | Runs the speaker model (bundled in the exe, `--collect-all sherpa_onnx`) | Apache-2.0 | <https://github.com/k2-fsa/sherpa-onnx> |
| NVIDIA NeMo TitaNet-small (`nemo_en_titanet_small.onnx`) | Voice prints for speaker labels | CC-BY-4.0 | <https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models> |

## D&D term list

`dnd_terms.py` contains names (monsters, spells, items, classes and so on, no descriptions or rules text) taken from the
System Reference Document 5.1 by Wizards of the Coast LLC. It is licensed under the Creative Commons Attribution 4.0
International License: <https://creativecommons.org/licenses/by/4.0/legalcode>

Astratera Weltentor is an unofficial, fan-made tool. It is not affiliated with or endorsed by Wizards of the Coast.

This list is a good-faith summary, not legal advice. Each project's own license file is the authoritative text.
