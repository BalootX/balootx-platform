"""Single governed media-probe authority for rendered BalootX video."""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from PIL import Image, ImageChops, ImageStat

from baloot_platform.audit.models import content_hash
from baloot_platform.video.media_probe import (
    FFMPEG_RUNTIME_PROFILE,
    probe_first_audio_packets,
    probe_first_audio_stream,
    probe_media as probe_media,
    run_media_command as run_media_command,
    validate_media_probe as validate_media_probe,
)


REMOTION_RENDERER_VERSION = "21.10.8"
APPROVED_LAYOUT_TABLE = "scripts/approved-layout-adjacencies.json"
APPROVED_LAYOUT_PIN = "scripts/approved-layout-pin.json"
_APPROVED_LAYOUT_PIN_PATH = Path(__file__).with_name("remotion") / APPROVED_LAYOUT_PIN
_RENDERER_SOURCE_PREFIX = Path("src/baloot_platform")
_RENDERER_FINGERPRINTS = Path(__file__).with_name("renderer-fingerprints")
RELEASE_TARGET_LUFS = -19.4
MAXIMUM_LOUDNESS_DEVIATION_LUFS = 1.5
MAXIMUM_TRUE_PEAK_DBTP = -1.5
ENCODED_LOUDNESS_METHOD = "ebu-r128-192k-astats-v1"
_AAC_SAMPLE_RATE = 48_000
_PEAK_SAMPLE_RATE = 192_000
MINIMUM_SOURCE_COMPARISON_PSNR_DB = 28.0
MAXIMUM_SOURCE_COMPARISON_MAE = 6.0


@dataclass(frozen=True)
class HistoricalRendererSource:
    source_commit: str
    source_sha256: str
    shared_files: Mapping[str, str]
    retained_files: Mapping[str, str]


class EncodedLoudnessError(ValueError):
    """A safe reason to include in a candidate receipt or operational log."""

    def __init__(self, code: str, message: str, *, meter_samples_192k: int | None = None) -> None:
        self.code = code
        self.meter_samples_192k = meter_samples_192k
        self.meter_packets: tuple[int, int] | None = None
        self.snapshot_identity: tuple[str, int] | None = None
        self.diagnostic: dict[str, Any] | None = None
        super().__init__(message)


def approved_layout_table_sha256() -> str:
    path = _APPROVED_LAYOUT_PIN_PATH
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"{path}: restore UTF-8 JSON with schemaVersion 1 and the approved tableSha256"
        ) from exc
    version = config.get("schemaVersion") if isinstance(config, dict) else None
    if type(version) not in (int, float) or version != 1:
        raise ValueError(f"{path}: schemaVersion must be 1")
    pin = config.get("tableSha256")
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ValueError(
            f"{path}: tableSha256 must be the approved 64-character lowercase SHA-256"
        )
    return pin


def _renderer_package_root(root: Path | None) -> Path:
    if root is None:
        return Path(__file__).resolve().parents[1]
    return root / _RENDERER_SOURCE_PREFIX


def _renderer_source_files(package_root: Path) -> tuple[Path, ...]:
    video = package_root / "video"
    package = video / "remotion"
    values = [
        package_root / "filesystem.py",
        video / "media_validation.py",
        video / "media_probe.py",
        video / "encoded_audio_diagnostics.py",
        video / "audio_postprocess.py",
        video / "remotion_renderer.py",
        video / "render_bundle.py",
        package / "package.json",
        package / "package-lock.json",
        package / "tsconfig.json",
        package / APPROVED_LAYOUT_TABLE,
        package / APPROVED_LAYOUT_PIN,
        package / FFMPEG_RUNTIME_PROFILE,
    ]
    values.extend(sorted((package / "scripts").glob("*.mjs")))
    values.extend(sorted((package / "src").glob("*.mjs")))
    values.extend(sorted((package / "src").glob("*.ts")))
    values.extend(sorted((package / "src").glob("*.tsx")))
    values.extend(sorted((package / "src").glob("*.css")))
    missing = [path for path in values if not path.is_file()]
    if missing:
        raise RuntimeError(f"renderer source is incomplete: {missing}")
    return tuple(sorted(set(values), key=lambda item: item.as_posix()))


def renderer_source_files(root: Path | None = None) -> tuple[Path, ...]:
    return _renderer_source_files(_renderer_package_root(root))


