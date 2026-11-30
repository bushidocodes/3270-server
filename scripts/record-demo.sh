#!/usr/bin/env bash
# Record the DEMO gallery to an MP4 that can be posted on X.
#
# Starts this repo's TN3270 server and a real x3270 (model 5, so the
# 27x132 alternate canvas is on screen) under Xvfb, drives every intro and the
# finale, and captures the desktop with ffmpeg. A title card opens the
# file and a card with the repository URL closes it.
#
#   scripts/record-demo.sh [output.mp4]
#
# Requires Xvfb, x3270, ffmpeg, and ffprobe. xdotool and xsetroot are
# used when they are installed (to center the window and paint the
# desktop). CI does not run this script. The MP4 is not part of the repo.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-"$ROOT/demo-gallery.mp4"}
OUT=$(python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$OUT")

need() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "record-demo: missing '$1' (install it and re-run)" >&2
    exit 1
  }
}
need python3
need Xvfb
need x3270
need ffmpeg
need ffprobe

WORKDIR=$(mktemp -d)
XVFB_PID=""
SERVER_PID=""
X3270_PID=""
FFMPEG_PID=""
DISPLAY_NUM=""

cleanup() {
  local status=$?
  if [[ -n "$FFMPEG_PID" ]] && kill -0 "$FFMPEG_PID" 2>/dev/null; then
    kill -INT "$FFMPEG_PID" 2>/dev/null || true
    wait "$FFMPEG_PID" 2>/dev/null || true
  fi
  if [[ -n "$X3270_PID" ]] && kill -0 "$X3270_PID" 2>/dev/null; then
    kill "$X3270_PID" 2>/dev/null || true
  fi
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
  fi
  if [[ -n "$XVFB_PID" ]] && kill -0 "$XVFB_PID" 2>/dev/null; then
    kill "$XVFB_PID" 2>/dev/null || true
  fi
  rm -rf "$WORKDIR"
  exit "$status"
}
trap cleanup EXIT

DISPLAY_NUM=99
while [[ -e "/tmp/.X${DISPLAY_NUM}-lock" ]]; do
  DISPLAY_NUM=$((DISPLAY_NUM + 1))
done
export DISPLAY=":${DISPLAY_NUM}"

Xvfb "$DISPLAY" -screen 0 1920x1080x24 -ac +extension RANDR >/dev/null 2>&1 &
XVFB_PID=$!
sleep 0.4
if ! kill -0 "$XVFB_PID" 2>/dev/null; then
  echo "record-demo: Xvfb failed to start" >&2
  exit 1
fi

if command -v xsetroot >/dev/null 2>&1; then
  xsetroot -solid "#07070d" || true
fi

PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
SCRIPT_PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')

python3 "$ROOT/server.py" --host 127.0.0.1 --port "$PORT" >"$WORKDIR/server.log" 2>&1 &
SERVER_PID=$!
sleep 0.3
if ! kill -0 "$SERVER_PID" 2>/dev/null; then
  echo "record-demo: server failed to start" >&2
  cat "$WORKDIR/server.log" >&2 || true
  exit 1
fi

# Model 5 is the 27x132 alternate canvas. 3270gt24 is a large cell that
# still fits that window inside a 1920x1080 grab (a model-4 window at this
# size is taller than the frame). x3270 4.1 has no background-colour
# toggle; a newer build can be given -set qrBgColor and the gallery fills
# instead of reversing.
x3270 \
  -model 3279-5-E \
  -once \
  -scriptport "127.0.0.1:${SCRIPT_PORT}" \
  -efont 3270gt24 \
  "127.0.0.1:${PORT}" >"$WORKDIR/x3270.log" 2>&1 &
X3270_PID=$!

