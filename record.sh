#!/usr/bin/env bash
set -Eeuo pipefail

# Ubuntu / PipeWire interview recorder. Screen + audio is the default.
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# APT installs GI bindings for Ubuntu's Python, not pyenv/Conda/venv interpreters.
PYTHON=/usr/bin/python3

usage() {
    cat <<'EOF'
Usage: ./record.sh [--audio-only] [OUTPUT_DIRECTORY]

Choose a screen/window in the desktop picker, then press Ctrl+C to finish.
Default output: ~/Desktop/interview_recordings/interview_<timestamp>_<id>/

Files: complete_interview.mkv (screen + mixed audio), interviewer.wav,
       my_voice.wav, complete_interview.wav
--audio-only keeps the original audio-only recording workflow.

Settings (environment variables):
  SYSTEM_SOURCE   PulseAudio monitor source (default: current output monitor)
  MIC_SOURCE      PulseAudio microphone source (default: current microphone)
  SAMPLE_RATE     Audio sample rate in Hz (default: 48000)
  MIC_GAIN        Microphone gain in the mix (default: 2.0)
  SYSTEM_GAIN     System audio gain in the mix (default: 1.0)
  FPS            Maximum screen frame rate, 1-60 (default: 30)

List audio devices: pactl list short sources
EOF
}

fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

