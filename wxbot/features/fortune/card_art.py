"""Inline artwork for the fortune cards. All geometry and colours are local constants."""

import html

# A carved landscape mark for the four pillars.
SEAL = """
<svg width="24" height="24" viewBox="0 0 24 24" aria-hidden="true">
  <path fill="#bc4934" d="M3 1L20 1.4Q23 1 23 4L22.7 20Q23 23 20 23L4 22.6Q1 23 1 20L1.2 4Q1 1 3 1"/>
  <g fill="none" stroke="#fff5dd" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round">
    <path d="M4 15L9 8L16 18M12 12L15 8L20 15M4 18L9 11L14 18M15 13L19 18M7 18H10"/>
    <circle cx="12" cy="6" r="1.3" fill="#fff5dd"/>
  </g>
</svg>"""

# Keep the left side clear for the heading. Colour washes fade into the paper
# between ridges, so the same illustration also works at the narrowest width.
LANDSCAPE = """
<svg class="landscape" viewBox="0 0 420 172" preserveAspectRatio="none" aria-hidden="true">
  <defs>
    <linearGradient id="sky" x2="0" y2="1">
      <stop stop-color="#eee7d2"/><stop offset=".72" stop-color="#fff9e9"/>
      <stop offset="1" stop-color="#eee8d5"/>
    </linearGradient>
    <linearGradient id="sun" x2=".2" y2="1">
      <stop stop-color="#ce5234"/><stop offset="1" stop-color="#ee9963"/>
    </linearGradient>
    <linearGradient id="far" x2=".1" y2="1">
      <stop stop-color="#67968a"/><stop offset=".92" stop-color="#e8e9d9"/>
    </linearGradient>
    <linearGradient id="ridge" x1="1" x2=".8" y2="1">
      <stop stop-color="#26645d"/><stop offset="1" stop-color="#bbccaf"/>
    </linearGradient>
    <linearGradient id="near" x2=".2" y2="1">
      <stop stop-color="#337267"/><stop offset="1" stop-color="#113f40"/>
    </linearGradient>
    <linearGradient id="mist">
      <stop stop-color="#fcf8ed"/><stop offset=".48" stop-color="#fcf8ed" stop-opacity=".92"/><stop offset="1" stop-color="#fcf8ed" stop-opacity="0"/>
    </linearGradient>
    <filter id="fibre" x="0" y="0" width="100%" height="100%">
      <feTurbulence baseFrequency=".68" numOctaves="3" stitchTiles="stitch"/>
      <feColorMatrix type="saturate" values="0"/>
    </filter>
    <path id="pine" d="M0 0L-.5-4L-4-3L-2-5L-5-4L-1-9L-3-8L0-15L2-10L1-10L4-6L2-6L5-3L1-4L.5 0Z"/>
    <path id="bird" d="M0 0Q4-.2 7 2Q10-2 16-3Q10-.4 7 4Q4 1 0 0"/>
  </defs>
  <path fill="url(#sky)" d="M0 0H420V172H0Z"/>
  <circle cx="315" cy="59" r="31" fill="url(#sun)"/>
  <g fill="none" stroke="#c19853" stroke-width=".6" opacity=".62">
    <circle cx="315" cy="59" r="36"/>
    <path d="M255 42H290M268 45H307M334 56H420M323 59H408M355 53H390"/>
  </g>
  <g fill="#2b4742">
    <use href="#bird" transform="translate(244 51) rotate(-8) scale(.76)"/>
    <use href="#bird" transform="translate(224 60) rotate(9) scale(.57)"/>
    <use href="#bird" transform="translate(264 35) rotate(-11) scale(.45)"/>
  </g>
  <path fill="url(#far)" opacity=".58" d="M122 112L163 97L181 94L207 83L218 86L237 78L251 79L266 68L277 65L296 80L312 77L333 64L355 71L386 48L398 50L420 35V124Z"/>
  <path fill="url(#far)" d="M68 134L140 106L156 107L180 100L195 102L211 92L219 91L227 82L234 83L243 77L250 80L259 91L267 93L280 88L299 96L310 95L337 84L349 77L378 76L420 59V123L291 130L234 125Z"/>
  <path fill="url(#ridge)" d="M175 130L203 119L213 120L235 109L243 109L261 100L267 99L272 94L280 94L297 83L305 80L313 86L320 85L337 76L348 75L358 65L366 64L376 57L381 60L387 59L409 40L420 37V127Z"/>
  <path fill="#fff9e0" opacity=".36" d="M253 115L278 104L290 103L305 80L299 97L309 92L298 105L333 85L352 82L377 57L363 81L374 76L353 96L395 82L370 109Z"/>
  <path fill="url(#far)" d="M0 128L33 113L59 118L78 110L101 113L133 106L151 118L171 113L200 121L231 123L259 134L0 142Z"/>
  <path fill="url(#mist)" d="M0 0H265V141H0Z"/>
  <path fill="url(#ridge)" d="M0 113L17 122L32 122L55 131L73 127L96 134L124 136L151 145L172 147L181 150L0 151Z"/>
  <path fill="#fff8e7" d="M420 117Q326 114 278 118L351 119Q308 123 240 125L370 127L420 122Z" opacity=".82"/>
  <g stroke="#9b9068" fill="none" stroke-width=".65" opacity=".55">
    <path d="M166 138H246M260 137H325M187 141H217M226 143H277M91 154H220M206 158H279M176 163H266M231 167H311M116 161H147M294 150H347"/>
    <path stroke="#bc6535" d="M289 128H331M301 130H336M297 133H322M308 140H334M303 144H324M308 148H336"/>
  </g>
  <g fill="#204e46">
    <use href="#pine" transform="translate(341 107) scale(.72)"/>
    <use href="#pine" transform="translate(348 107)"/>
    <use href="#pine" transform="translate(354 106) scale(.78)"/>
    <use href="#pine" transform="translate(386 103) scale(1.35)"/>
    <use href="#pine" transform="translate(393 103) scale(1.8)"/>
    <use href="#pine" transform="translate(401 102) scale(1.3)"/>
    <use href="#pine" transform="translate(409 99) scale(2.3)"/>
    <use href="#pine" transform="translate(419 96) scale(2.7)"/>
    <path d="M368 104V96H371V104H375V96H377V104ZM361 95Q369 96 373 89Q377 95 385 95L380 97H366Z"/>
    <path d="M373 87V92M362 95Q373 91 384 95" stroke="#23443d" stroke-width=".9"/>
  </g>
  <path fill="url(#near)" d="M420 85L407 91L392 94L380 103L364 102L351 105L339 105L324 116L306 120L297 124L341 124L353 127L420 130Z"/>
  <path fill="url(#ridge)" d="M420 109L391 110L378 116L368 122L350 125L334 131L296 134L420 139Z"/>
  <path fill="url(#near)" d="M0 121L20 127L43 141L67 143L90 154L111 155L135 164L167 166L180 172H0ZM420 126L400 134L391 134L363 147L346 147L327 156L306 159L296 165L265 172H420Z"/>
  <g stroke="#e0bb78" fill="none" stroke-width=".85">
    <path d="M0 121L20 127L43 141L67 143L90 154L111 155L135 164L167 166L180 172M0 126L18 132L39 143L58 146L76 153L90 161M0 135L12 138L33 146L43 151M52 149L77 162L114 166L128 172M0 148L27 154L48 165L68 170"/>
    <path d="M420 126L400 134L391 134L363 147L346 147L327 156L306 159L296 165L265 172M420 134L397 140L373 150L353 152L336 158L320 164L296 171M420 138L406 144L393 145L376 154L359 158L343 168L315 172M420 153L395 158L369 169L354 172"/>
  </g>
  <g transform="translate(241 150)" fill="#264c43">
    <path d="M-17-4Q-1-1 17-4L11 0H-11ZM-10-4Q-9-10-6-10H1Q5-9 6-4Z"/>
    <path stroke="#294d47" stroke-width=".8" d="M7-11L21 2M10-5L8-10"/>
    <path d="M6-11L9-14L12-11ZM6-5L8-11L10-10L11-5Z" fill="#a54025"/>
    <path d="M-14 2H14M-7 4H9" stroke="#547968" stroke-width=".6"/>
  </g>
  <path d="M0 0H420V172H0Z" filter="url(#fibre)" opacity=".16" style="mix-blend-mode:multiply"/>
</svg>"""


