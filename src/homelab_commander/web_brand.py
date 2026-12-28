"""Thelyn technical shortbow mark, shared by HTML, favicon and PWA.

Keep the wordmark and translated descriptor in HTML.
"""
VIEWBOX = (1000, 660)
DARK_SURFACE = "#11181f"
LIGHT_INK = "#173140"
DARK_INK = "#eaf6fa"
LIGHT_ACCENT = "#1ad8c4"
DARK_ACCENT = "#3ad0cb"

# (role, polygon) in the original visual proportions, mirrored horizontally.
POLYGONS = (
    ("ink", ((500,20),(544,90),(763,157),(973,394),(939,454),(929,427),(934,408),
             (738,225),(548,190),(535,207),(500,137),(465,207),(452,190),
             (262,225),(66,408),(71,427),(61,454),(27,394),(237,157),(456,90))),
    ("ink", ((500,200),(578,470),(500,429),(422,470))),
    ("accent", ((100,440),(409,443),(404,462),(100,460))),
    ("accent", ((900,440),(591,443),(596,462),(900,460))),
    ("accent", ((500,462),(541,484),(500,639),(459,484))),
)
CIRCLES = (("accent",(100,449),27),("accent",(900,449),27))

# Original arrow polygons from the approved shortbow, not redrawn chevrons.
# Normalize each to its own bounding box for a proportion-preserving UI mask.
def fold_geometry(expanded):
    role, points = POLYGONS[1 if expanded else 4]
    xs, ys = zip(*points)
    x0, y0 = min(xs), min(ys)
    width, height = max(xs) - x0, max(ys) - y0
    polygon = ", ".join(f"{(x-x0)/width*100:.6g}% {(y-y0)/height*100:.6g}%" for x, y in points)
    return f"polygon({polygon})", f"{width} / {height}"



def mark_paths(*, standalone=False, dark=False):
    colors={"ink":DARK_INK if dark else LIGHT_INK,"accent":DARK_ACCENT if dark else LIGHT_ACCENT}
    pieces=[]
    for role,points in POLYGONS:
        path="M" + " L".join(f"{x} {y}" for x,y in points) + " Z"
        attr=f' fill="{colors[role]}"' if standalone else ""
        pieces.append(f'<path class="brand-{role}"{attr} d="{path}"/>')
    for role,(x,y),radius in CIRCLES:
        attr=f' fill="{colors[role]}"' if standalone else ""
        pieces.append(f'<circle class="brand-{role}"{attr} cx="{x}" cy="{y}" r="{radius}"/>')
    return "".join(pieces)


def inline_mark():
    return ('<svg class="brand-mark" viewBox="0 0 1000 660" aria-hidden="true" focusable="false">'
            + mark_paths() + "</svg>")


# Two static assets use presentation fill attributes only, keeping the
# existing strict stylesheet CSP. The browser chooses based on chrome and
# the inline page mark follows the explicit page theme.
def favicon(*, dark=False):
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 1000">'
            '<g transform="translate(0 170)">' + mark_paths(standalone=True, dark=dark) + '</g></svg>')


FAVICON = favicon()
FAVICON_DARK = favicon(dark=True)
