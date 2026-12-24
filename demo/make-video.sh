#!/usr/bin/env bash
# Build the demo video: title card + recorded terminal + the report page that
# was made in the recording + end card.
# Output: demo/out/backupcheckup-demo.mp4, demo.gif and still frames to review.
# Needs: backupcheckup, restic, rootless podman, vhs 2, ffmpeg, rsvg-convert, Chrome
# and the fonts JetBrains Mono and Inter.
set -euo pipefail
cd "$(dirname "$0")/.."
out=demo/out
rm -rf "$out" && mkdir -p "$out/frames"

DEMO_LAB=$(mktemp -d /tmp/demo.XXXXXX)
export DEMO_LAB
trap 'rm -rf "$DEMO_LAB"' EXIT
vhs demo/demo.tape
google-chrome --headless=new --disable-gpu --hide-scrollbars --window-size=1280,720 \
  --user-data-dir="$DEMO_LAB/chrome" --screenshot="$out/report.png" "file://$DEMO_LAB/result.html"
for card in intro outro; do rsvg-convert -w 1280 -h 720 "demo/$card.svg" -o "$out/$card.png"; done

fit="fps=25,scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:-1:-1:color=0x0d1117,setsar=1,format=yuv420p"
ffmpeg -v error -y \
  -loop 1 -t 4 -i "$out/intro.png" -i "$out/terminal.mp4" -loop 1 -t 7 -i "$out/report.png" -loop 1 -t 5 -i "$out/outro.png" \
  -filter_complex "[0:v]$fit,fade=out:st=3.6:d=0.4[a];[1:v]${fit}[b];[2:v]$fit,fade=in:d=0.4[c];[3:v]$fit,fade=in:d=0.4[d];[a][b][c][d]concat=n=4:v=1:a=0[v]" \
  -map "[v]" -c:v libx264 -crf 20 -preset slow -movflags +faststart "$out/backupcheckup-demo.mp4"
ffmpeg -v error -y -i "$out/backupcheckup-demo.mp4" \
  -vf "fps=8,scale=960:-1:flags=lanczos,split[x][y];[x]palettegen=max_colors=64[p];[y][p]paletteuse=dither=none:diff_mode=rectangle" \
  "$out/demo.gif"
ffmpeg -v error -y -i "$out/backupcheckup-demo.mp4" -vf "fps=1/4" "$out/frames/%02d.png"
ffprobe -v error -show_entries format=duration,size -of default=nw=1 "$out/backupcheckup-demo.mp4"
ls -l "$out"