# Plum branches, gilt clouds and a round window for the almanac.
PLUM = """
<svg class="landscape" viewBox="0 0 420 172" preserveAspectRatio="none" aria-hidden="true">
  <defs>
    <linearGradient id="vermilion" x2="1" y2=".8">
      <stop stop-color="#912b24"/><stop offset=".62" stop-color="#c1402b"/><stop offset="1" stop-color="#a02a21"/>
    </linearGradient>
    <linearGradient id="silk" x2=".4" y2="1">
      <stop stop-color="#f5db9b"/><stop offset="1" stop-color="#e69a55"/>
    </linearGradient>
    <g id="plum">
      <path d="M0-6C-14-22 13-24 5-6C15-21 27 3 7 2C26 4 9 26 1 7C3 26-23 16-6 3C-24 12-22-16 0-6"/>
      <g stroke="#bc5333" stroke-linecap="round" stroke-width=".85" fill="none">
        <path d="M0 0L-1-9M0 0L3-6M0 0L10-3M0 0L7 5M0 0L3 9M0 0L-4 7M0 0L-8 2M0 0L-6-4"/>
        <path stroke-width="2.4" d="M-1-9h0M3-6h0M10-3h0M7 5h0M3 9h0M-4 7h0M-8 2h0M-6-4h0"/>
      </g>
      <circle r="3" fill="#e8a53d"/>
    </g>
    <path id="petal" d="M0 0Q-7-12 3-12Q9-8 0 0"/>
    <g id="cloud" fill="none" stroke="#f6d297" stroke-width=".85">
      <path d="M0 12H61C70 12 70 4 64 4C63-5 49-8 44 2C40-1 34 0 33 5H10M22 9H41C42 4 48 4 50 7C53-2 63 3 59 8H55M27 16H90"/>
    </g>
  </defs>
  <path fill="url(#vermilion)" d="M0 0H420V172H0Z"/>
  <circle cx="333" cy="83" r="56" fill="url(#silk)"/>
  <g fill="none" stroke="#f2c47d">
    <circle cx="333" cy="83" r="60" stroke-width=".7"/>
    <circle cx="333" cy="83" r="63" stroke-dasharray=".75 3" stroke-width="1.6"/>
  </g>
  <use href="#cloud" transform="translate(202 52) scale(.78)"/>
  <use href="#cloud" transform="translate(325 136) scale(1.2)"/>
  <use href="#cloud" transform="translate(141 158) scale(.6)"/>
  <g fill="#682420">
    <path d="M435 15Q405 26 386 19L358 36L327 43L299 76L285 102L305 78L331 50L362 42L386 33L409 33L432 30Z"/>
    <path d="M385 29Q375 64 347 71L324 94L300 115L268 139L295 123L329 98L351 75L374 67L395 26Z"/>
    <path d="M370 66L370 100L362 112L366 99L364 63M347 76L339 55L348 70M308 70L306 44L299 31L308 41L311 65M325 49L358 0H366L332 48"/>
  </g>
  <g fill="#de6851">
    <use href="#plum" transform="translate(344 43) rotate(55) scale(.84)"/>
    <use href="#plum" transform="translate(308 113) rotate(25) scale(.65)"/>
    <use href="#plum" transform="translate(389 47) rotate(12) scale(.78)"/>
    <use href="#plum" transform="translate(368 92) rotate(13) scale(.53)"/>
  </g>
  <g fill="#fff5d8">
    <use href="#plum" transform="translate(318 61) rotate(10) scale(1.18)"/>
    <use href="#plum" transform="translate(351 79) rotate(-24) scale(.94)"/>
    <use href="#plum" transform="translate(373 22) rotate(52) scale(.98)"/>
    <use href="#plum" transform="translate(293 90) rotate(-29) scale(.65)"/>
    <use href="#plum" transform="translate(411 37) rotate(13) scale(.71)"/>
    <use href="#plum" transform="translate(302 35) scale(.44)"/>
    <use href="#plum" transform="translate(285 128) rotate(46) scale(.5)"/>
    <use href="#petal" transform="translate(231 105) rotate(55) scale(.76)"/>
    <use href="#petal" transform="translate(255 83) rotate(-52) scale(.63)"/>
    <use href="#petal" transform="translate(249 127) rotate(-70) scale(.46)"/>
    <use href="#petal" transform="translate(275 23) rotate(35) scale(.62)"/>
  </g>
  <g fill="#f8cb78">
    <circle cx="229" cy="30" r="1.3"/><circle cx="203" cy="116" r="1.6"/><circle cx="215" cy="91" r="1"/>
    <circle cx="258" cy="36" r="1.6"/><circle cx="273" cy="114" r="1"/><circle cx="308" cy="150" r="1.8"/>
  </g>
</svg>"""