# Center the emulator window. xdotool also sees x3270's pop-ups, which are
# small, so keep the largest window that belongs to this session.
sleep 0.6
if command -v xdotool >/dev/null 2>&1; then
  WID=""
  for _ in $(seq 1 40); do
    BEST=""
    BEST_AREA=0
    BEST_W=0
    BEST_H=0
    for id in $(xdotool search --name "x3270-5" 2>/dev/null || true); do
      eval "$(xdotool getwindowgeometry --shell "$id")"
      area=$((WIDTH * HEIGHT))
      if (( area > BEST_AREA )); then
        BEST=$id
        BEST_AREA=$area
        BEST_W=$WIDTH
        BEST_H=$HEIGHT
      fi
    done
    if [[ -n "$BEST" && "$BEST_W" -ge 600 ]]; then
      xdotool windowmove "$BEST" \
        $(( (1920 - BEST_W) / 2 )) $(( (1080 - BEST_H) / 2 )) || true
      WID=$BEST
      break
    fi
    sleep 0.1
  done
  if [[ -z "$WID" ]]; then
    echo "record-demo: x3270 window did not appear" >&2
    cat "$WORKDIR/x3270.log" >&2 || true
    exit 1
  fi
fi

FONT=""
for candidate in \
  /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf \
  /usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf \
  /usr/share/fonts/truetype/freefont/FreeSansBold.ttf
do
  if [[ -f "$candidate" ]]; then
    FONT=$candidate
    break
  fi
done
if [[ -z "$FONT" ]]; then
  echo "record-demo: no TTF font found for the title cards" >&2
  exit 1
fi

card() {
  # textfile keeps a colon in the repository URL from splitting the filter.
  local dest=$1 title=$2 subtitle=$3 seconds=$4
  printf '%s' "$title" >"$WORKDIR/card-title.txt"
  printf '%s' "$subtitle" >"$WORKDIR/card-sub.txt"
  ffmpeg -y -loglevel error \
    -f lavfi -i "color=c=0x07070d:s=1920x1080:d=${seconds}:r=30" \
    -vf "drawtext=fontfile=${FONT}:textfile=${WORKDIR}/card-title.txt:fontsize=78:fontcolor=white:x=(w-text_w)/2:y=(h/2)-90,\
drawtext=fontfile=${FONT}:textfile=${WORKDIR}/card-sub.txt:fontsize=34:fontcolor=0x7fd0ff:x=(w-text_w)/2:y=(h/2)+20" \
    -c:v libx264 -pix_fmt yuv420p -r 30 -preset medium -crf 20 -movflags +faststart \
    "$dest"
}

card "$WORKDIR/title.mp4" "3270 DEMOSCENE" "copper   plasma   starfield   fire" 4
card "$WORKDIR/end.mp4" "GREETINGS FROM THE 3270" "https://github.com/bushidocodes/3270-server" 5

ffmpeg -y -loglevel error \
  -f x11grab -video_size 1920x1080 -framerate 30 -draw_mouse 0 -i "$DISPLAY" \
  -c:v libx264 -pix_fmt yuv420p -r 30 -preset medium -crf 20 -movflags +faststart \
  "$WORKDIR/capture.mp4" &
FFMPEG_PID=$!
sleep 0.4

python3 - "$SCRIPT_PORT" <<'PY'
import socket
import sys
import time

port = int(sys.argv[1])
sock = None
last = None
for _ in range(50):
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=2)
        break
    except OSError as exc:
        last = exc
        time.sleep(0.1)
if sock is None:
    sys.exit(f"record-demo: x3270 script port never opened ({last})")

buf = b""

def call(action, timeout):
    global buf
    sock.settimeout(timeout)
    sock.sendall((action + "\n").encode())
    data = []
    deadline = time.monotonic() + timeout
    while True:
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            text = line.decode("utf-8", "replace").strip()
            if text == "ok":
                print(action, flush=True)
                return
            if text == "error" or text.startswith("error "):
                detail = " | ".join(data)
                sys.exit(f"record-demo: '{action}' failed ({text}) {detail}")
            if text:
                data.append(text)
        if time.monotonic() > deadline:
            sys.exit(f"record-demo: '{action}' timed out")
        try:
            chunk = sock.recv(8192)
        except socket.timeout:
            sys.exit(f"record-demo: '{action}' timed out")
        if not chunk:
            sys.exit(f"record-demo: script connection closed during '{action}'")
        buf += chunk

