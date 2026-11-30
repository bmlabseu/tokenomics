"""Screen-Studio-style demo capture: a real browser, but authored motion.

The polish does not come from recording a screen well. It comes from three
choices, and each one is the reason a plain screen recording looks amateur:

  * The app's own transitions and animations are switched off. Every pixel of
    motion in the output is then motion this file authored frame by frame,
    which is why nothing ever stutters or half-finishes on a cut.

  * A page screenshot is taken only when the page actually changes. Cursor
    travel, zoom and holds are composited locally from that cached image, so
    they are exactly `fps` however slow the app, the network or the laptop is.
    Capture rate and playback rate are completely decoupled.

  * Zoom is a sub-pixel crop out of a 2x capture, resampled with Lanczos.
    Zooming in therefore resolves *more* detail rather than magnifying blur --
    the giveaway of anything that scales a finished 1x recording.

Frames are piped straight into ffmpeg. Nothing touches the disk but the videos.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter
from playwright.sync_api import Page, sync_playwright

HERE = Path(__file__).parent
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

# The capture is 2x the viewport, and zoom crops out of it, so 2.0 is the
# deepest zoom that still maps one source pixel to one output pixel. Going
# past it upscales, which is exactly the softness we are avoiding. Raise
# `--scale` if a scene genuinely needs to go closer.
VIEWPORT = (1280, 800)
OUTPUT = (1280, 800)

# Switching off the app's own motion is what makes the result deterministic:
# a screenshot is either the settled "before" or the settled "after", never a
# frame caught halfway through someone else's 200ms fade.
QUIET_CSS = """
*, *::before, *::after {
  transition: none !important;
  animation: none !important;
  scroll-behavior: auto !important;
}
* { caret-color: transparent !important; }
::-webkit-scrollbar { width: 0 !important; height: 0 !important; display: none !important; }
html { scrollbar-width: none !important; }
"""

QUIET_JS = """(() => {
  const css = __CSS__;
  const add = () => {
    const s = document.createElement('style');
    s.textContent = css;
    (document.head || document.documentElement).appendChild(s);
  };
  if (document.head) add();
  else document.addEventListener('DOMContentLoaded', add);
})()"""


def ease_in_out(t: float) -> float:
    return 4 * t**3 if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


def ease_out(t: float) -> float:
    return 1 - (1 - t) ** 3


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def make_cursor(height: int = 28) -> tuple[Image.Image, tuple[float, float]]:
    """The macOS arrow at `height` px, drawn at 4x and downsampled.

    Returns the image and its hotspot -- the arrow's tip, not its top-left.
    Pasting by the corner instead puts the click a third of the pointer away
    from where the ripple fires, which reads as lag even though nothing lags.

    Rendered here rather than injected into the page because a DOM cursor gets
    clipped by overflow, sits under fixed headers, and cannot be drawn over a
    crossfade between two page states.
    """
    ss = 4
    unit = height * ss / 20.0  # the arrow below is ~20 units tall
    pad = 3 * ss  # room for the shadow to fall outside the arrow
    w = int(13 * unit) + 2 * pad
    h = int(20 * unit) + 2 * pad

    pts = [
        (0.0, 0.0),
        (0.0, 17.4),
        (4.35, 13.3),
        (7.1, 19.9),
        (9.9, 18.6),
        (7.2, 12.3),
        (12.4, 12.3),
    ]
    poly = [(x * unit + pad, y * unit + pad) for x, y in pts]

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).polygon([(x, y + 1.4 * ss) for x, y in poly], fill=(0, 0, 0, 105))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(1.8 * ss)))
    ImageDraw.Draw(img).polygon(
        poly, fill=(255, 255, 255, 255), outline=(0, 0, 0, 235), width=max(1, int(1.1 * ss))
    )

    out = img.resize((w // ss, h // ss), Image.LANCZOS)
    return out, (pad / ss, pad / ss)


class FrameSink:
    """Raw RGB frames straight into ffmpeg.

    The master is near-lossless and every delivery format is derived from it,
    so re-encoding for the web never means re-running the browser.
    """

    def __init__(self, path: Path, size: tuple[int, int], fps: int) -> None:
        self.path = path
        self.count = 0
        cmd = [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{size[0]}x{size[1]}",
            "-r",
            str(fps),
            "-i",
            "-",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "12",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ]
        self.proc = subprocess.Popen(  # noqa: S603 -- argv is literals and our own Paths
            cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE
        )

    def write(self, img: Image.Image) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(img.tobytes())
        self.count += 1

    def close(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        if self.proc.wait() != 0:
            err = self.proc.stderr.read().decode() if self.proc.stderr else ""
            raise RuntimeError(f"ffmpeg failed:\n{err}")


@dataclass
class Ripple:
    x: float
    y: float
    t: float


class Recorder:
    def __init__(
        self, page: Page, sink: FrameSink, *, fps: int, scale: int, cursor: int = 28
    ) -> None:
        self.page = page
        self.sink = sink
        self.fps = fps
        self.scale = scale
        self.viewport = VIEWPORT
        self.max_zoom = float(scale)
        self.base: Image.Image | None = None
        self.cursor = (VIEWPORT[0] * 0.5, VIEWPORT[1] * 0.66)
        # The crop rectangle is the state, not zoom-plus-centre. Interpolating
        # zoom and centre and clamping the result each frame makes the pan stop
        # dead the instant the crop reaches the safe-area edge while the zoom
        # carries on -- a visible hitch halfway through the move. Interpolating
        # the rectangle between its start and its final clamped position cannot
        # produce that discontinuity, because there is nothing left to clamp.
        self.rect = (0.0, 0.0, float(VIEWPORT[0]), float(VIEWPORT[1]))
        self.cursor_img, self.cursor_hot = make_cursor(cursor)
        self.safe = (0.0, 0.0, float(VIEWPORT[0]), float(VIEWPORT[1]))
        self.opening: Image.Image | None = None

    # -- capture ----------------------------------------------------------

    def grab(self) -> Image.Image:
        raw = self.page.screenshot(type="png", animations="disabled", caret="hide")
        return Image.open(io.BytesIO(raw)).convert("RGB")

    def sync(self) -> None:
        """Re-read the page. Call after anything that changes what is on screen."""
        self.base = self.grab()

    def settle(self, seconds: float = 0.4) -> None:
        # A dashboard that polls never reaches networkidle. Not an error.
        with contextlib.suppress(Exception):
            self.page.wait_for_load_state("networkidle", timeout=4000)
        self.page.wait_for_timeout(int(seconds * 1000))
        self.sync()

    # -- composition ------------------------------------------------------

    @property
    def zoom(self) -> float:
        return VIEWPORT[0] / (self.rect[2] - self.rect[0])

    @property
    def center(self) -> tuple[float, float]:
        left, top, right, bottom = self.rect
        return ((left + right) / 2, (top + bottom) / 2)

    def _rect_for(
        self, level: float, centre: tuple[float, float]
    ) -> tuple[float, float, float, float]:
        vw, vh = VIEWPORT
        w, h = vw / level, vh / level
        sl, st, sr, sb = self.safe

        # Honour the safe area only while the window still fits inside it; at
        # low zoom it does not, and a full-viewport frame is correct anyway.
        lo_x, hi_x = (sl, sr - w) if (sr - sl) >= w else (0.0, vw - w)
        lo_y, hi_y = (st, sb - h) if (sb - st) >= h else (0.0, vh - h)

        left = clamp(centre[0] - w / 2, lo_x, hi_x)
        top = clamp(centre[1] - h / 2, lo_y, hi_y)
        return (left, top, left + w, top + h)

    def set_safe_area(self, selector: str | None = "main", pad: float = 0.0) -> None:
        """Constrain zoom crops to a region -- normally the content column.

        Without this, a zoom centred on something near the left of the page
        pulls the sidebar half into frame, and a nav sliced through the middle
        of its own labels is the single most amateur-looking thing a demo
        video can do. Set it once per page; it survives until changed.
        """
        if selector is None:
            self.safe = (0.0, 0.0, float(VIEWPORT[0]), float(VIEWPORT[1]))
            return
        box = self.page.locator(selector).first.bounding_box()
        if box is None:
            raise RuntimeError(f"safe area {selector!r} has no bounding box")
        self.safe = (
            clamp(box["x"] + pad, 0, VIEWPORT[0]),
            clamp(box["y"] + pad, 0, VIEWPORT[1]),
            clamp(box["x"] + box["width"] - pad, 0, VIEWPORT[0]),
            clamp(box["y"] + box["height"] - pad, 0, VIEWPORT[1]),
        )

    def view_box(self) -> tuple[float, float, float, float]:
        return self.rect

    def compose(self, base: Image.Image, ripple: Ripple | None = None) -> Image.Image:
        left, top, right, bottom = self.view_box()
        s = self.scale
        frame = base.resize(OUTPUT, Image.LANCZOS, box=(left * s, top * s, right * s, bottom * s))

        ox = (self.cursor[0] - left) / (right - left) * OUTPUT[0]
        oy = (self.cursor[1] - top) / (bottom - top) * OUTPUT[1]

        if ripple is not None:
            rx = (ripple.x - left) / (right - left) * OUTPUT[0]
            ry = (ripple.y - top) / (bottom - top) * OUTPUT[1]
            self._draw_ripple(frame, rx, ry, ripple.t)

        # Sub-linear with zoom: a pointer that scales 1:1 with the content looks
        # comically large at 2x, one that does not scale at all looks detached.
        f = (OUTPUT[0] / VIEWPORT[0]) * self.zoom**0.6
        cur = self.cursor_img.resize(
            (max(6, int(self.cursor_img.width * f)), max(6, int(self.cursor_img.height * f))),
            Image.LANCZOS,
        )
        frame.paste(cur, (int(ox - self.cursor_hot[0] * f), int(oy - self.cursor_hot[1] * f)), cur)
        return frame

    def _draw_ripple(self, frame: Image.Image, x: float, y: float, t: float) -> None:
        e = ease_out(t)
        r = 6 + 34 * e * self.zoom**0.6
        alpha = int(190 * (1 - e) ** 1.4)
        if alpha <= 2:
            return
        layer = Image.new("RGBA", frame.size, (0, 0, 0, 0))
        ImageDraw.Draw(layer).ellipse(
            [x - r, y - r, x + r, y + r],
            outline=(20, 20, 24, alpha),
            width=max(2, int(3 * self.zoom**0.4)),
        )
        frame.paste(Image.alpha_composite(frame.convert("RGBA"), layer).convert("RGB"), (0, 0))

    def emit(self, ripple: Ripple | None = None) -> None:
        assert self.base is not None, "call sync()/settle() before emitting frames"
        frame = self.compose(self.base, ripple)
        if self.opening is None:
            self.opening = frame.copy()
        self.sink.write(frame)

    # -- authored motion --------------------------------------------------

    def hold(self, seconds: float) -> None:
        for _ in range(max(1, int(seconds * self.fps))):
            self.emit()

    def point_of(self, selector: str) -> tuple[float, float]:
        loc = self.page.locator(selector).first
        loc.scroll_into_view_if_needed(timeout=5000)
        box = loc.bounding_box()
        if box is None:
            raise RuntimeError(f"no bounding box for {selector!r} -- is it visible?")
        return (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    def _resolve(self, target: str | tuple[float, float]) -> tuple[float, float]:
        return self.point_of(target) if isinstance(target, str) else target

    def move_to(self, target: str | tuple[float, float], seconds: float = 0.45) -> None:
        x0, y0 = self.cursor
        x1, y1 = self._resolve(target)
        n = max(1, int(seconds * self.fps))
        for i in range(1, n + 1):
            t = ease_in_out(i / n)
            self.cursor = (lerp(x0, x1, t), lerp(y0, y1, t))
            self.emit()

    def zoom_to(
        self,
        level: float,
        at: str | tuple[float, float] | None = None,
        seconds: float = 0.9,
        align: str | None = None,
    ) -> None:
        """`align="left"` pins the crop to the safe area's left edge.

        Tables are the case for it: they are far wider than they are tall, so
        any centred zoom eats the identifying first column. Pinning left keeps
        the row labels and drops columns off the right instead, which is the
        direction a reader can afford to lose.
        """
        level = clamp(level, 1.0, self.max_zoom)
        centre = self._resolve(at) if at is not None else (VIEWPORT[0] / 2, VIEWPORT[1] / 2)
        target = self._rect_for(level, centre)

        if align == "left":
            width = target[2] - target[0]
            left = clamp(self.safe[0], 0.0, VIEWPORT[0] - width)
            target = (left, target[1], left + width, target[3])

        start = self.rect
        n = max(1, int(seconds * self.fps))
        for i in range(1, n + 1):
            t = ease_in_out(i / n)
            self.rect = tuple(lerp(start[k], target[k], t) for k in range(4))
            self.emit()

    def zoom_to_fit(self, selector: str, *, pad: float = 48.0, seconds: float = 0.9) -> None:
        """Frame an element by its own geometry.

        Hand-tuned centres and zoom levels break the moment a number gets one
        digit longer or a card reflows; this does not.
        """
        loc = self.page.locator(selector).first
        loc.scroll_into_view_if_needed(timeout=5000)
        box = loc.bounding_box()
        if box is None:
            raise RuntimeError(f"no bounding box for {selector!r}")
        level = min(
            VIEWPORT[0] / max(1.0, box["width"] + 2 * pad),
            VIEWPORT[1] / max(1.0, box["height"] + 2 * pad),
            self.max_zoom,
        )
        centre = (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.zoom_to(max(1.0, level), centre, seconds)

    def loop_back(self, seconds: float = 0.6) -> None:
        """Dissolve to the very first frame so the video loops without a jump.

        A hero video on a landing page plays hundreds of times in a row; the
        seam is the only part most visitors ever consciously notice.
        """
        if self.opening is None:
            return
        assert self.base is not None
        n = max(1, int(seconds * self.fps))
        for i in range(1, n + 1):
            self.sink.write(Image.blend(self.compose(self.base), self.opening, ease_in_out(i / n)))

    def crossfade(self, new_base: Image.Image, seconds: float = 0.22) -> None:
        assert self.base is not None
        old = self.base
        n = max(1, int(seconds * self.fps))
        for i in range(1, n + 1):
            t = ease_in_out(i / n)
            self.sink.write(Image.blend(self.compose(old), self.compose(new_base), t))
        self.base = new_base

    def click(self, *, ripple: float = 0.16, settle: float = 0.2, fade: float = 0.13) -> None:
        """Press first, then let the feedback catch up.

        The ripple used to play out in full before the click was dispatched, so
        the pointer arrived, sat still for a third of a second, and only then
        did anything happen. That reads as hesitation, not as a click. A real
        press has already landed by the time its feedback radiates, over a page
        that has not repainted yet -- which is exactly what the cached base
        frame gives us for free.
        """
        x, y = self.cursor
        self.page.mouse.click(x, y)
        n = max(1, int(ripple * self.fps))
        for i in range(1, n + 1):
            self.emit(Ripple(x, y, i / n))
        with contextlib.suppress(Exception):
            self.page.wait_for_load_state("networkidle", timeout=4000)
        self.page.wait_for_timeout(int(settle * 1000))
        self.crossfade(self.grab(), fade)

    def click_on(self, target: str, *, move: float = 0.32, **kw) -> None:
        self.move_to(target, move)
        self.click(**kw)

    def type_text(self, text: str, *, cps: float = 22.0) -> None:
        """Typing is the one place the page changes every frame, so it captures
        per keystroke -- slow to record, but it is the only honest way to show
        a field filling in."""
        per = 1.0 / cps
        for ch in text:
            self.page.keyboard.type(ch)
            self.page.wait_for_timeout(12)
            self.sync()
            for _ in range(max(1, int(per * self.fps))):
                self.emit()

    def scroll_to(self, target: str | tuple[float, float] | int, seconds: float = 0.9) -> None:
        """Real scrolling, captured per frame.

        Panning a tall full-page screenshot would be cheaper and smoother, but
        it detaches sticky headers from the content and the lie is obvious.
        """
        y0 = self.page.evaluate("window.scrollY")
        if isinstance(target, int):
            y1 = target
        else:
            sel = target if isinstance(target, str) else None
            y1 = self.page.evaluate(
                "(s) => { const e = document.querySelector(s);"
                " return e ? window.scrollY + e.getBoundingClientRect().top - 160"
                "           : window.scrollY; }",
                sel,
            )
        n = max(1, int(seconds * self.fps))
        for i in range(1, n + 1):
            t = ease_in_out(i / n)
            self.page.evaluate("(y) => window.scrollTo(0, y)", lerp(y0, y1, t))
            self.sync()
            self.emit()

    def goto(self, url: str, *, fade: float = 0.25, settle: float = 0.5) -> None:
        self.page.goto(url, wait_until="domcontentloaded")
        with contextlib.suppress(Exception):
            self.page.wait_for_load_state("networkidle", timeout=6000)
        self.page.wait_for_timeout(int(settle * 1000))
        if self.base is None:
            self.sync()
        else:
            self.crossfade(self.grab(), fade)


def derive_outputs(master: Path, outdir: Path, poster_at: float) -> list[Path]:
    mp4, webm, poster = outdir / "demo.mp4", outdir / "demo.webm", outdir / "poster.webp"
    runs = [
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(master),
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "slow",
            "-crf",
            "24",
            "-profile:v",
            "high",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(mp4),
        ],
        [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(master),
            "-an",
            "-c:v",
            "libvpx-vp9",
            "-crf",
            "34",
            "-b:v",
            "0",
            "-row-mt",
            "1",
            "-deadline",
            "good",
            "-cpu-used",
            "2",
            str(webm),
        ],
    ]
    for cmd in runs:
        subprocess.run(cmd, check=True)  # noqa: S603 -- argv built above from literals

    # Through Pillow rather than ffmpeg: plenty of ffmpeg builds ship without a
    # webp encoder, and the poster is not worth a dependency on which one you
    # happen to have.
    raw = subprocess.run(  # noqa: S603 -- argv is literals and our own Paths
        [
            FFMPEG,
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(poster_at),
            "-i",
            str(master),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    Image.open(io.BytesIO(raw)).convert("RGB").save(poster, "WEBP", quality=82, method=6)
    return [mp4, webm, poster]


def probe(page: Page) -> None:
    """Print the accessible names on the page, because scenes are written
    against roles and text rather than CSS classes that churn."""
    rows = page.evaluate(
        """() => [...document.querySelectorAll('a,button,h1,h2,h3,[role=button],th')]
              .filter(e => e.offsetParent !== null)
              .map(e => ({ tag: e.tagName.toLowerCase(),
                           text: (e.innerText || '').trim().split('\\n')[0].slice(0, 60),
                           href: e.getAttribute('href') || '' }))
              .filter(r => r.text)"""
    )
    for r in rows:
        print(f"  {r['tag']:<7} {r['text']!r:<45} {r['href']}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scene", default="tokenomics_hero")
    ap.add_argument("--base-url", default="http://localhost:8080")
    ap.add_argument("--out", type=Path, default=HERE / "out")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--scale", type=int, default=2)
    ap.add_argument("--cursor", type=int, default=28, help="pointer height in px")
    ap.add_argument("--color-scheme", default="light", choices=["light", "dark"])
    ap.add_argument("--poster-at", type=float, default=1.0)
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--probe", metavar="PATH", help="list clickable names on PATH and exit")
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    master = args.out / "master.mp4"

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=not args.headed,
            args=[
                "--force-color-profile=srgb",
                "--font-render-hinting=none",
                "--disable-lcd-text",  # subpixel fringing looks like chroma noise once scaled
                "--hide-scrollbars",
            ],
        )
        context = browser.new_context(
            viewport={"width": VIEWPORT[0], "height": VIEWPORT[1]},
            device_scale_factor=args.scale,
            reduced_motion="reduce",
            color_scheme=args.color_scheme,
            base_url=args.base_url,
        )
        context.add_init_script(QUIET_JS.replace("__CSS__", json.dumps(QUIET_CSS)))
        page = context.new_page()

        if args.probe:
            page.goto(args.base_url + args.probe, wait_until="networkidle")
            probe(page)
            browser.close()
            return 0

        module = importlib.import_module(f"scenes.{args.scene}")
        sink = FrameSink(master, OUTPUT, args.fps)
        rec = Recorder(page, sink, fps=args.fps, scale=args.scale, cursor=args.cursor)
        try:
            module.scene(rec, args.base_url)
        finally:
            sink.close()
            browser.close()

    seconds = sink.count / args.fps
    print(f"master: {master}  ({sink.count} frames, {seconds:.1f}s @ {args.fps}fps)")
    for path in derive_outputs(master, args.out, min(args.poster_at, max(0.0, seconds - 0.1))):
        print(f"  {path.name:<12} {path.stat().st_size / 1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    raise SystemExit(main())
