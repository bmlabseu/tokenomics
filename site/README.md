# site

The commercial marketing site. Static HTML, one stylesheet, one small script.
No build step and no dependencies, so it deploys to anything that serves a
directory.

```bash
make site          # serve on http://localhost:7001
make site-media    # re-record the hero video into assets/media/
```

Port 7001 rather than 7000 on purpose: macOS ControlCenter holds 7000 and 5000
for AirPlay Receiver on IPv6, and `localhost` resolves to `::1` first. A server
bound to IPv4 there starts fine and the browser gets AirPlay's 403 instead.

## Positioning

This site is the commercial front door. It does not describe the product as
open source, does not link to a repository, and does not mention a licence.
That is a deliberate separation from the repository's own README, which does.
If the core is ever released, this is the file to revisit first.

Every CTA points at `hello@tokenomics.dev`. There are no docs and no sign-in behind
those links yet, so `#demo`, `#pricing` and the mail links are the only honest
destinations right now. Pricing is per seat, per month: 7,99 EUR up to three
seats, 14,99 EUR from three seats; the figures on the page are the source of
truth and came from the founder directly. Managed agents carry no per-agent
fee: each seat adds 25k attributed agent requests to an org-wide pool, with
4,99 EUR per additional 100k beyond it. The founder set the seat prices and the
no-per-agent-fee shape; the 25k and 4,99 figures are unconfirmed placeholders.

## Copy rules

Two constraints worth keeping when editing:

1. **At most two em dashes on the whole page.** There is currently one, in the
   `<title>`. Rewrite around them: a full stop or a colon almost always reads
   better in this voice anyway.
2. **No invented proof.** No customer logos, testimonials, adoption counts or
   benchmark claims, because there are none to show. The page argues that our
   numbers can be defended, so inventing numbers on it would be a strange first
   move. The figures inside the three panels are illustrative product UI, not
   results from anybody's account, and should stay obviously generic.

## Design

Calm, bright and product-first: the page gets out of the way so the product
can be the loudest thing on it.

- **Paper and sky.** A near-white page in true greys, hairline rules, and one
  sky accent split into a bright (marks, chart lines, bars) and a deep (text,
  eyebrows), because the bright is unreadable as text and the deep is dull as
  a line. The hero sits on a soft, blurred sky wash; nothing else does.
- **The product in dark frames.** The hero frame and the flagship pricing card
  use the app's own dark surfaces, so they read as the product rather than as
  page furniture.
- **Three faces.** Outfit for headlines, Inter for everything you read, Geist
  Mono only for figures that behave like an instrument (specs, amounts).
  Emphasis inside a headline is carried by tone, a lighter grey on the same
  face, never by a second typeface. Google Fonts is the site's one runtime
  dependency.
- **A floating pill nav** that frosts once the page scrolls, and a small
  uppercase sky eyebrow above each section heading so a skimming reader can
  find their place.
- **A two-tone manifesto** (ink opening, grey continuation) states the
  argument once, large, between the hero and the platform section.

Reference research (screenshots studied, no code copied): solidtime.io for the
overall tone, hero wash, pill nav and dark product frames. The em-dash budget
(at most two on the page) and the no-invented-proof rule both still apply.

## The hero

`assets/media/` is **gitignored**. The hero is whatever `scripts/demo-video`
last rendered, which keeps 6 MB of video out of git history and means the site
cannot drift from the product: re-record and the site is current.

The dark render matches this site's dark frame. `make site-media` also leaves a `master.mp4`
in that directory, the near-lossless intermediate the delivery files come from.
The page does not reference it.

## The scroll effect

The hero frame starts tilted back in 3D and flattens as the page scrolls. It is
a CSS scroll-driven animation (`animation-timeline: scroll()`) where the browser
supports one, and a small `requestAnimationFrame` fallback where it does not.
`assets/hero.js` checks support and only takes over if the CSS path is
unavailable, so the two never write the same property at once.

The base state in CSS is flat and full size, so a browser with neither scroll
timelines nor JavaScript gets a finished hero rather than a permanently skewed
one. `prefers-reduced-motion` disables it entirely.