# A dry brush circle. Layering rough washes and individual strands leaves
# the paper visible through the tail of the stroke.
INK_CIRCLE = """
<svg class="brush" viewBox="0 0 228 124" aria-hidden="true">
  <defs>
    <filter id="edge" x="-.2" y="-.3" width="1.4" height="1.6">
      <feTurbulence type="fractalNoise" baseFrequency=".28" numOctaves="3" result="ink"/>
      <feDisplacementMap in="SourceGraphic" in2="ink" scale="6" xChannelSelector="R" yChannelSelector="G"/>
    </filter>
    <filter id="grain" x="0" y="0" width="1" height="1">
      <feTurbulence type="fractalNoise" baseFrequency=".8" numOctaves="3"/>
      <feColorMatrix type="saturate" values="0"/>
      <feComposite in2="SourceGraphic" operator="in"/>
    </filter>
    <linearGradient id="sumi" x1=".6" y1="0" x2=".45" y2="1">
      <stop stop-color="#171a1a"/><stop offset=".5" stop-color="#272923"/>
      <stop offset="1" stop-color="#5b5d59"/>
    </linearGradient>
    <path id="stroke" d="M124 30C163 3 212 43 189 81C173 112 117 128 86 96C52 62 82 5 127-4
        C176-16 217 15 227 58C207 13 168 7 141 17C99 29 85 70 114 94
        C132 109 167 99 179 77C194 47 161 18 124 30"/>
    <circle id="sun" cx="144" cy="63" r="23.5"/>
  </defs>
  <g fill="none" stroke="#b79355" stroke-width=".55">
    <ellipse cx="144" cy="63" rx="81" ry="72" transform="rotate(-18 144 63)"/>
    <circle cx="144" cy="63" r="41"/>
  </g>
  <use href="#stroke" filter="url(#edge)" fill="url(#sumi)"/>
  <g filter="url(#edge)" fill="none" stroke-linecap="round">
    <path stroke="#111616" stroke-width="5" d="M114 96C62 57 120 1 164 10"/>
    <path stroke="#111616" stroke-width="2" d="M82 74Q72 16 146 0Q172-4 202 15M107 81Q95 44 129 29"/>
    <path stroke="#fcfaf5" opacity=".58" stroke-width="1.3"
          d="M193 76Q172 118 124 110Q99 106 89 88M118 98Q154 119 184 83M178 37Q197 59 181 80"/>
    <path stroke="#242624" stroke-width="1.1"
          d="M126 26Q176 6 195 56M168 98Q117 127 91 81M165 91Q140 110 115 91M92 106Q57 73 79 35"/>
  </g>
  <path stroke="#a58950" fill="none" stroke-width=".7" d="M69 79C52 17 155-32 211 19"/>
  <g fill="#252b2a">
    <circle cx="61" cy="29" r="2.4"/><circle cx="51" cy="25" r=".9"/>
    <circle cx="56" cy="33" r=".8"/><circle cx="69" cy="19" r="1.8"/>
    <circle cx="77" cy="97" r=".7"/><circle cx="208" cy="86" r="1.5"/>
    <circle cx="217" cy="75" r=".65"/><circle cx="204" cy="96" r=".8"/>
  </g>
  <use href="#sun" fill="#b73523"/>
  <g filter="url(#grain)" opacity=".28"><use href="#sun"/><use href="#stroke"/></g>
</svg>"""


