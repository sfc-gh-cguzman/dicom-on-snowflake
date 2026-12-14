"""Build step: copy the OHIF dist out of node_modules into viewer_dist/, then theme it.

Same layout probe as the SPCS router's Dockerfile (@ohif/app, else @ohif/viewer),
then the Snow DICOM app-config.js on top. Fails the build if index.html is missing.
"""
import pathlib
import shutil
import sys

root = pathlib.Path(__file__).resolve().parents[1]
mods = root / "viewer" / "node_modules" / "@ohif"
src = next((p for p in (mods / "app" / "dist", mods / "viewer" / "dist") if p.is_dir()), None)
if src is None:
    sys.exit(f"FATAL: no OHIF dist under {mods}")
dst = root / "viewer_dist"
shutil.rmtree(dst, ignore_errors=True)
shutil.copytree(src, dst)
shutil.copy(root / "viewer" / "app-config.js", dst / "app-config.js")
if not (dst / "index.html").is_file():
    sys.exit("FATAL: viewer_dist/index.html missing")

# --- Snow DICOM theme (visual only) ------------------------------------------
# 1. Swap OHIF's compiled legacy colors per viewer/theme/palette.json.
# 2. Add the theme stylesheet last, the icon, title and favicon.
# Each step must change something, so an OHIF upgrade that moves things fails
# the build instead of silently shipping the stock look.
import json  # noqa: E402
import re  # noqa: E402

theme = root / "viewer" / "theme"
palette = {k: v for k, v in json.loads((theme / "palette.json").read_text()).items()
           if not k.startswith("_")}
swapped = 0
for css in dst.glob("*.css"):
    text = css.read_text()
    new = re.sub(r"rgb\((\d+ \d+ \d+)/",
                 lambda m: f"rgb({palette.get(m.group(1), m.group(1))}/", text)
    if new != text:
        swapped += sum(text.count(f"rgb({k}/") for k in palette)
        css.write_text(new)
if swapped == 0:
    sys.exit("FATAL: palette matched no OHIF colors; OHIF CSS changed")

for name in ("snowflake-theme.css", "snow-dicom-icon.svg"):
    shutil.copy(theme / name, dst / name)

index = dst / "index.html"
html = index.read_text()
html, n_title = re.subn(r"<title>[^<]*</title>", "<title>Snow DICOM</title>", html, count=1)
html, n_icons = re.subn(r'<link[^>]+rel="(?:shortcut )?icon"[^>]*>', "", html)
html, n_head = re.subn(
    r"</head>",
    '<link rel="icon" type="image/svg+xml" href="/snow-dicom-icon.svg">'
    '<meta name="theme-color" content="#0C1524">'
    '<link rel="stylesheet" href="/snowflake-theme.css"></head>',
    html, count=1)
if not (n_title and n_head):
    sys.exit("FATAL: index.html layout changed; theme not applied")
index.write_text(html)
print(f"theme: {swapped} color swaps, title, {n_icons} stock icons replaced")
print(f"staged OHIF from {src} -> {dst}")