def _renderer_source_sha256(sources: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    for path, payload in sorted(sources.items()):
        # Keep repository-relative labels in the v1 fingerprint after installation.
        relative = (_RENDERER_SOURCE_PREFIX / path).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


def renderer_source_sha256(root: Path | None = None) -> str:
    package_root = _renderer_package_root(root)
    sources = {
        path.relative_to(package_root).as_posix(): path.read_bytes()
        for path in _renderer_source_files(package_root)
    }
    return _renderer_source_sha256(sources)


def _unique_source_entries(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    entries = dict(pairs)
    if len(entries) != len(pairs):
        raise ValueError("duplicate historical renderer source path")
    return entries


def read_historical_renderer_sources(
    version: str, pin: HistoricalRendererSource, *, root: Path | None = None,
) -> dict[str, bytes]:
    path = _RENDERER_FINGERPRINTS / f"{version}.json"
    archived = json.loads(path.read_bytes(), object_pairs_hook=_unique_source_entries)
    if (
        not isinstance(archived, dict)
        or archived.keys() != pin.retained_files.keys()
        or any(not isinstance(payload, str) for payload in archived.values())
    ):
        raise ValueError("invalid historical renderer source inventory")
    package_root = _renderer_package_root(root)
    sources = {name: (package_root / name).read_bytes() for name in pin.shared_files}
    sources.update({name: payload.encode("utf-8") for name, payload in archived.items()})
    for name, expected in {**pin.shared_files, **pin.retained_files}.items():
        if hashlib.sha256(sources[name]).hexdigest() != expected:
            raise ValueError(f"historical renderer source SHA-256 mismatch: {name}")
    return sources


def validate_renderer_identity(
    renderer: Mapping[str, Any], *, root: Path | None = None,
    historical_pins: Mapping[str, HistoricalRendererSource] | None = None,
) -> None:
    identity = dict(renderer)
    version = identity.get("version")
    if historical_pins is not None:
        expected_archives = {f"{revision}.json" for revision in historical_pins}
        if {path.name for path in _RENDERER_FINGERPRINTS.iterdir()} != expected_archives:
            raise ValueError("packaged historical renderer revisions do not match the shadow policy")
    if version == REMOTION_RENDERER_VERSION:
        source_sha256 = renderer_source_sha256(root)
    elif historical_pins is not None and isinstance(version, str) and version in historical_pins:
        pin = historical_pins[version]
        sources = read_historical_renderer_sources(version, pin, root=root)
        source_sha256 = _renderer_source_sha256(sources)
        if source_sha256 != pin.source_sha256:
            raise ValueError("historical renderer source does not match its pinned fingerprint")
    else:
        raise ValueError("render bundle does not pin the current renderer source")
    expected = {
        "plugin": "remotion_professional",
        "contractVersion": 1,
        "version": version,
        "sourceSha256": source_sha256,
    }
    if identity != expected:
        raise ValueError("render bundle does not pin the current renderer source")


def media_tool(root: Path, name: str, *, system_only: bool = False) -> Path:
    system = shutil.which(name)
    if system:
        return Path(system).resolve()
    if system_only:
        raise RuntimeError(f"provision the full {name} executable on PATH for governed media validation")
    candidates = sorted(
        (root / "src/baloot_platform/video/remotion/node_modules/@remotion").glob(
            f"compositor-*/{name}*"
        )
    )
    executables = [path.resolve() for path in candidates if path.is_file()]
    if not executables:
        raise RuntimeError(f"{name} is required for governed media validation")
    return executables[0]


def probe_loudness(
    path: Path,
    *,
    ffmpeg: Path,
    target_lufs: float = RELEASE_TARGET_LUFS,
    true_peak_dbtp: float = MAXIMUM_TRUE_PEAK_DBTP,
    stream_index: int | None = None,
) -> dict[str, float]:
    """Return loudnorm diagnostics for PCM normalization or a selected stream comparison."""
    audio_map = [] if stream_index is None else ["-map", f"0:{stream_index}"]
    process = run_media_command(
        [
            str(ffmpeg),
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            *audio_map,
            "-vn",
            "-af",
            f"loudnorm=I={target_lufs}:TP={true_peak_dbtp}:LRA=11:print_format=json",
            "-f",
            "wav",
            "-y",
            os.devnull,
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    matches = re.findall(r"\{\s*\"input_i\"[\s\S]*?\}", process.stderr)
    if not matches:
        raise ValueError("FFmpeg loudness analysis did not return measured evidence")
    raw = json.loads(matches[-1])
    return {
        "integratedLufs": float(raw["input_i"]),
        "truePeakDbtp": float(raw["input_tp"]),
        "loudnessRangeLu": float(raw["input_lra"]),
        "thresholdLufs": float(raw["input_thresh"]),
        "targetLufs": float(target_lufs),
        "targetOffset": float(raw["target_offset"]),
    }


def _media_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class MP4Snapshot:
    path: Path
    sha256: str
    size: int


def file_version(info: os.stat_result) -> tuple[int, ...]:
    """Identify the file and its observed revision without reading its contents."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def stable_mp4(path: Path) -> Iterator[MP4Snapshot]:
    """Give path-based media tools an owned copy and reject changes to the input."""
    changed = "encoded loudness input MP4 changed during verification"
    with tempfile.TemporaryDirectory(prefix="balootx-mp4-") as temporary:
        snapshot = Path(temporary) / path.name
        try:
            with path.open("rb") as source, snapshot.open("xb") as output:
                version = file_version(os.fstat(source.fileno()))
                shutil.copyfileobj(source, output)
                if version != file_version(os.fstat(source.fileno())) or version != file_version(path.stat()):
                    raise EncodedLoudnessError("encoded_media_changed", changed)
            digest = _media_sha256(snapshot)
        except OSError as exc:
            raise EncodedLoudnessError("encoded_media_read_failed", "could not snapshot the input MP4") from exc
        yield MP4Snapshot(snapshot, digest, version[2])
        try:
            with path.open("rb") as source:
                if (
                    version != file_version(os.fstat(source.fileno()))
                    or digest != hashlib.file_digest(source, "sha256").hexdigest()
                    or version != file_version(os.fstat(source.fileno()))
                    or version != file_version(path.stat())
                ):
                    raise EncodedLoudnessError("encoded_media_changed", changed)
        except OSError as exc:
            raise EncodedLoudnessError("encoded_media_changed", changed) from exc


def _validate_aac_stream(audio: object) -> None:
    if (
        not isinstance(audio, Mapping)
        or type(audio.get("index")) is not int
        or audio["index"] < 0
        or audio.get("codec") != "aac"
        or type(audio.get("sampleRate")) is not int
        or audio.get("sampleRate") != _AAC_SAMPLE_RATE
        or type(audio.get("channels")) is not int
        or audio.get("channels") != 2
        or audio.get("channelLayout") != "stereo"
    ):
        raise EncodedLoudnessError(
            "encoded_audio_layout_invalid", "encoded loudness requires the first 48 kHz stereo AAC stream",
        )


def _encoded_meter_values(log: str, *, duration_samples: int) -> tuple[float, float, int]:
    integrated = re.findall(
        r"^\[Parsed_ametadata_\d+ @ [^\]]+\] lavfi\.r128\.I=(\S+)$", log, re.MULTILINE,
    )
    stats = re.findall(
        r"\[Parsed_astats_\d+ @ [^\]]+\] "
        r"(Peak level dB|Number of samples|Number of NaNs|Number of Infs): (\S+)$",
        log, re.MULTILINE,
    )
    fields = dict(stats)
    samples_192k = None
    try:
        samples_192k = int(fields["Number of samples"])
        peak = float(fields["Peak level dB"])
        nonfinite = (float(fields["Number of NaNs"]), float(fields["Number of Infs"]))
        readings = [float(reading) for reading in integrated]
    except (KeyError, ValueError):
        raise EncodedLoudnessError(
            "encoded_meter_evidence_missing", "encoded loudness requires complete EBU R128 and true peak evidence",
            meter_samples_192k=samples_192k,
        ) from None
    divisor = _PEAK_SAMPLE_RATE // _AAC_SAMPLE_RATE
    samples, remainder = divmod(samples_192k, divisor)
    if (
        len(stats) != 4
        or nonfinite != (0, 0)
        or not math.isfinite(peak)
        or remainder
        or not all(math.isfinite(reading) for reading in readings)
    ):
        raise EncodedLoudnessError(
            "encoded_meter_decode_incomplete",
            "encoded loudness requires a complete, finite audio decode",
            meter_samples_192k=samples_192k,
        )
    if samples < duration_samples:
        raise EncodedLoudnessError(
            "encoded_meter_decode_short",
            "decoded audio is shorter than the first AAC stream's packet duration",
            meter_samples_192k=samples_192k,
        )
    if len(readings) < 4 or len(readings) != samples // (_AAC_SAMPLE_RATE // 10):
        raise EncodedLoudnessError(
            "encoded_meter_integrated_block_count_invalid",
            "encoded loudness requires the expected number of integrated EBU R128 blocks",
            meter_samples_192k=samples_192k,
        )
    return readings[-1], peak, samples


@contextmanager
def encoded_audio_snapshot(
    path: Path,
    on_rejection: Callable[[MP4Snapshot | None, EncodedLoudnessError], None] | None,
) -> Iterator[MP4Snapshot]:
    """Report a refusal while the verified media is still available to the callback."""
    if on_rejection is None:
        with stable_mp4(path) as video:
            yield video
        return
    failure_reported = False
    try:
        with stable_mp4(path) as video:
            try:
                yield video
            except EncodedLoudnessError as error:
                failure_reported = True
                error.snapshot_identity = video.sha256, video.size
                on_rejection(video, error)
                raise
    except EncodedLoudnessError as error:
        if not failure_reported:
            # Snapshot creation or its source readback failed. Do not probe the input path.
            on_rejection(None, error)
        raise


def probe_encoded_loudness(
    path: Path, *, ffmpeg: Path, ffprobe: Path,
    on_rejection: Callable[[MP4Snapshot | None, EncodedLoudnessError], None] | None = None,
) -> dict[str, Any]:
    """Measure the finite decode of the first audio stream in the exact MP4."""
    with encoded_audio_snapshot(path, on_rejection) as video:
        return measure_encoded_loudness(video, ffmpeg=ffmpeg, ffprobe=ffprobe)


def measure_encoded_loudness(video: MP4Snapshot, *, ffmpeg: Path, ffprobe: Path) -> dict[str, Any]:
    try:
        audio, packets, duration = probe_first_audio_packets(video.path, ffprobe=ffprobe)
    except ValueError as exc:
        raise EncodedLoudnessError("encoded_audio_packets_invalid", "first audio packet evidence is invalid") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise EncodedLoudnessError("encoded_audio_probe_failed", "first audio packet probe failed") from exc
    _validate_aac_stream(audio)
    # Metadata keeps three decimals for I. The independent peak branch drains even
    # samples after the last complete 100 ms EBU block.
    graph = (
        f"[0:{audio['index']}]asplit=2[r128][peak];"
        "[r128]ebur128=metadata=1,ametadata=mode=print:key=lavfi.r128.I[ebu];"
        f"[peak]aresample={_PEAK_SAMPLE_RATE}:osf=dbl,"
        "astats=measure_perchannel=none:"
        "measure_overall=Peak_level+Number_of_samples+Number_of_NaNs+Number_of_Infs[tp]"
    )
    try:
        process = run_media_command(
            [
                str(ffmpeg), "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info",
                "-xerror", "-err_detect", "explode", "-i", str(video.path),
                "-filter_complex", graph, "-map", "[ebu]", "-map", "[tp]", "-f", "null", "-",
            ],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        error = EncodedLoudnessError("encoded_meter_decode_failed", "first AAC stream failed to decode")
        error.meter_packets = packets, duration
        raise error from exc
    try:
        integrated, peak, samples = _encoded_meter_values(process.stderr, duration_samples=duration)
    except EncodedLoudnessError as error:
        error.meter_packets = packets, duration
        raise
    return {
        "method": ENCODED_LOUDNESS_METHOD,
        "videoSha256": video.sha256,
        "audioStream": audio,
        "decodedSamplesPerChannel": samples,
        "audioPackets": packets,
        "integratedLufs": integrated,
        "truePeakDbtp": peak,
        "targetLufs": RELEASE_TARGET_LUFS,
    }


def loudness_within_limits(evidence: Mapping[str, Any]) -> bool:
    integrated = float(evidence["integratedLufs"])
    peak = float(evidence["truePeakDbtp"])
    return (
        all(math.isfinite(value) for value in (integrated, peak))
        and abs(Decimal(str(integrated)) - Decimal(str(RELEASE_TARGET_LUFS)))
        <= Decimal(str(MAXIMUM_LOUDNESS_DEVIATION_LUFS))
        and peak <= MAXIMUM_TRUE_PEAK_DBTP
    )


def validate_release_loudness_target(evidence: object) -> None:
    if not isinstance(evidence, Mapping) or evidence.get("targetLufs") != RELEASE_TARGET_LUFS:
        raise ValueError(f"release loudness targetLufs must equal {RELEASE_TARGET_LUFS} LUFS")


def validate_loudness(evidence: Mapping[str, Any]) -> None:
    validate_release_loudness_target(evidence)
    try:
        within_limits = loudness_within_limits(evidence)
    except (KeyError, OverflowError, TypeError, ValueError):
        raise ValueError("release loudness requires numeric integratedLufs and truePeakDbtp") from None
    if not within_limits:
        raise ValueError(f"governed audio loudness validation failed at {RELEASE_TARGET_LUFS} LUFS")


def validate_encoded_loudness(
    evidence: object, *, video_sha256: str, audio: object,
) -> None:
    if not isinstance(evidence, Mapping):
        raise EncodedLoudnessError("encoded_receipt_missing", "encoded loudness receipt is missing")
    try:
        validate_release_loudness_target(evidence)
    except ValueError as exc:
        raise EncodedLoudnessError("encoded_target_invalid", str(exc)) from exc
    _validate_aac_stream(audio)
    if (
        evidence.get("method") != ENCODED_LOUDNESS_METHOD
        or not isinstance(video_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", video_sha256)
        or evidence.get("videoSha256") != video_sha256
        or evidence.get("audioStream") != audio
        or type(evidence.get("decodedSamplesPerChannel")) is not int
        or evidence["decodedSamplesPerChannel"] < _AAC_SAMPLE_RATE * 4 // 10
        or type(evidence.get("audioPackets")) is not int
        or evidence["audioPackets"] < 1
    ):
        raise EncodedLoudnessError(
            "encoded_receipt_binding_invalid",
            "encoded loudness receipt has a stale method, MP4 digest, stream or decode binding",
        )
    _validate_aac_stream(evidence["audioStream"])
    for field in ("integratedLufs", "truePeakDbtp"):
        if type(evidence.get(field)) not in (int, float):
            raise EncodedLoudnessError(
                "encoded_measurement_invalid", "release loudness requires numeric integratedLufs and truePeakDbtp",
            )
    try:
        validate_loudness(evidence)
    except ValueError as exc:
        raise EncodedLoudnessError("encoded_loudness_limits_failed", str(exc)) from exc


def verify_first_audio_stream(
    video: Path, *, repository_root: Path, media_probe: object, video_sha256: str,
) -> dict[str, Any]:
    """Verify a declared stream against an independent probe of the MP4."""
    with stable_mp4(video) as snapshot:
        return verify_snapshot_audio_stream(
            snapshot, repository_root=repository_root, media_probe=media_probe, video_sha256=video_sha256,
        )


def verify_snapshot_audio_stream(
    video: MP4Snapshot, *, repository_root: Path, media_probe: object, video_sha256: str,
) -> dict[str, Any]:
    if video.sha256 != video_sha256:
        raise EncodedLoudnessError("encoded_media_changed", "encoded loudness MP4 digest does not match")
    try:
        audio = probe_first_audio_stream(
            video.path, ffprobe=media_tool(repository_root, "ffprobe", system_only=True),
        )
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        raise EncodedLoudnessError("encoded_audio_probe_failed", "first audio stream probe failed") from exc
    _validate_declared_audio_stream(media_probe, audio)
    return audio


def _validate_declared_audio_stream(media_probe: object, audio: dict[str, Any]) -> None:
    _validate_aac_stream(audio)
    if not isinstance(media_probe, Mapping) or media_probe.get("audio") != audio:
        raise EncodedLoudnessError(
            "encoded_stream_binding_invalid", "declared audio stream does not match the MP4's first audio stream",
        )
    _validate_aac_stream(media_probe["audio"])


def verify_snapshot_loudness(
    video: MP4Snapshot, *, repository_root: Path, media_probe: object, video_sha256: str,
) -> dict[str, Any]:
    """Remeasure the first AAC stream in the exact MP4 presented for intake."""
    if video.sha256 != video_sha256:
        raise EncodedLoudnessError("encoded_media_changed", "encoded loudness MP4 digest does not match")
    try:
        ffmpeg = media_tool(repository_root, "ffmpeg", system_only=True)
        ffprobe = media_tool(repository_root, "ffprobe", system_only=True)
    except (OSError, RuntimeError) as exc:
        raise EncodedLoudnessError("encoded_meter_unavailable", "full FFmpeg and FFprobe are required") from exc
    measured = measure_encoded_loudness(video, ffmpeg=ffmpeg, ffprobe=ffprobe)
    _validate_declared_audio_stream(media_probe, measured["audioStream"])
    return measured


def validate_audio_finishing(
    evidence: object, *, video_sha256: str, video_size: int, bundle_sha256: object, audio: object,
    measured: Mapping[str, Any] | None = None,
) -> None:
    if (
        not isinstance(evidence, Mapping)
        or evidence.get("status") != "passed"
        or evidence.get("videoStreamPreserved") is not True
    ):
        raise EncodedLoudnessError(
            "audio_finishing_failed", "audio finishing must pass and preserve the video stream",
        )
    output = evidence.get("output")
    source_stream = evidence.get("sourceVideoStreamSha256")
    if (
        not isinstance(output, Mapping)
        or output.get("sha256") != video_sha256
        or type(output.get("bytes")) is not int
        or output["bytes"] != video_size
        or not isinstance(bundle_sha256, str)
        or not bundle_sha256
        or evidence.get("bundleSha256") != bundle_sha256
        or not isinstance(source_stream, str)
        or not re.fullmatch(r"[0-9a-f]{64}", source_stream)
        or evidence.get("outputVideoStreamSha256") != source_stream
    ):
        raise EncodedLoudnessError(
            "audio_finishing_binding_invalid", "audio finishing bundle, MP4 identity or preserved stream hash mismatch",
        )
    if evidence.get("evidenceSha256") != content_hash(
        {key: value for key, value in evidence.items() if key != "evidenceSha256"}
    ):
        raise EncodedLoudnessError("audio_finishing_seal_invalid", "audio finishing receipt seal mismatch")
    loudness = evidence.get("loudness")
    validate_encoded_loudness(loudness, video_sha256=video_sha256, audio=audio)
    if measured is not None and loudness != measured:
        raise EncodedLoudnessError(
            "encoded_measurement_mismatch", "audio finishing receipt disagrees with the measured MP4",
        )


def validate_media_loudness(
    evidence: Mapping[str, Any], *, video_sha256: str, video_size: int, audio: object,
    measured: Mapping[str, Any] | None = None,
) -> None:
    finishing = evidence.get("audioFinishing")
    validate_audio_finishing(
        finishing, video_sha256=video_sha256, video_size=video_size,
        bundle_sha256=evidence.get("bundleSha256"), audio=audio, measured=measured,
    )
    loudness = evidence.get("loudness")
    validate_encoded_loudness(loudness, video_sha256=video_sha256, audio=audio)
    if loudness != finishing["loudness"]:
        raise EncodedLoudnessError(
            "audio_finishing_measurement_conflict", "encoded loudness disagrees with the audio finishing receipt",
        )


def compare_images(source: Path, encoded: Path) -> dict[str, float | int | str]:
    with Image.open(source) as source_image, Image.open(encoded) as encoded_image:
        first = source_image.convert("RGB")
        second = encoded_image.convert("RGB")
        if first.size != second.size:
            raise ValueError("source and encoded checkpoint dimensions differ")
        difference = ImageChops.difference(first, second)
        stats = ImageStat.Stat(difference)
        mae = sum(stats.mean) / len(stats.mean)
        mse = sum(value * value for value in stats.rms) / len(stats.rms)
        psnr = math.inf if mse == 0 else 10 * math.log10((255 * 255) / mse)
        evidence: dict[str, float | int | str] = {
            "source": source.name,
            "encoded": encoded.name,
            "width": first.width,
            "height": first.height,
            "meanAbsoluteError": round(mae, 6),
            "psnrDb": 999.0 if math.isinf(psnr) else round(psnr, 6),
        }
    if mae > MAXIMUM_SOURCE_COMPARISON_MAE or psnr < MINIMUM_SOURCE_COMPARISON_PSNR_DB:
        raise ValueError(f"source-versus-encoded frame comparison failed: {evidence}")
    return evidence


def compare_source_frame(
    video: Path,
    source: Path,
    *,
    frame: int,
    fps: int,
    ffmpeg: Path,
) -> dict[str, float | int | str]:
    if frame < 0 or fps <= 0:
        raise ValueError("checkpoint frame and fps must be valid")
    with tempfile.TemporaryDirectory(prefix="baloot-media-frame-") as directory:
        encoded = Path(directory) / f"frame-{frame}.png"
        # ponytail: this seeks validated zero-start CFR renders; use indexed decode if VFR is added.
        run_media_command(
            [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{frame / fps:.12f}",
                "-i",
                str(video),
                "-an",
                "-frames:v",
                "1",
                "-y",
                str(encoded),
            ],
            check=True,
            capture_output=True,
            timeout=180,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if not encoded.is_file():
            raise ValueError("encoded video is missing a playback checkpoint frame")
        evidence = compare_images(source, encoded)
    evidence["frame"] = frame
    return evidence