def _sparkles() -> str:
    # A fixed pattern keeps the stars away from the spread name.
    points = ((14, 38, 1), (40, 14, 1.2), (59, 51, .8), (60, 76, 1), (99, 12, .9),
              (125, 49, .85), (152, 18, .65), (34, 91, 1.1), (12, 106, .75), (13, 119, .7))
    return "".join(f'<circle cx="{x}" cy="{y}" r="{r}"/>' for x, y, r in points)


# Flanking constellations and the crescent moon over the spread.
STARS = f"""
<svg class="stars" viewBox="0 0 420 138" aria-hidden="true">
  <defs>
    <path id="spark" d="M0-7Q.8-.7 5 0Q.8.7 0 7Q-.8.7-5 0Q-.8-.7 0-7"/>
    <g id="sky-side" fill="#fde4aa">
      <g fill="none" stroke="#be97d6" stroke-width=".6">
        <path d="M-10 78Q132-46 330 9M-10 91Q115-37 324 11" opacity=".47"/>
        <path d="M0 18L39 36L24 70L77 54L92 26L135 36" opacity=".55"/>
      </g>
      <use href="#spark" x="24" y="70"/>
      <use href="#spark" x="92" y="26"/>
      <circle cx="39" cy="36" r="1.65"/><circle cx="77" cy="54" r="1.7"/>
      <circle cx="135" cy="36" r="1.4"/>
      {_sparkles()}
      <path d="M147 36H165M175 29Q170 36 175 43Q160 36 175 29M192 27A9 9 0 0 0 192 45Z"/>
    </g>
  </defs>
  <use href="#sky-side"/><use href="#sky-side" transform="translate(420) scale(-1 1)"/>
  <circle cx="210" cy="36" r="11" fill="#f9dd99"/>
  <circle cx="210" cy="36" r="15" fill="none" stroke="#ffdea7" stroke-width=".65"/>
  <path stroke="#ffdea7" d="M210 12V18M196 22L199 25M224 22L221 25M210 54V58"/>
</svg>"""


# A separate gradient per card is essential when all three suits share one SVG
# document. The inner illustration is keyed by the deck glyph.
_TAROT_PALETTE = {  # sky, halo and motif
    "火": ("#4a1c31", "#b84b41", "#ffa879"),
    "水": ("#172d52", "#3376aa", "#94d7ff"),
    "风": ("#302254", "#8265b2", "#e2c0ff"),
    "土": ("#0e383c", "#368879", "#9be0b7"),
}


