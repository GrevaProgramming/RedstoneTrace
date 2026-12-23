# RedstoneTrace

Portable Windows performance & hitch diagnostic tool for Minecraft (Java Edition).

RedstoneTrace combines **Intel PresentMon**, **Java Flight Recorder (JFR)**, and an optional zero-overhead **Fabric 1.21.1 telemetry mod** (`redstonetrace-probe`) to pinpoint *exactly* what is causing FPS drops, uneven frame pacing, or freeze spikes — down to the GPU pass, CPU phase, HUD layer, and slow-tick mod method.

## Features

- **Per-Pass GPU Timing (`GL_TIMESTAMP`):** Non-blocking ring buffer measuring Iris composite/post-processing, Distant Horizons LODs, Sodium terrain, shadows, entities, particles, and upscaling independently.
- **CPU Phase & Frame-Pacing Breakdown:** Client tick, swap/VSync backpressure, frame-cap/pacing sleep, shadows, terrain, DH, HUD, and screen renders.
- **Built-in Slow-Tick Profiler:** Automatically captures sampled stacks on slow client ticks (`>= 10 ms`) without needing to run `/sparkc profiler`.
- **PresentMon + JFR + Optional ETW Correlation:** Identifies Windows window/input stalls (`glfwPollEvents`), GPU queue backlog (`glClientWaitSync`), GC pauses, safepoints, and monitor lock contention.
- **A/B Verification & Copyable Reports:** Built-in session comparison and a scrollable report viewer with a one-click **Copy Report** button.
- **100% Portable:** Runs from a single folder with all captured logs/reports stored next to `RedstoneTrace.exe`.

## Quick Start (Portable Windows)

1. Download **`RedstoneTrace-v1.0.0-win64-portable.zip`** from the [Releases](../../releases) page and unzip it anywhere.
2. *(Recommended for GPU pass & slow-tick breakdowns)* Copy **`mod\redstonetrace-probe-1.0.0.jar`** into your Minecraft 1.21.1 Fabric instance's **`mods\`** folder, then start Minecraft.
   - The probe is completely dormant (~1 ns check) unless RedstoneTrace is actively recording.
   - If you already run a custom probe/sidecar mod with the same mixins, skip copying the JAR.
3. Run **`RedstoneTrace.exe`** (requests Administrator elevation so Intel PresentMon can capture Windows ETW presentation events).
4. Click **Attach** on your running Minecraft process, choose **Standard** or **Deep**, and click **Capture**.

## Running From Source

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python scripts\gui_app.py
```

### Environment Variables (Optional)

| Variable | Purpose |
|---|---|
| `REDSTONETRACE_PRESENTMON_PATH` / `VALINOR_PRESENTMON_PATH` | Override path to `PresentMon-x64.exe` |
| `REDSTONETRACE_INSTANCES_DIR` | Override PrismLauncher/MultiMC instances directory |
| `VALINOR_MINECRAFT_DIR` | Override target `.minecraft` directory |

## Running Tests

```bat
python -m unittest tests.test_phase16_issue_candidate_engine tests.test_report_summary tests.test_spark_probe_and_lightweight tests.test_probe_gpu_and_hitch_join
```

## Contents of the Portable Release

- `RedstoneTrace.exe` — Standalone Windows GUI (no Python install required)
- `mod\redstonetrace-probe-1.0.0.jar` — Optional Fabric 1.21.1 pure-telemetry companion mod
- `tools\PresentMon-2.3.1-x64.exe` — Intel PresentMon (MIT License) for frame presentation timing
- `README.txt` — Quick-start instructions

## License

MIT License — see [LICENSE](LICENSE). Bundled `PresentMon-2.3.1-x64.exe` is © Intel Corporation (MIT License).
