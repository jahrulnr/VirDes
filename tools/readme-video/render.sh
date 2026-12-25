#!/bin/sh
# Compose the two clips of capture.mjs into the showcase video and its GIF.
# Everything is installed and written outside the repository.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
work=${VIRDES_VIDEO_DIR:-$HOME/.cache/virdes-video}
build=$work/build
out=$work/out

mkdir -p "$build/public" "$out"
rm -rf "$build/src"
cp -r "$here/package.json" "$here/src" "$build/"
cp "$work/raw/person.mp4" "$work/raw/agent.mp4" "$work/raw/beats.json" "$build/public/"
cd "$build"
npm install --no-fund --no-audit --loglevel=error

npx remotion render src/index.jsx Showcase "$out/virdes-showcase.mp4" \
  --codec=h264 --crf=16 --color-space=bt709 --concurrency="${VIRDES_VIDEO_THREADS:-6}" \
  --log=error ${VIRDES_VIDEO_BROWSER:+--browser-executable="$VIRDES_VIDEO_BROWSER"}

ffmpeg -v error -y -i "$out/virdes-showcase.mp4" -filter_complex \
  "fps=15,scale=960:-2:flags=lanczos,split[a][b];[a]palettegen=stats_mode=full[p];[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle" \
  "$out/virdes-showcase.gif"
ls -l "$out"
