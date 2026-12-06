"""Bounded diagnostics for rejected synthetic nightly AAC encodes."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from baloot_platform.audit.models import content_hash

from .media_validation import (
    _AAC_SAMPLE_RATE,
    _PEAK_SAMPLE_RATE,
    EncodedLoudnessError,
    MP4Snapshot,
    run_media_command,
)

_DIAGNOSTIC_SECONDS = 3
_PACKET_LIMIT = 8192
_PACKET_EDGE = 3
_PCM_BYTE_LIMIT = 32 * 1024 * 1024


def _run(arguments: list[str], deadline: float) -> bytes | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        return run_media_command(
            arguments,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=remaining,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        ).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _version(tool: Path, name: str, deadline: float) -> str | None:
    output = _run([str(tool), "-version"], deadline)
    match = re.match(
        rb"%s version ([A-Za-z0-9.+~_-]{1,64})(?=\s)" % name.encode("ascii"),
        output or b"",
    )
    return match[1].decode("ascii") if match else None


def _integer(value: Any) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,19}", value):
        value = int(value)
    return value if type(value) is int and -(2**63) <= value < 2**63 else None


def _token(value: Any, pattern: str) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _packet_probe(
    path: Path, ffprobe: Path, deadline: float, *, ignore_edits: bool = False
) -> dict:
    output = _run(
        [
            str(ffprobe),
            "-v",
            "error",
            "-select_streams",
            "a:0",
            *(["-ignore_editlist", "1"] if ignore_edits else ["-count_packets"]),
            "-read_intervals",
            f"%+#{1 if ignore_edits else _PACKET_LIMIT + 1}",
            "-show_entries",
            (
                "stream=index,id,codec_name,sample_rate,channels,channel_layout,nb_frames,nb_read_packets,"
                "duration_ts,time_base,start_pts,initial_padding,trailing_padding:"
                "packet=pts,duration:packet_side_data=side_data_type,skip_samples,discard_padding"
            ),
            "-of",
            "json",
            str(path),
        ],
        deadline,
    )
    try:
        return json.loads(output) if output else {}
    except (ValueError, RecursionError):
        return {}


def _packet(raw: dict) -> dict:
    side_data = next(
        (
            item
            for item in raw.get("side_data_list", ())
            if item.get("side_data_type") == "Skip Samples"
        ),
        {},
    )
    return {
        "pts": _integer(raw.get("pts")),
        "duration": _integer(raw.get("duration")),
        "skipSamples": _integer(side_data.get("skip_samples")),
        "discardPadding": _integer(side_data.get("discard_padding")),
    }


def _native_pcm_count(path: Path, ffmpeg: Path, deadline: float) -> int | None:
    output = _run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-nostdin",
            "-nostats",
            "-loglevel",
            "error",
            "-xerror",
            "-err_detect",
            "explode",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-c:a",
            "pcm_s16le",
            "-fs",
            str(_PCM_BYTE_LIMIT),
            "-f",
            "s16le",
            "pipe:1",
        ],
        deadline,
    )
    # The probe has already identified native 48 kHz stereo. PCM16 has four bytes per sample pair.
    return (
        len(output) // 4
        if output is not None and len(output) < _PCM_BYTE_LIMIT and len(output) % 4 == 0
        else None
    )


def _rejection_fields(
    error: EncodedLoudnessError,
    *,
    video: MP4Snapshot | None = None,
    bundle_sha256: str,
    timeline_samples: int | None = None,
    stage: str | None = None,
    attempt: int | None = None,
    kind: str | None = None,
    measured: dict | None = None,
) -> dict[str, Any]:
    counted, duration = error.meter_packets or (None, None)
    raw_samples = error.meter_samples_192k
    digest, size = (
        (video.sha256, video.size) if video is not None
        else (error.snapshot_identity or (None, None))
    )
    if video is not None and measured is not None and measured.get("videoSha256") == video.sha256:
        counted = _integer(measured.get("audioPackets"))
        decoded = _integer(measured.get("decodedSamplesPerChannel"))
        if decoded is not None:
            raw_samples = decoded * (_PEAK_SAMPLE_RATE // _AAC_SAMPLE_RATE)
    raw_samples = _integer(raw_samples)
    samples, remainder = (
        divmod(raw_samples, _PEAK_SAMPLE_RATE // _AAC_SAMPLE_RATE)
        if raw_samples is not None
        else (None, None)
    )
    return {
        "schemaVersion": 1,
        "reason": error.code,
        "stage": stage,
        "correctionAttempt": attempt,
        "correctionKind": kind,
        "bundleSha256": bundle_sha256,
        "videoSha256": digest,
        "videoBytes": size,
        "ffmpegVersion": None,
        "ffprobeVersion": None,
        "audioStream": None,
        "packetsCounted": counted,
        "packetsDeclared": None,
        "packetsScanned": None,
        "packetScanComplete": None,
        "firstPackets": None,
        "lastPackets": None,
        "packetsWithSkipOrDiscard": None,
        "skipSamplesTotal": None,
        "discardPaddingTotal": None,
        "startPts": None,
        "durationTs": None,
        "timeBase": None,
        "initialPadding": None,
        "trailingPadding": None,
        "withoutEditList": None,
        "meterSamples192k": raw_samples,
        "meterSamples48k": samples,
        "meterRemainder192k": remainder,
        "packetDurationSamples48k": duration,
        "meterDeltaFromPacketDuration48k": (
            samples - duration if samples is not None and duration is not None else None
        ),
        "timelineSamples48k": timeline_samples,
        "nativePcmSamples48k": None,
        "nativePcmDeltaFromTimeline48k": None,
    }


def retain_meter_refusal(error: EncodedLoudnessError, *, bundle_sha256: str) -> dict[str, Any]:
    """Keep the observed meter values even if the search alarm preempts collection."""
    if error.diagnostic is None:
        receipt = _rejection_fields(error, bundle_sha256=bundle_sha256)
        error.diagnostic = {**receipt, "evidenceSha256": content_hash(receipt)}
    return error.diagnostic


def record_encoded_audio_rejection(
    video: MP4Snapshot | None,
    error: EncodedLoudnessError,
    *,
    ffmpeg: Path,
    ffprobe: Path,
    bundle_sha256: str,
    total_frames: int,
    fps: int,
    stage: str,
    attempt: int | None = None,
    kind: str | None = None,
    measured: dict | None = None,
) -> None:
    """Attach only selected scalars from disposable media before its snapshot is removed."""
    timeline_samples = round(total_frames * _AAC_SAMPLE_RATE / fps)
    receipt = _rejection_fields(
        error, video=video, bundle_sha256=bundle_sha256, timeline_samples=timeline_samples,
        stage=stage, attempt=attempt, kind=kind, measured=measured,
    )
    try:
        if video is None:
            return
        deadline = time.monotonic() + _DIAGNOSTIC_SECONDS
        receipt["ffmpegVersion"] = _version(ffmpeg, "ffmpeg", deadline)
        receipt["ffprobeVersion"] = _version(ffprobe, "ffprobe", deadline)
        probe = _packet_probe(video.path, ffprobe, deadline)
        stream = next(iter(probe.get("streams", ())), None)
        if stream is not None:
            audio = {
                "index": _integer(stream.get("index")),
                "id": _token(stream.get("id"), r"0x[0-9a-fA-F]{1,16}"),
                "codec": _token(stream.get("codec_name"), r"[a-z0-9_]{1,32}"),
                "sampleRate": _integer(stream.get("sample_rate")),
                "channels": _integer(stream.get("channels")),
                "channelLayout": _token(
                    stream.get("channel_layout"), r"[a-zA-Z0-9_.()+-]{1,32}"
                ),
            }
            packets = [_packet(packet) for packet in probe.get("packets", ())]
            declared = _integer(stream.get("nb_frames"))
            observed = _integer(stream.get("nb_read_packets"))
            complete = (
                declared is not None and 0 < declared <= _PACKET_LIMIT
                and declared == observed == len(packets)
            )
            receipt.update(
                audioStream=audio,
                packetsDeclared=declared,
                packetsCounted=receipt["packetsCounted"] if receipt["packetsCounted"] is not None else observed,
                packetsScanned=len(packets),
                packetScanComplete=complete,
                firstPackets=packets[:_PACKET_EDGE],
                lastPackets=packets[-_PACKET_EDGE:] if complete else None,
                packetsWithSkipOrDiscard=sum(
                    packet["skipSamples"] is not None
                    or packet["discardPadding"] is not None
                    for packet in packets
                )
                if complete
                else None,
                startPts=_integer(stream.get("start_pts")),
                durationTs=_integer(stream.get("duration_ts")),
                timeBase=_token(stream.get("time_base"), r"[0-9]{1,10}/[0-9]{1,10}"),
                initialPadding=_integer(stream.get("initial_padding")),
                trailingPadding=_integer(stream.get("trailing_padding")),
            )
            if complete:
                for field, total in (
                    ("skipSamples", "skipSamplesTotal"),
                    ("discardPadding", "discardPaddingTotal"),
                ):
                    amounts = [
                        packet[field] for packet in packets if packet[field] is not None
                    ]
                    receipt[total] = sum(amounts) if amounts else None
            if (
                receipt["packetDurationSamples48k"] is None
                and complete
                and audio["sampleRate"] == _AAC_SAMPLE_RATE
                and receipt["timeBase"] == f"1/{_AAC_SAMPLE_RATE}"
                and (receipt["durationTs"] or 0) > 0
            ):
                receipt["packetDurationSamples48k"] = receipt["durationTs"]
            if (audio["codec"], audio["sampleRate"], audio["channels"]) == (
                "aac",
                _AAC_SAMPLE_RATE,
                2,
            ):
                pcm_samples = _native_pcm_count(video.path, ffmpeg, deadline)
                receipt["nativePcmSamples48k"] = pcm_samples
                if pcm_samples is not None:
                    receipt["nativePcmDeltaFromTimeline48k"] = (
                        pcm_samples - timeline_samples
                    )
            no_edits = _packet_probe(video.path, ffprobe, deadline, ignore_edits=True)
            unedited = next(iter(no_edits.get("streams", ())), None)
            if unedited is not None:
                receipt["withoutEditList"] = {
                    "startPts": _integer(unedited.get("start_pts")),
                    "durationTs": _integer(unedited.get("duration_ts")),
                    "firstPacket": next(
                        (_packet(packet) for packet in no_edits.get("packets", ())),
                        None,
                    ),
                }
    except (
        AttributeError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ):
        # A failed diagnostic must leave the original meter refusal in force.
        pass
    finally:
        samples = receipt["meterSamples48k"]
        duration = receipt["packetDurationSamples48k"]
        if samples is not None and duration is not None:
            receipt["meterDeltaFromPacketDuration48k"] = samples - duration
        error.diagnostic = {**receipt, "evidenceSha256": content_hash(receipt)}
