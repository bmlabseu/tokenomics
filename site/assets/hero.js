/* Two small behaviours, both progressive enhancements.
 *
 * The hero tilt is a CSS scroll-driven animation wherever the browser supports
 * one; this file only takes over when it does not, so the two never write to
 * the same property at the same time. Base CSS leaves the frame flat, which
 * means "no JS and no scroll timelines" still renders a finished hero rather
 * than a permanently skewed one.
 */
;(function () {
  'use strict'

  var reduced = window.matchMedia('(prefers-reduced-motion: reduce)')

  /* Nav: a border and a blur, but only once the page has actually moved. */
  var nav = document.getElementById('nav')
  if (nav) {
    var onScroll = function () {
      nav.classList.toggle('is-stuck', window.scrollY > 8)
    }
    onScroll()
    window.addEventListener('scroll', onScroll, { passive: true })
  }

  /* Reveal: sections fade in, drawings draw, bars and counters run, each once,
     when the block first comes into view. Animating on load means the whole
     thing has finished before anyone has scrolled to it, which is the same as
     not animating at all. The hidden states in CSS only apply under
     `.js-reveal`, set here, so without this script nothing is ever hidden. */
  var blocks = document.querySelectorAll('[data-reveal]')
  if (blocks.length) {
    if (!reduced.matches && 'IntersectionObserver' in window) {
      document.documentElement.classList.add('js-reveal')
    }

    var counters = function (root) {
      root.querySelectorAll('[data-count]').forEach(function (el) {
        var target = parseFloat(el.getAttribute('data-count'))
        var prefix = el.getAttribute('data-prefix') || ''
        var suffix = el.getAttribute('data-suffix') || ''
        var group = el.hasAttribute('data-group')
        if (reduced.matches) return
        var t0 = null
        var step = function (now) {
          if (t0 === null) t0 = now
          var p = Math.min(1, (now - t0) / 900)
          var eased = 1 - Math.pow(1 - p, 3)
          var v = Math.round(target * eased)
          el.textContent = prefix + (group ? v.toLocaleString('en-US') : v) + suffix
          if (p < 1) window.requestAnimationFrame(step)
        }
        el.textContent = prefix + '0' + suffix
        window.requestAnimationFrame(step)
      })
    }

    if (!('IntersectionObserver' in window)) {
      blocks.forEach(function (b) {
        b.classList.add('is-in')
      })
    } else {
      var io = new IntersectionObserver(
        function (entries) {
          entries.forEach(function (e) {
            if (!e.isIntersecting) return
            e.target.classList.add('is-in')
            counters(e.target)
            io.unobserve(e.target)
          })
        },
        /* An edge trigger rather than a visibility ratio: a block more than
           four viewports tall would never reach 25% and never reveal. */
        { rootMargin: '0px 0px -12% 0px' },
      )
      blocks.forEach(function (b) {
        io.observe(b)
      })
    }
  }

  var supportsTimeline =
    window.CSS &&
    CSS.supports &&
    (CSS.supports('animation-timeline: scroll()') ||
      CSS.supports('animation-timeline', 'scroll()'))

  var frame = document.getElementById('heroFrame')
  if (!frame || supportsTimeline || reduced.matches) return

  document.documentElement.classList.add('js-tilt')

  var TILT = 26 // degrees at rest, matching the @keyframes above
  var MIN_SCALE = 0.87
  var LIFT = 48 // px
  var ticking = false

  function apply() {
    ticking = false
    /* Progress across the first ~72vh of scroll, the same range the CSS uses. */
    var span = window.innerHeight * 0.72
    var p = Math.min(1, Math.max(0, window.scrollY / span))
    /* Ease out cubic: most of the unfolding happens early, so the frame is
       readable almost immediately rather than after a deliberate scroll. */
    var e = 1 - Math.pow(1 - p, 3)

    frame.style.transform =
      'rotateX(' +
      (TILT * (1 - e)).toFixed(2) +
      'deg) scale(' +
      (MIN_SCALE + (1 - MIN_SCALE) * e).toFixed(4) +
      ') translateY(' +
      (LIFT * (1 - e)).toFixed(1) +
      'px)'
    frame.style.opacity = (0.75 + 0.25 * e).toFixed(3)
  }

  function request() {
    if (!ticking) {
      ticking = true
      window.requestAnimationFrame(apply)
    }
  }

  apply()
  window.addEventListener('scroll', request, { passive: true })
  window.addEventListener('resize', request, { passive: true })
})()
