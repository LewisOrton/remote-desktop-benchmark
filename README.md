# remote-desktop-benchmark (`rd-bench`)

An open-source, zero-dependency **remote desktop benchmark** for testing **frame skipping**, **stutter**, **60fps / 120fps** cadence, **4:4:4 chroma subsampling**, and **color banding** in any browser.

It runs as a pure black-box pixel test on unmodified remote desktop software (RDP, VNC, WebRTC, Moonlight, Parsec, RustDesk, Guacamole, and others), measuring only what actually reaches the viewer's screen.

**Live browser demo:** [lewiso.com/lab/remote-desktop-benchmark](https://lewiso.com/lab/remote-desktop-benchmark) · **Engineering write-up:** [lewiso.com/writing/black-box-remote-desktop-benchmark](https://lewiso.com/writing/black-box-remote-desktop-benchmark)

---

## Quick Start

### 1. Visual test in your browser (10 seconds)

```bash
python3 -m rd_bench serve --port 8787
```

Open `http://127.0.0.1:8787/?fps=60` (or `?fps=120`) in fullscreen on the host, connect from your viewer, and watch the live probes.

### 2. Automated metrics from a recording

Record 22+ seconds of the viewer screen (OBS, `ffmpeg`, or ScreenCaptureKit), then run:

```bash
python3 -m rd_bench analyze viewer.mp4 --tool "Host-A" --out results/host_a.json
```

Or install the CLI entrypoint with `pip install -e .` and run `rd-bench analyze <video.mp4>` directly.

Requires only Python 3.10+ and `ffmpeg`. Every frame stamps a tiny CRC-8 barcode across the top bar so `analyze` tracks drops, jitter, freezes, and post-scroll text clarity even after compression or scaling.

By default, post-scroll SSIM measures temporal convergence against a later captured frame from the same stop window. Pass `--reference <png>` to compare against a host ground-truth frame instead, and `--source-fps <fps>` to enable terminal frame-drop estimates.

**More CLI commands:**

```bash
# Compare multiple runs into a summary report
python3 -m rd_bench compare results/*.json --out-dir report/

# Simulate repeatable WAN packet loss / latency on Linux (tc netem)
python3 -m rd_bench netem run --iface eth0 --profile wan_150ms_1pct --ssh user@192.0.2.10 -- sleep 30

# Run the self-test suite
python3 -m unittest discover -s tests -v
```

---

## The 4-Stage Loop (22s)

- **`01 · Code` (`0–7s`)**: Fast and normal code scrolling with hard stops, next to a static 4:4:4 chroma, 1px micro-grid, and 8-bit dark-gradient sidebar.
- **`02 · UI` (`7–12s`)**: Dark IDE static code next to fast logs, oscillators, and a diagonal 1px grid (QP pumping), followed by a dark-to-light document scene cut.
- **`03 · 3D` (`12–17s`)**: Full-frame 3D spiky sphere over a perspective grid to stress encoder bitrate caps and congestion control.
- **`04 · Texture` (`17–22s`)**: Smooth WebGL2 pan and zoom across a macro leaf-vein photo to expose texture blur and aggressive deblocking.

---

## What to Look For

You don't need the CLI to spot broken streams. Just watch the screen:

- **Frame drops & stutter**: The bottom-left 60-slot sweeper advances one tick per host frame and flips its parity dot every frame. Skipped ticks or an uneven rhythm mean dropped frames, pacing jitter, or a 60fps cap on a 120fps stream.
- **4:2:0 chroma & color banding**: In `01 · Code`, blurry red-on-blue text or flat grey 1px checkerboards reveal 4:2:0 subsampling; visible staircase stripes in the dark gradient reveal 8-bit banding.
- **QP pumping**: In `02 · UI`, the left code pane is 100% static while the right side scrolls fast logs. If the static code pulses or turns blurry whenever the logs move, the encoder is starving static text.
- **Texture blur**: In `04 · Texture`, fine leaf veins should stay crisp during the pan and zoom instead of smearing into muddy, painterly patches.

---

## Scope

- **Measures**: Delivered FPS, frame drop %, frame-interval jitter (p50 / p95 / p99), freeze stalls (`> 200 ms`), and post-scroll text clarity recovery (SSIM / PSNR) on 8-bit SDR pipelines.
- **Does not measure**: Physical input-to-photon latency (use an external high-speed camera so viewer compositing and display scanout are included).
- **Also out of scope**: Audio quality, A/V lip-sync, HDR pipelines, and OS hardware cursor overlays.

---

## Raw 40 Mbps Recordings & SHA-256 Verification

The 9 untouched 40 Mbps 60 fps recordings from the v1.0 cross-continental benchmark (Tokyo to Belgium, 240 ms RTT, Windows 2560x1440@60Hz) are published with a [`SHA256SUMS.txt`](https://dl.tailremote.com/benchmarks/v1.0/eu240/SHA256SUMS.txt) manifest under `https://dl.tailremote.com/benchmarks/v1.0/eu240/`:

- [`win_eu240_tailremote.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_tailremote.mp4) · [`win_eu240_moonlight.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_moonlight.mp4) · [`win_eu240_parsec.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_parsec.mp4)
- [`win_eu240_rustdesk.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_rustdesk.mp4) · [`win_eu240_rdp.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_rdp.mp4) · [`win_eu240_teamviewer.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_teamviewer.mp4)
- [`win_eu240_crd.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_crd.mp4) · [`win_eu240_anydesk.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_anydesk.mp4) · [`win_eu240_vnc.mp4`](https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_vnc.mp4)

```bash
curl -fsSLO https://dl.tailremote.com/benchmarks/v1.0/eu240/SHA256SUMS.txt
curl -fsSLO https://dl.tailremote.com/benchmarks/v1.0/eu240/win_eu240_tailremote.mp4
shasum -a 256 -c --ignore-missing SHA256SUMS.txt
python3 -m rd_bench analyze win_eu240_tailremote.mp4 --tool "TailRemote"
```

The analyzed v1.0 JSON datasets are checked into this repo under [`results/v1.0/eu240/`](results/v1.0/eu240/) (9 Windows EU 240 ms WAN runs) and [`results/v1.0/macos_lan/`](results/v1.0/macos_lan/) (7 macOS Wi-Fi LAN runs), and can be compared directly with `python3 -m rd_bench compare results/v1.0/eu240/*.json --out-dir report/`.

All analyzer metrics in `results/v1.0/` are verbatim; local paths, LAN IPs, and VM cleanup metadata were stripped.

---

## License & Credits

MIT License.

- `workload/texture.avif`: Photo by [Markus Spiske](https://markusspiske.com/) (Rawpixel ID 457090, CC0 1.0 Public Domain).
