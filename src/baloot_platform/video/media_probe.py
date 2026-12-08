"""Shared stdlib-only media probe and validation boundary."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Literal, Mapping, overload


MEASUREMENT_MP4_MARKER = "balootx-layout-measurement-never-post"
FFMPEG_RUNTIME_PROFILE = "scripts/ffmpeg-runtime.json"
_FFMPEG_RUNTIME_PATH = Path(__file__).with_name("remotion") / FFMPEG_RUNTIME_PROFILE
_AUDIO_STREAM_FIELDS = "index,codec_name,sample_rate,channels,channel_layout"


def _ffmpeg_thread_count() -> str:
    profile = json.loads(_FFMPEG_RUNTIME_PATH.read_text(encoding="utf-8"))
    threads = profile.get("threads") if isinstance(profile, dict) else None
    if (
        type(threads) not in (int, float)
        or not 1 <= threads <= 2_147_483_647
        or threads % 1
    ):
        raise ValueError(f"{_FFMPEG_RUNTIME_PATH}: threads must be a positive 32-bit integer")
    return str(int(threads))


@overload
def run_media_command(
    command: list[str], *, stream: Literal[False] = False, **kwargs: Any,
) -> subprocess.CompletedProcess[Any]: ...


@overload
def run_media_command(
    command: list[str], *, stream: Literal[True], **kwargs: Any,
) -> subprocess.Popen[Any]: ...


def run_media_command(
    command: list[str],
    *,
    stream: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any] | subprocess.Popen[Any]:
    """Apply the media cap and long-path policy, optionally returning a streaming process."""
    arguments = list(command)
    if not arguments:
        raise ValueError("media command cannot be empty")
    executable = os.fspath(arguments[0])
    tool = Path(executable).stem.lower()
    if tool == "ffmpeg" and "-i" in arguments:
        threads = _ffmpeg_thread_count()
        # FFmpeg decoder options are per input; encoder options are per output.
        inputs = []
        for argument in arguments[1:-1]:
            if argument == "-i":
                inputs.extend(["-threads", threads])
            inputs.append(argument)
        arguments = [
            executable, "-filter_threads", threads, "-filter_complex_threads", threads,
            *inputs, "-threads", threads, arguments[-1],
        ]
    elif tool == "ffprobe" and "-count_frames" in arguments:
        arguments[1:1] = ["-threads", _ffmpeg_thread_count()]
    if os.name == "nt" and os.path.isabs(executable):
        if executable.startswith("\\\\?\\"):
            extended = executable
        elif executable.startswith("\\\\"):
            extended = f"\\\\?\\UNC\\{executable[2:]}"
        else:
            extended = f"\\\\?\\{executable}"
        arguments[0] = Path(executable).name
        kwargs["executable"] = extended
    if stream:
        return subprocess.Popen(arguments, **kwargs)
    return subprocess.run(arguments, **kwargs)


def audio_stream_identity(stream: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "index": stream.get("index"),
        "codec": stream.get("codec_name"),
        "sampleRate": int(stream.get("sample_rate") or 0),
        "channels": int(stream.get("channels") or 0),
        "channelLayout": stream.get("channel_layout"),
    }


def _read_probe(path: Path, *, ffprobe: Path, options: list[str]) -> dict[str, Any]:
    process = run_media_command(
        [
            str(ffprobe),
            "-v",
            "error",
            *options,
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if process.stderr.strip():
        raise ValueError("ffprobe reported errors reading governed media")
    raw = json.loads(process.stdout)
    if not isinstance(raw, dict):
        raise ValueError("ffprobe did not return governed media fields")
    if raw.get("format", {}).get("tags", {}).get("comment") == MEASUREMENT_MP4_MARKER:
        raise ValueError("layout measurement MP4 is permanently NEVER_POST")
    return raw


def probe_media(path: Path, *, ffprobe: Path) -> dict[str, Any]:
    raw = _read_probe(path, ffprobe=ffprobe, options=[
        "-count_frames", "-show_entries",
        f"stream={_AUDIO_STREAM_FIELDS},codec_type,width,height,r_frame_rate,pix_fmt,"
        "color_space,color_primaries,color_transfer,nb_read_frames:format=duration:format_tags=comment",
    ])
    video = next(
        (item for item in raw.get("streams", ()) if item.get("codec_type") == "video"),
        None,
    )
    audio = next(
        (item for item in raw.get("streams", ()) if item.get("codec_type") == "audio"),
        None,
    )
    if video is None:
        raise ValueError("rendered media has no video stream")
    return {
        "durationSeconds": float(raw["format"]["duration"]),
        "video": {
            "codec": video.get("codec_name"),
            "width": int(video.get("width", 0)),
            "height": int(video.get("height", 0)),
            "frameRate": video.get("r_frame_rate"),
            "pixelFormat": video.get("pix_fmt"),
            "colorSpace": video.get("color_space"),
            "colorPrimaries": video.get("color_primaries"),
            "colorTransfer": video.get("color_transfer"),
            "decodedFrames": int(video.get("nb_read_frames") or 0),
        },
        "audio": audio_stream_identity(audio) if audio is not None else None,
    }


def _first_audio_stream(path: Path, *, ffprobe: Path, count_packets: bool) -> dict[str, Any]:
    fields = _AUDIO_STREAM_FIELDS
    options = ["-select_streams", "a:0"]
    if count_packets:
        options.append("-count_packets")
        fields += ",nb_frames,nb_read_packets,duration_ts,time_base"
    options.extend(("-show_entries", f"stream={fields}:format_tags=comment"))
    raw = _read_probe(path, ffprobe=ffprobe, options=options)
    streams = raw.get("streams", [])
    if len(streams) != 1:
        raise ValueError("encoded loudness requires a first audio stream")
    return streams[0]


def probe_first_audio_stream(path: Path, *, ffprobe: Path) -> dict[str, Any]:
    return audio_stream_identity(_first_audio_stream(path, ffprobe=ffprobe, count_packets=False))


def probe_first_audio_packets(path: Path, *, ffprobe: Path) -> tuple[dict[str, Any], int, int]:
    stream = _first_audio_stream(path, ffprobe=ffprobe, count_packets=True)
    audio = audio_stream_identity(stream)
    try:
        packets = int(stream["nb_frames"])
        packets_read = int(stream["nb_read_packets"])
        duration = stream["duration_ts"]
    except (KeyError, TypeError, ValueError):
        raise ValueError("encoded loudness requires complete audio packet and duration evidence") from None
    # Ordinary MP4 sample tables account for every AAC packet, including priming.
    if (
        packets < 1
        or packets_read != packets
        or type(duration) is not int
        or duration <= 0
        or stream.get("time_base") != f"1/{audio['sampleRate']}"
    ):
        raise ValueError("encoded loudness requires complete audio packet and duration evidence")
    return audio, packets, duration


def validate_media_probe(
    probe: Mapping[str, Any],
    *,
    width: int,
    height: int,
    fps: int,
    minimum_frames: int,
    audio_rate: int,
    expected_frames: int | None = None,
) -> None:
    video = probe["video"]
    audio = probe["audio"]
    if not (
        video["codec"] == "h264"
        and (video["width"], video["height"]) == (width, height)
        and video["frameRate"] == f"{fps}/1"
        and video["pixelFormat"] == "yuv420p"
        and video["colorSpace"] == "bt709"
        and video["colorPrimaries"] == "bt709"
        and video["colorTransfer"] == "bt709"
        and int(video["decodedFrames"]) >= minimum_frames
        and audio is not None
        and audio["codec"] == "aac"
        and audio["sampleRate"] == audio_rate
        and audio["channels"] == 2
    ):
        raise ValueError(f"governed media profile validation failed: {probe}")
    if expected_frames is not None and int(video["decodedFrames"]) != expected_frames:
        raise ValueError("decoded frame count does not match the governed timeline")
