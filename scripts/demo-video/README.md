# demo-video

Screen-Studio-style product videos, without Screen Studio. Drives the real app
in a real browser and renders a 60fps MP4/WebM plus a poster frame.

This is a **tool, not product code**. It has its own virtualenv and is not in
`pyproject.toml`; nothing in `backend/`, `agent/` or `web/` imports it, and it
is not part of `make check`.

## Run it

```bash
make demo                     # from the repo root: seeded data the scenes expect
cd scripts/demo-video
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
./.venv/bin/playwright install chromium

./.venv/bin/python record.py --scene tokenomics_hero
```

Output lands in `out/`:

| file | what for |
|---|---|
| `master.mp4` | near-lossless (crf 12). Re-derive delivery files from this, never re-record |
| `demo.mp4` | H.264, faststart, no audio — the one you embed |
| `demo.webm` | VP9, smaller in most browsers |
| `poster.webp` | first-frame still, shown while the video loads |

Writing a scene means guessing at selectors, so there is a probe:

```bash
./.venv/bin/python record.py --probe /overview   # lists clickable names
```

## Why it looks smooth

Three choices, each of them the reason a plain screen recording does not:

1. **The app's own animation is switched off** (`reduced_motion`, plus a
   stylesheet that kills every transition). All motion in the output is motion
   a scene authored, so nothing is ever caught half-finished on a cut.
2. **A screenshot is taken only when the page changes.** Cursor travel, zoom
   and holds are composited locally from that cached image, so they are exactly
   60fps no matter how slow the app, the network or the laptop is. Capture rate
   and playback rate are fully decoupled — a 13s video records in ~30s.
3. **Zoom is a sub-pixel crop out of a 2x capture**, resampled with Lanczos.
   Zooming in resolves more detail rather than magnifying blur.

`--scale` and max zoom are the same number. At `--scale 2` a 2.0x zoom still maps
one source pixel to one output pixel; past that it upscales and goes soft. Use
`--scale 3` if a scene needs to go closer.

## Scene API

A scene is a module in `scenes/` exporting `scene(rec, base_url)`. Anything it
does before the first frame-emitting call is setup and is not recorded — which
is where logging in belongs.

| call | does |
|---|---|
| `goto(url)` | navigate, settle, crossfade in |
| `hold(sec)` | sit still |
| `move_to(sel, sec)` | eased cursor travel |
| `click()` / `click_on(sel)` | ripple, real click, crossfade to the result |
| `zoom_to(level, at, align=)` | push in; `align="left"` pins to the safe area's left edge |
| `zoom_to_fit(sel, pad=)` | frame an element by its own geometry |
| `scroll_to(sel)` | real eased scroll, captured per frame |
| `type_text(s, cps=)` | per-keystroke capture |
| `set_safe_area(sel)` | stop zoom crops crossing into the nav. Call after each navigation |
| `loop_back(sec)` | dissolve to frame one so the loop has no seam |

## Embedding

```html
<video autoplay muted loop playsinline preload="metadata"
       poster="/poster.webp" width="1280" height="800">
  <source src="/demo.webm" type="video/webm">
  <source src="/demo.mp4"  type="video/mp4">
</video>
```

`muted` and `playsinline` are both required for autoplay on iOS. Honour
`prefers-reduced-motion` by falling back to the poster.