AUDIO_ONLY=false
OUTPUT_BASE=""
while (($#)); do
    case "$1" in
        --audio-only) AUDIO_ONLY=true ;;
        -h|--help) usage; exit 0 ;;
        --) shift; (($# <= 1)) || fail 'Too many output directories.'
            if (($#)); then OUTPUT_BASE=$1; shift; fi
            break ;;
        -*) fail "Unknown option: $1 (see --help)" ;;
        *) [[ -z "$OUTPUT_BASE" ]] || fail 'Specify only one output directory.'
           OUTPUT_BASE=$1 ;;
    esac
    shift
done

SAMPLE_RATE=${SAMPLE_RATE:-48000}
MIC_GAIN=${MIC_GAIN:-2.0}
SYSTEM_GAIN=${SYSTEM_GAIN:-1.0}
FPS=${FPS:-30}
[[ "$SAMPLE_RATE" =~ ^[1-9][0-9]{3,5}$ ]] || fail 'SAMPLE_RATE must be an integer from 8000 to 192000.'
((SAMPLE_RATE >= 8000 && SAMPLE_RATE <= 192000)) || fail 'SAMPLE_RATE must be between 8000 and 192000.'
[[ "$FPS" =~ ^[1-9][0-9]?$ ]] && ((FPS <= 60)) || fail 'FPS must be an integer from 1 to 60.'
for gain in "$MIC_GAIN" "$SYSTEM_GAIN"; do
    [[ "$gain" =~ ^[0-9]+([.][0-9]+)?$ ]] || fail 'Audio gains must be non-negative numbers.'
done

for cmd in ffmpeg pactl; do
    command -v "$cmd" >/dev/null 2>&1 || fail "$cmd is not installed. Run: bash $SCRIPT_DIR/setup.sh"
done
if ! $AUDIO_ONLY; then
    [[ -x "$PYTHON" ]] || fail "System Python is not installed. Run: bash $SCRIPT_DIR/setup.sh"
    "$PYTHON" "$SCRIPT_DIR/screen_recorder.py" --check
fi

SOURCES=$(pactl list short sources) || fail 'Cannot connect to audio. Run this in your desktop session, without sudo.'
if [[ -z ${SYSTEM_SOURCE:-} ]]; then
    DEFAULT_SINK=$(pactl get-default-sink) || fail 'Cannot determine the default audio output.'
    SYSTEM_SOURCE="${DEFAULT_SINK}.monitor"
fi
if [[ -z ${MIC_SOURCE:-} ]]; then
    MIC_SOURCE=$(pactl get-default-source) || fail 'Cannot determine the default microphone.'
fi
# Compare the entire source name, not substrings of another device name.
for source in "$SYSTEM_SOURCE" "$MIC_SOURCE"; do
    awk -v wanted="$source" '$2 == wanted { found=1 } END { exit !found }' <<<"$SOURCES" ||
        fail "Audio source not found: $source. Run: pactl list short sources"
done
[[ "$MIC_SOURCE" != *.monitor ]] || fail 'The selected microphone is an output monitor. Set MIC_SOURCE to a microphone from pactl list short sources.'

OUTPUT_BASE=${OUTPUT_BASE:-$HOME/Desktop/interview_recordings}
OUTPUT_BASE="${OUTPUT_BASE/#\~/$HOME}"
mkdir -p -- "$OUTPUT_BASE"
OUTPUT_DIR=$(mktemp -d -- "$OUTPUT_BASE/interview_$(date +'%Y%m%d_%H%M%S')_XXXXXX")

printf '\nINTERVIEW RECORDER\n\nSystem audio: %s\nMicrophone:   %s\nSample rate: %s Hz\nMic gain: %sx | System gain: %sx\n\nOutput: %s\n\n' \
    "$SYSTEM_SOURCE" "$MIC_SOURCE" "$SAMPLE_RATE" "$MIC_GAIN" "$SYSTEM_GAIN" "$OUTPUT_DIR"

if ! $AUDIO_ONLY; then
    exec "$PYTHON" "$SCRIPT_DIR/screen_recorder.py" \
        --output-dir "$OUTPUT_DIR" --system-source "$SYSTEM_SOURCE" \
        --mic-source "$MIC_SOURCE" --sample-rate "$SAMPLE_RATE" \
        --mic-gain "$MIC_GAIN" --system-gain "$SYSTEM_GAIN" --fps "$FPS"
fi

LIMITER='alimiter=limit=0.95'
# Ubuntu 22.04's FFmpeg 4.4 does not expose latency compensation yet.
LIMITER_HELP=$(ffmpeg -hide_banner -h filter=alimiter 2>&1)
if awk '$1 == "latency" { found=1 } END { exit !found }' <<<"$LIMITER_HELP"; then
    LIMITER+=':latency=1'
fi
echo 'Audio-only recording starts in 3 seconds. Press Ctrl+C to stop.'
sleep 3
# A terminal interrupt reaches both Bash and FFmpeg. Let FFmpeg flush WAV headers
# and treat only an explicitly requested stop as success.
STOP_REQUESTED=false
FFMPEG_PID=""
stop_audio() {
    STOP_REQUESTED=true
    if [[ -n "$FFMPEG_PID" ]]; then kill -TERM "$FFMPEG_PID" 2>/dev/null || true; fi
}
trap stop_audio INT TERM
ffmpeg -hide_banner -nostdin -n \
    -thread_queue_size 2048 -f pulse -i "$SYSTEM_SOURCE" \
    -thread_queue_size 2048 -f pulse -i "$MIC_SOURCE" \
    -filter_complex \
    "[0:a]aresample=${SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo,volume=${SYSTEM_GAIN}[sys];
     [1:a]aresample=${SAMPLE_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo,volume=${MIC_GAIN}[mic];
     [sys][mic]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,${LIMITER}[mix]" \
    -map 0:a -c:a pcm_s16le -ar "$SAMPLE_RATE" -rf64 auto "$OUTPUT_DIR/interviewer.wav" \
    -map 1:a -c:a pcm_s16le -ar "$SAMPLE_RATE" -rf64 auto "$OUTPUT_DIR/my_voice.wav" \
    -map '[mix]' -c:a pcm_s16le -ar "$SAMPLE_RATE" -ac 2 -rf64 auto "$OUTPUT_DIR/complete_interview.wav" &
FFMPEG_PID=$!
EXIT_CODE=0
wait "$FFMPEG_PID" || EXIT_CODE=$?
if $STOP_REQUESTED; then
    # wait may have been interrupted by the Bash trap before FFmpeg exited.
    wait "$FFMPEG_PID" 2>/dev/null || EXIT_CODE=$?
fi
trap - INT TERM
if ((EXIT_CODE != 0)) && ! { $STOP_REQUESTED && ((EXIT_CODE == 255 || EXIT_CODE == 130 || EXIT_CODE == 143)); }; then
    fail "Recording failed (FFmpeg exit $EXIT_CODE). Any partial files are in $OUTPUT_DIR"
fi
printf '\nRecording finished.\nOutput: %s\n' "$OUTPUT_DIR"