def _tarot_motif_svg(glyph: str, accent: str, *, is_court: bool) -> str:
    """Return bespoke geometric/celestial SVG artwork centered around (60, 93) for each tarot card."""
    g = str(glyph or "").strip().lower()
    gold = "#ffe1a0"
    soft = "rgba(223,192,127,0.34)"

    if g == "fool":
        return (
            f'<circle cx="82" cy="64" r="9" fill="{accent}" fill-opacity="0.22" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M82 50V53M82 75V78M68 64H71M93 64H96M72 54L74.5 56.5M89.5 71.5L92 74M92 54L89.5 56.5M74.5 71.5L72 74" stroke="{gold}" stroke-width="1.1"/>'
            f'<path d="M26 124 Q46 98 62 112 T96 118" fill="none" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M40 116 L54 88 L68 106" fill="none" stroke="{accent}" stroke-width="1.4"/>'
            f'<circle cx="54" cy="79" r="5.5" fill="none" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M54 71L55.6 76.4L61 78L55.6 79.6L54 85L52.4 79.6L47 78L52.4 76.4Z" fill="{gold}"/>'
        )
    if g == "magician":
        return (
            f'<path d="M44 62 C44 55 54 55 60 62 C66 69 76 69 76 62 C76 55 66 55 60 62 C54 69 44 69 44 62 Z" fill="none" stroke="{gold}" stroke-width="1.4"/>'
            f'<line x1="60" y1="74" x2="60" y2="122" stroke="{gold}" stroke-width="2" stroke-linecap="round"/>'
            f'<polygon points="60,69 63.5,75 60,79 56.5,75" fill="{accent}"/>'
            f'<polygon points="35,96 41,89 47,96 41,103" fill="none" stroke="{accent}" stroke-width="1.2"/>'
            f'<circle cx="79" cy="96" r="6" fill="none" stroke="{accent}" stroke-width="1.2"/>'
            f'<path d="M36 114 H84" stroke="{soft}" stroke-width="1.2"/>'
        )
    if g == "priestess":
        return (
            f'<rect x="29" y="64" width="9" height="58" rx="1.5" fill="none" stroke="{gold}" stroke-width="1.2"/>'
            f'<rect x="82" y="64" width="9" height="58" rx="1.5" fill="none" stroke="{gold}" stroke-width="1.2"/>'
            f'<circle cx="60" cy="86" r="11" fill="{accent}" fill-opacity="0.18" stroke="{gold}" stroke-width="1.4"/>'
            f'<path d="M45 77 A11 11 0 0 0 45 95 A8 8 0 0 1 45 77 Z" fill="{gold}"/>'
            f'<path d="M75 77 A11 11 0 0 1 75 95 A8 8 0 0 0 75 77 Z" fill="{gold}"/>'
            f'<path d="M44 114 Q52 108 60 114 T76 114" fill="none" stroke="{accent}" stroke-width="1.3"/>'
        )
    if g == "empress":
        return (
            f'<path d="M34 72 Q60 52 86 72" fill="none" stroke="{gold}" stroke-width="1.2" stroke-dasharray="2 3"/>'
            f'<polygon points="60,55 62,60 67,60 63,63 64.5,68 60,65 55.5,68 57,63 53,60 58,60" fill="{gold}"/>'
            f'<circle cx="60" cy="91" r="14" fill="{accent}" fill-opacity="0.16" stroke="{gold}" stroke-width="1.6"/>'
            f'<line x1="60" y1="105" x2="60" y2="124" stroke="{gold}" stroke-width="1.6"/>'
            f'<line x1="51" y1="115" x2="69" y2="115" stroke="{gold}" stroke-width="1.6"/>'
        )
    if g == "emperor":
        return (
            f'<path d="M34 120 V74 L46 64 L60 72 L74 64 L86 74 V120 Z" fill="{accent}" fill-opacity="0.12" stroke="{gold}" stroke-width="1.3"/>'
            f'<circle cx="60" cy="88" r="9" fill="none" stroke="{gold}" stroke-width="1.5"/>'
            f'<line x1="60" y1="97" x2="60" y2="116" stroke="{gold}" stroke-width="1.6"/>'
            f'<line x1="51" y1="104" x2="69" y2="104" stroke="{gold}" stroke-width="1.6"/>'
            f'<path d="M40 69 C34 61 44 55 48 63 M80 69 C86 61 76 55 72 63" fill="none" stroke="{accent}" stroke-width="1.4"/>'
        )
    if g == "hierophant":
        return (
            f'<path d="M34 122 V82 A26 26 0 0 1 86 82 V122" fill="none" stroke="{soft}" stroke-width="1.2"/>'
            f'<line x1="60" y1="58" x2="60" y2="118" stroke="{gold}" stroke-width="1.8"/>'
            f'<line x1="51" y1="66" x2="69" y2="66" stroke="{gold}" stroke-width="1.5"/>'
            f'<line x1="48" y1="74" x2="72" y2="74" stroke="{gold}" stroke-width="1.5"/>'
            f'<line x1="45" y1="82" x2="75" y2="82" stroke="{gold}" stroke-width="1.5"/>'
            f'<path d="M46 114 L74 96 M74 114 L46 96" stroke="{accent}" stroke-width="1.3"/>'
            f'<circle cx="44" cy="116" r="3.5" fill="none" stroke="{accent}" stroke-width="1.2"/>'
            f'<circle cx="76" cy="116" r="3.5" fill="none" stroke="{accent}" stroke-width="1.2"/>'
        )
    if g == "lovers":
        return (
            f'<circle cx="60" cy="65" r="8" fill="{accent}" fill-opacity="0.25" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M36 65 Q48 57 52 65 M84 65 Q72 57 68 65" fill="none" stroke="{gold}" stroke-width="1.2"/>'
            f'<circle cx="51" cy="98" r="15" fill="none" stroke="{gold}" stroke-width="1.4"/>'
            f'<circle cx="69" cy="98" r="15" fill="none" stroke="{accent}" stroke-width="1.4"/>'
            f'<polygon points="60,88 65,98 60,108 55,98" fill="{gold}" fill-opacity="0.35" stroke="{gold}" stroke-width="1"/>'
        )
    if g == "chariot":
        return (
            f'<polygon points="60,57 82,70 76,105 60,119 44,105 38,70" fill="{accent}" fill-opacity="0.14" stroke="{gold}" stroke-width="1.4"/>'
            f'<circle cx="60" cy="88" r="11" fill="none" stroke="{gold}" stroke-width="1.3"/>'
            f'<line x1="60" y1="77" x2="60" y2="99" stroke="{gold}" stroke-width="1.1"/>'
            f'<line x1="49" y1="88" x2="71" y2="88" stroke="{gold}" stroke-width="1.1"/>'
            f'<path d="M34 64 A6 6 0 1 0 42 72 A4.5 4.5 0 1 1 34 64 Z" fill="{gold}"/>'
            f'<path d="M86 64 A6 6 0 1 1 78 72 A4.5 4.5 0 1 0 86 64 Z" fill="{gold}"/>'
        )
    if g == "strength":
        return (
            f'<path d="M44 63 C44 56 54 56 60 63 C66 70 76 70 76 63 C76 56 66 56 60 63 C54 70 44 70 44 63 Z" fill="none" stroke="{gold}" stroke-width="1.4"/>'
            f'<circle cx="60" cy="98" r="20" fill="none" stroke="{accent}" stroke-width="1.3" stroke-dasharray="4 3"/>'
            f'<circle cx="60" cy="98" r="13" fill="{accent}" fill-opacity="0.2" stroke="{gold}" stroke-width="1.5"/>'
            f'<polygon points="60,86 63,95 72,98 63,101 60,110 57,101 48,98 57,95" fill="{gold}"/>'
        )
    if g == "hermit":
        return (
            f'<polygon points="28,122 50,94 65,112 78,98 92,122" fill="{soft}" stroke="{gold}" stroke-width="1.1"/>'
            f'<polygon points="60,60 72,81 48,81" fill="none" stroke="{gold}" stroke-width="1.3"/>'
            f'<polygon points="60,87 72,66 48,66" fill="none" stroke="{accent}" stroke-width="1.3"/>'
            f'<circle cx="60" cy="73.5" r="3.5" fill="{gold}"/>'
            f'<path d="M60 52V56M42 73.5H46M74 73.5H78" stroke="{gold}" stroke-width="1.1"/>'
        )
    if g == "wheel":
        return (
            f'<circle cx="60" cy="92" r="26" fill="{accent}" fill-opacity="0.1" stroke="{gold}" stroke-width="1.5"/>'
            f'<circle cx="60" cy="92" r="18" fill="none" stroke="{gold}" stroke-width="1.1"/>'
            f'<circle cx="60" cy="92" r="6" fill="{gold}" fill-opacity="0.35" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M60 66V118M34 92H86M41.6 73.6L78.4 110.4M78.4 73.6L41.6 110.4" stroke="{gold}" stroke-width="1.1"/>'
            f'<circle cx="33" cy="64" r="2.2" fill="{accent}"/><circle cx="87" cy="64" r="2.2" fill="{accent}"/>'
            f'<circle cx="33" cy="120" r="2.2" fill="{accent}"/><circle cx="87" cy="120" r="2.2" fill="{accent}"/>'
        )
    if g == "justice":
        return (
            f'<line x1="60" y1="56" x2="60" y2="122" stroke="{gold}" stroke-width="1.8"/>'
            f'<polygon points="60,52 63.5,60 56.5,60" fill="{gold}"/>'
            f'<line x1="34" y1="78" x2="86" y2="78" stroke="{gold}" stroke-width="1.5"/>'
            f'<path d="M38 78 L31 99 H45 Z M82 78 L75 99 H89 Z" fill="none" stroke="{accent}" stroke-width="1.15"/>'
            f'<path d="M30 99 A8 5 0 0 0 46 99 Z M74 99 A8 5 0 0 0 90 99 Z" fill="{gold}" fill-opacity="0.4" stroke="{gold}" stroke-width="1.1"/>'
            f'<line x1="51" y1="112" x2="69" y2="112" stroke="{gold}" stroke-width="1.6"/>'
        )
    if g == "hanged":
        return (
            f'<line x1="34" y1="62" x2="86" y2="62" stroke="{gold}" stroke-width="2"/>'
            f'<line x1="60" y1="62" x2="60" y2="82" stroke="{gold}" stroke-width="1.4"/>'
            f'<polygon points="44,82 76,82 60,108" fill="{accent}" fill-opacity="0.16" stroke="{gold}" stroke-width="1.4"/>'
            f'<circle cx="60" cy="116" r="8" fill="none" stroke="{accent}" stroke-width="1.3" stroke-dasharray="2.5 2"/>'
            f'<circle cx="60" cy="116" r="3.2" fill="{gold}"/>'
        )
    if g == "death":
        return (
            f'<circle cx="60" cy="96" r="14" fill="{accent}" fill-opacity="0.18" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M40 116 Q60 98 80 116" fill="none" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M35 66 A28 28 0 0 1 83 78 A22 22 0 0 0 38 76 Z" fill="{gold}" fill-opacity="0.85"/>'
            f'<line x1="40" y1="70" x2="76" y2="120" stroke="{gold}" stroke-width="1.4"/>'
            f'<circle cx="60" cy="96" r="4" fill="{gold}"/>'
        )
    if g == "temperance":
        return (
            f'<path d="M35 68 H51 L47 80 H39 Z" fill="{accent}" fill-opacity="0.22" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M69 106 H85 L81 118 H73 Z" fill="{accent}" fill-opacity="0.22" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M46 80 C52 94 68 92 74 106" fill="none" stroke="{accent}" stroke-width="1.8"/>'
            f'<path d="M49 78 C56 89 65 89 72 102" fill="none" stroke="{gold}" stroke-width="1" stroke-dasharray="2 2"/>'
            f'<rect x="52" y="84" width="16" height="16" fill="none" stroke="{gold}" stroke-width="1.1"/>'
            f'<polygon points="60,86 66,98 54,98" fill="{gold}" fill-opacity="0.45"/>'
        )
    if g == "devil":
        return (
            f'<circle cx="60" cy="93" r="24" fill="none" stroke="{soft}" stroke-width="1.2"/>'
            f'<polygon points="60,115 46,74 79,99 41,99 74,74" fill="none" stroke="{accent}" stroke-width="1.45" stroke-linejoin="round"/>'
            f'<path d="M40 62 C36 72 44 78 51 75 M80 62 C84 72 76 78 69 75" fill="none" stroke="{gold}" stroke-width="1.5"/>'
            f'<circle cx="60" cy="93" r="3" fill="{gold}"/>'
        )
    if g == "tower":
        return (
            f'<rect x="46" y="76" width="28" height="46" fill="{accent}" fill-opacity="0.14" stroke="{gold}" stroke-width="1.4"/>'
            f'<path d="M43 76 L47 68 L54 73 L60 66 L66 73 L73 68 L77 76" fill="none" stroke="{gold}" stroke-width="1.3"/>'
            f'<path d="M84 54 L63 74 L72 77 L52 98" fill="none" stroke="{accent}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>'
            f'<circle cx="38" cy="70" r="2" fill="{gold}"/><circle cx="84" cy="84" r="2" fill="{gold}"/>'
        )
    if g == "star":
        return (
            f'<polygon points="60,60 64,78 82,82 64,86 60,104 56,86 38,82 56,78" fill="{gold}" fill-opacity="0.9"/>'
            f'<polygon points="60,68 62.5,79.5 74,82 62.5,84.5 60,96 57.5,84.5 46,82 57.5,79.5" fill="{accent}"/>'
            f'<circle cx="38" cy="64" r="2.2" fill="{gold}"/><circle cx="82" cy="64" r="2.2" fill="{gold}"/>'
            f'<circle cx="33" cy="96" r="1.8" fill="{accent}"/><circle cx="87" cy="96" r="1.8" fill="{accent}"/>'
            f'<path d="M30 116 Q45 109 60 116 T90 116" fill="none" stroke="{accent}" stroke-width="1.3"/>'
            f'<path d="M36 122 Q48 117 60 122 T84 122" fill="none" stroke="{soft}" stroke-width="1.1"/>'
        )
    if g == "moon":
        # The tips are 34 units apart. Follow the disc's long arc, then
        # return on a flatter short arc so the crescent has a visible fill.
        return (
            f'<circle cx="60" cy="78" r="18" fill="{accent}" fill-opacity="0.16" stroke="{soft}" stroke-width="1.2"/>'
            f'<path d="M66 61 A18 18 0 1 0 66 95 A20 20 0 0 1 66 61 Z" fill="{gold}"/>'
            f'<rect x="30" y="99" width="11" height="23" fill="none" stroke="{gold}" stroke-width="1.2"/>'
            f'<rect x="79" y="99" width="11" height="23" fill="none" stroke="{gold}" stroke-width="1.2"/>'
            f'<path d="M60 100 Q54 110 60 122" fill="none" stroke="{accent}" stroke-width="1.4"/>'
        )
    if g == "sun":
        rays = []
        for deg in range(0, 360, 30):
            r1, r2 = (20, 30) if deg % 60 == 0 else (20, 26)
            rays.append(
                f'<line x1="60" y1="{92 - r1}" x2="60" y2="{92 - r2}" '
                f'stroke="{gold if deg % 60 == 0 else accent}" stroke-width="{1.6 if deg % 60 == 0 else 1.1}" '
                f'transform="rotate({deg} 60 92)"/>'
            )
        return (
            "".join(rays)
            + f'<circle cx="60" cy="92" r="16" fill="{accent}" fill-opacity="0.26" stroke="{gold}" stroke-width="1.6"/>'
            + f'<circle cx="60" cy="92" r="8" fill="{gold}" fill-opacity="0.55" stroke="{gold}" stroke-width="1.1"/>'
        )
    if g == "judgement":
        return (
            f'<path d="M60 56 L55 76 L65 76 Z" fill="{gold}" fill-opacity="0.8"/>'
            f'<path d="M46 82 Q60 90 74 82 M40 89 Q60 100 80 89" fill="none" stroke="{accent}" stroke-width="1.3"/>'
            f'<path d="M34 114 Q47 98 60 112 Q73 98 86 114" fill="none" stroke="{gold}" stroke-width="1.6"/>'
            f'<line x1="60" y1="98" x2="60" y2="122" stroke="{gold}" stroke-width="1.4"/>'
            f'<line x1="52" y1="112" x2="68" y2="112" stroke="{gold}" stroke-width="1.4"/>'
        )
    if g == "world":
        return (
            f'<ellipse cx="60" cy="92" rx="22" ry="30" fill="none" stroke="{gold}" stroke-width="1.6"/>'
            f'<ellipse cx="60" cy="92" rx="18" ry="26" fill="none" stroke="{accent}" stroke-width="1" stroke-dasharray="3 3"/>'
            f'<polygon points="60,72 72,92 60,112 48,92" fill="{accent}" fill-opacity="0.2" stroke="{gold}" stroke-width="1.4"/>'
            f'<circle cx="60" cy="92" r="3.5" fill="{gold}"/>'
            f'<circle cx="32" cy="64" r="2.2" fill="{gold}"/><circle cx="88" cy="64" r="2.2" fill="{gold}"/>'
            f'<circle cx="32" cy="120" r="2.2" fill="{gold}"/><circle cx="88" cy="120" r="2.2" fill="{gold}"/>'
        )

    # Leave room for the crown inside the medallion on court cards.
    if g == "wands":
        emblem = f"""
          <path d="M60 69V121M56 119L60 124L64 119M60 93L43 80M60 104L76 91M60 112L48 103"
                stroke-width="2.3"/>
          <path d="M60 75Q47 67 60 57Q73 67 60 75M51 85Q39 85 37 73Q48 72 51 85
                   M68 98Q70 85 83 85Q81 98 68 98M54 108Q43 109 42 98Q51 99 54 108" fill="{accent}"/>
          <path d="M75 68v11m-5-5h10M39 91v4m-2-2h4"/>"""
    elif g == "cups":
        emblem = f"""
          <path d="M40 76H80Q78 103 60 105Q42 103 40 76Z" fill="{accent}" fill-opacity=".38"/>
          <path d="M40 80C24 74 31 96 48 97M80 80C96 74 89 96 72 97M60 105V117M46 121H74L60 116Z"/>
          <path d="M60 59Q70 73 60 72Q50 73 60 59Z" fill="{accent}"/>
          <path d="M45 84Q52 80 60 84T75 84M48 89Q54 86 60 89T72 89M43 69V63M40 66H46M77 69V63M74 66H80"/>"""
    elif g == "swords":
        emblem = f"""
          <path d="M60 57L65 70L63 105H57L55 70Z" fill="{accent}" fill-opacity=".6"/>
          <path d="M60 62V104M42 108Q60 100 78 108M60 105V118" stroke-width="2"/>
          <path d="M51 89Q37 83 33 72Q44 74 51 83M69 89Q83 83 87 72Q76 74 69 83
                   M37 85L51 95M83 85L69 95" stroke="{accent}"/>
          <circle cx="60" cy="121" r="3" fill="{gold}"/>"""
    elif g == "pentacles":
        emblem = f"""
          <circle cx="60" cy="92" r="26" fill="{accent}" fill-opacity=".22"/>
          <circle cx="60" cy="92" r="22" stroke-dasharray="1 3"/>
          <path d="M60 73L71 107L42 86H78L49 107Z" stroke-width="2"/>
          <circle cx="60" cy="92" r="3" fill="{gold}"/>"""
    else:
        return f'<path d="M60 68L65 87L84 92L65 97L60 116L55 97L36 92L55 87Z" fill="{gold}"/>'

    suit = f'<g fill="none" stroke="{gold}" stroke-width="1.4">{emblem}</g>'
    if is_court:
        return (
            f'<path d="M49 69L46 60L54 64L60 56L66 64L74 60L71 69Z" fill="{gold}"/>'
            f'<g transform="translate(14.4 30) scale(.76)">{suit}</g>'
        )
    return suit