def pause(seconds):
    call(f"Wait({seconds},Seconds)", seconds + 5)

call("Wait(20,InputField)", 25)
call("String(IBMUSER)", 10)
call("Tab()", 10)
call("String(SYS1)", 10)
call("Enter()", 10)
call("Wait(15,InputField)", 20)
pause(1.0)
call("String(DEMO)", 10)
call("Enter()", 10)
call("Wait(10,InputField)", 15)
pause(2.0)
for option in ("1", "2", "3", "4", "5", "6", "7"):
    call(f"String({option})", 10)
    # aidWait holds Enter until the keyboard unlocks, so this has to outlast
    # the longest intro (the finale, about 11s at 10 fps) with room to spare.
    call("Enter()", 45)
    call("Wait(30,Unlock)", 40)
    pause(1.4)
    call("PF(3)", 10)
    call("Wait(10,InputField)", 15)
    pause(0.7)
call("PF(3)", 10)
call("Wait(10,InputField)", 15)
pause(1.2)
call("Quit()", 10)
sock.close()
PY

# Let the last frame sit in the grab for a moment, then close the file.
sleep 0.6
kill -INT "$FFMPEG_PID" 2>/dev/null || true
wait "$FFMPEG_PID" || true
FFMPEG_PID=""

if [[ ! -s "$WORKDIR/capture.mp4" ]]; then
  echo "record-demo: ffmpeg captured nothing" >&2
  cat "$WORKDIR/x3270.log" >&2 || true
  exit 1
fi

{
  printf "file '%s'\n" "$WORKDIR/title.mp4"
  printf "file '%s'\n" "$WORKDIR/capture.mp4"
  printf "file '%s'\n" "$WORKDIR/end.mp4"
} >"$WORKDIR/list.txt"

mkdir -p "$(dirname "$OUT")"
ffmpeg -y -loglevel error -f concat -safe 0 -i "$WORKDIR/list.txt" \
  -c:v libx264 -pix_fmt yuv420p -r 30 -preset medium -crf 20 -movflags +faststart \
  "$OUT"

python3 - "$OUT" <<'PY'
import json
import subprocess
import sys

path = sys.argv[1]
probe = subprocess.run(
    ["ffprobe", "-v", "error", "-print_format", "json", "-show_format",
     "-show_streams", path],
    check=True, capture_output=True, text=True)
info = json.loads(probe.stdout)
video = next(s for s in info["streams"] if s.get("codec_type") == "video")
width, height = int(video["width"]), int(video["height"])
rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
num, den = (int(p) for p in rate.split("/"))
fps = num / den if den else 0
duration = float(info["format"]["duration"])
size = int(info["format"]["size"])
problems = []
if video.get("codec_name") != "h264":
    problems.append(f"codec {video.get('codec_name')}")
if video.get("pix_fmt") != "yuv420p":
    problems.append(f"pix_fmt {video.get('pix_fmt')}")
if abs(fps - 30) > 0.1:
    problems.append(f"fps {fps:.3f}")
if (width, height) not in ((1920, 1080), (1280, 720)):
    problems.append(f"size {width}x{height}")
if duration >= 140:
    problems.append(f"duration {duration:.1f}s is over 2:20")
if size >= 512 * 1024 * 1024:
    problems.append(f"file is {size} bytes")
print(f"{path}: {width}x{height} {video.get('codec_name')} {video.get('pix_fmt')} "
      f"{fps:.2f}fps {duration:.1f}s {size/1e6:.1f}MB")
if problems:
    sys.exit("record-demo: " + "; ".join(problems))
PY