def tarot_frame(idx: int, numeral: str, glyph: str, element: str, *, is_court: bool, reversed_card: bool) -> str:
    sky, glow, accent = _TAROT_PALETTE.get(element, ("#30234b", "#7f5599", "#e8c987"))
    motif = _tarot_motif_svg(glyph, accent, is_court=is_court)
    rays = "".join(
        f'<path d="M60 53V{43 if deg % 30 else 37}" transform="rotate({deg} 60 90)"/>'
        for deg in range(0, 360, 10)
    )
    rotation = ' transform="rotate(180 60 96)"' if reversed_card else ""
    return f"""
<svg class="face" viewBox="0 0 120 192" aria-hidden="true">
  <defs>
    <linearGradient id="sky{idx}" x2=".2" y2="1">
      <stop stop-color="{sky}"/><stop offset=".44" stop-color="{glow}"/>
      <stop offset=".83" stop-color="{sky}"/><stop offset="1" stop-color="#18152c"/>
    </linearGradient>
    <linearGradient id="rim{idx}" x2="1" y2=".9">
      <stop stop-color="#fce5ac"/><stop offset=".47" stop-color="#c29257"/>
      <stop offset=".82" stop-color="#fff0bd"/><stop offset="1" stop-color="#deb875"/>
    </linearGradient>
    <g id="sprig{idx}" stroke="#e8c684" fill="#e8c684" stroke-width=".6">
      <path d="M52 172Q16 155 14 117" fill="none"/>
      <path d="M17 133Q11 128 12 122Q16 126 17 133M19 138Q18 129 22 127Q23 131 19 138
               M24 147Q16 143 14 136Q19 138 24 147M29 154Q22 144 27 139Q30 145 29 154
               M34 160Q25 159 20 151Q29 154 34 160M42 166Q34 160 35 152Q41 158 42 166"/>
      <path d="M13 23Q26 19 27 12Q27 22 13 23M15 31L17 38L15 44L13 38Z"/>
    </g>
  </defs>
  <g{rotation}>
    <rect x=".7" y=".7" width="118.6" height="190.6" fill="url(#sky{idx})" stroke="url(#rim{idx})" stroke-width="1.4" rx="9"/>
    <g fill="none" stroke="url(#rim{idx})">
      <path d="M15 6H105Q107 13 114 15V177Q107 179 105 186H15Q13 179 6 177V15Q13 13 15 6Z" stroke-width=".85"/>
      <path d="M9 111V70Q9 39 60 30Q111 39 111 70V111" stroke-width=".6"/>
      <path d="M10 95Q13 43 60 34Q107 43 110 95" stroke-dasharray="1 3"/>
    </g>
    <g stroke="#fee3aa" stroke-width=".7" opacity=".85">{rays}</g>
    <circle cx="60" cy="90" r="37" fill="{sky}" fill-opacity=".84" stroke="#ffe2a1" stroke-width=".8"/>
    <circle cx="60" cy="90" r="34.5" fill="none" stroke="#ffdfa1" stroke-opacity=".54" stroke-dasharray=".9 2.5"/>
    <g transform="translate(6 8) scale(.9)" stroke-linecap="round" stroke-linejoin="round">{motif}</g>
    <g fill="#ffe6a7">
      <path d="M24 52l1.3 4.5L29 58l-3.7 1.3L24 64l-1.2-4.7L19 58l3.8-1.5ZM96 52l1.3 4.5L101 58l-3.7 1.3L96 64l-1.2-4.7L91 58l3.8-1.5Z"/>
      <path d="M60 146L62 155L69 157L62 159L60 168L58 159L51 157L58 155Z"/>
      <circle cx="38" cy="38" r="1.3"/><circle cx="82" cy="38" r="1.3"/>
      <circle cx="17" cy="76" r=".85"/><circle cx="103" cy="76" r=".85"/>
      <circle cx="40" cy="144" r="1.2"/><circle cx="80" cy="144" r="1.2"/>
      <circle cx="46" cy="151" r=".9"/><circle cx="74" cy="151" r=".9"/>
      <circle cx="60" cy="174" r="2.5"/>
    </g>
    <use href="#sprig{idx}"/><use href="#sprig{idx}" transform="translate(120) scale(-1 1)"/>
    <text x="60" y="23" text-anchor="middle" font-family="Georgia,serif" font-weight="bold"
          font-size="13" letter-spacing="1" fill="#ffefc4">{html.escape(numeral)}</text>
  </g>
</svg>"""
