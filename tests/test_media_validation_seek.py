from pathlib import Path
import json
from types import SimpleNamespace

from PIL import Image
import pytest

from baloot_platform.video import media_probe, media_validation
from scripts import generate_media_probe


def test_video_reexports_the_shared_media_boundary():
    for name in ("run_media_command", "probe_media", "validate_media_probe"):
        assert getattr(media_validation, name) is getattr(media_probe, name)


@pytest.mark.parametrize(
    ("contents", "error"),
    [
        (None, "restore UTF-8 JSON.*tableSha256"),
        ("{", "restore UTF-8 JSON.*tableSha256"),
        ('{"schemaVersion": true}', "schemaVersion must be 1"),
        ('{"schemaVersion": 1}', "tableSha256 must be the approved"),
    ],
)
def test_invalid_approved_layout_pin_is_refused(tmp_path, monkeypatch, contents, error):
    pin = tmp_path / "approved-layout-pin.json"
    if contents is not None:
        pin.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(media_validation, "_APPROVED_LAYOUT_PIN_PATH", pin)

    with pytest.raises(ValueError, match=rf"approved-layout-pin\.json: {error}"):
        media_validation.approved_layout_table_sha256()


def test_media_probe_refuses_renamed_measurement_mp4(monkeypatch):
    def fake_probe(command, **kwargs):
        assert "format_tags=comment" in command[command.index("-show_entries") + 1]
        return SimpleNamespace(stderr="", stdout=json.dumps({
            "format": {"tags": {"comment": "balootx-layout-measurement-never-post"}},
            "streams": [],
        }))

    monkeypatch.setattr(media_probe, "run_media_command", fake_probe)
    with pytest.raises(ValueError, match="permanently NEVER_POST"):
        media_probe.probe_media(Path("renamed-release.mp4"), ffprobe=Path("ffprobe"))


@pytest.mark.parametrize("ci", [None, "false", "true"])
def test_configured_media_threads_cap_each_decoder_filters_and_encoder(tmp_path, monkeypatch, ci):
    profile = tmp_path / "ffmpeg-runtime.json"
    profile.write_text(json.dumps({"threads": 3}), encoding="utf-8")
    monkeypatch.setattr(media_probe, "_FFMPEG_RUNTIME_PATH", profile)
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)
    commands = []
    monkeypatch.setattr(media_validation.subprocess, "run", lambda command, **kwargs: commands.append(command))
    command = ["ffmpeg", "-i", "video.mp4", "-i", "audio.wav", "-c:v", "copy", "finished.mp4"]
    media_validation.run_media_command(command)
    expected = [
        "ffmpeg", "-filter_threads", "3", "-filter_complex_threads", "3",
        "-threads", "3", "-i", "video.mp4", "-threads", "3", "-i", "audio.wav",
        "-c:v", "copy", "-threads", "3", "finished.mp4",
    ]
    assert commands == [expected]
    assert command == ["ffmpeg", "-i", "video.mp4", "-i", "audio.wav", "-c:v", "copy", "finished.mp4"]


def test_frame_count_decoder_is_capped_without_changing_version_commands(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    threads = str(json.loads(media_probe._FFMPEG_RUNTIME_PATH.read_bytes())["threads"])
    commands = []
    monkeypatch.setattr(media_validation.subprocess, "run", lambda command, **kwargs: commands.append(command))
    media_validation.run_media_command(["ffprobe", "-count_frames", "video.mp4"])
    media_validation.run_media_command(["ffmpeg", "-version"])
    assert commands == [
        ["ffprobe", "-threads", threads, "-count_frames", "video.mp4"],
        ["ffmpeg", "-version"],
    ]


@pytest.mark.parametrize("profile", [{}, {"threads": 0}, {"threads": True}, {"threads": 1.5}])
def test_invalid_ffmpeg_thread_cap_fails_before_starting_media_tool(tmp_path, monkeypatch, profile):
    config = tmp_path / "ffmpeg-runtime.json"
    config.write_text(json.dumps(profile), encoding="utf-8")
    monkeypatch.setattr(media_probe, "_FFMPEG_RUNTIME_PATH", config)
    monkeypatch.setattr(media_probe.subprocess, "run", lambda *args, **kwargs: pytest.fail("started FFmpeg"))

    with pytest.raises(ValueError, match=r"ffmpeg-runtime\.json: threads must be a positive"):
        media_probe.run_media_command(["ffmpeg", "-i", "video.mp4", "output.mp4"])


def test_full_media_tool_requirement_refuses_compositor_fallback(tmp_path, monkeypatch):
    compositor = tmp_path / "src/baloot_platform/video/remotion/node_modules/@remotion/compositor-test/ffmpeg"
    compositor.parent.mkdir(parents=True)
    compositor.touch()
    monkeypatch.setattr(media_validation.shutil, "which", lambda _name: None)
    assert media_validation.media_tool(tmp_path, "ffmpeg") == compositor.resolve()
    with pytest.raises(RuntimeError, match="provision the full ffmpeg executable"):
        media_validation.media_tool(tmp_path, "ffmpeg", system_only=True)


def test_playback_checkpoint_seeks_to_exact_frame_time(tmp_path, monkeypatch):
    source = tmp_path / "source.png"
    Image.new("RGB", (4, 4), "red").save(source)
    commands = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        Image.new("RGB", (4, 4), "red").save(command[-1])

    monkeypatch.setattr(media_validation, "run_media_command", fake_run)
    result = media_validation.compare_source_frame(
        tmp_path / "video.mp4", source, frame=4079, fps=60,
        ffmpeg=Path("ffmpeg.exe"),
    )

    command = commands[0]
    assert command.index("-ss") < command.index("-i")
    assert command[command.index("-ss") + 1] == "67.983333333333"
    assert result["frame"] == 4079
    assert result["meanAbsoluteError"] == 0


@pytest.mark.parametrize(("fps", "manifest_target", "probe_target", "finisher_override", "error"), [
    (24, -19.4, -19.4, {}, None),
    (60, -19.4, -19.4, {}, None),
    (24, -19.3, -19.4, {}, "release loudness targetLufs"),
    (24, -19.4, -19.3, {}, "release loudness targetLufs"),
    (24, -19.4, -19.4, {"status": "failed"}, "audio finishing must pass"),
    (24, -19.4, -19.4, {"videoStreamPreserved": False}, "preserve the video stream"),
    (24, -19.4, -19.4, {"outputVideoStreamSha256": "b" * 64}, "preserved stream hash mismatch"),
])
def test_verify_media_pins_loudness_and_compares_checkpoints(
    tmp_path, monkeypatch, fps, manifest_target, probe_target, finisher_override, error,
    encoded_aac_receipt, audio_finishing_receipt,
):
    module = generate_media_probe
    monkeypatch.setattr(module, "ROOT", tmp_path)
    video = tmp_path / "video.mp4"
    video.write_bytes(b"encoded media stand-in")
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text("{}", encoding="utf-8")
    value = {
        "render": {"width": 4, "height": 4, "fps": fps},
        "renderer": {},
        "timeline": {"totalFrames": 100, "segments": [{"stage": "reveal", "startFrame": 48}]},
    }
    monkeypatch.setattr(module, "RenderBundleV1", lambda _: SimpleNamespace(
        value=value, bundle_sha256="frozen-bundle", verify=lambda: True,
    ))
    manifest = tmp_path / "manifest.json"
    video_sha = module.sha256(video)
    finished = audio_finishing_receipt(
        video_sha, video_size=video.stat().st_size, bundle_sha256="frozen-bundle",
        receipt_changes=finisher_override, targetLufs=manifest_target,
    )
    manifest.write_text(json.dumps({
        "bundleSha256": "frozen-bundle",
        "video": {"sha256": video_sha, "bytes": video.stat().st_size},
        "audioFinishing": finished,
    }), encoding="utf-8")
    source = tmp_path / "reveal.png"
    Image.new("RGB", (4, 4), "red").save(source)
    probe = {"video": {
        "codec": "h264", "width": 4, "height": 4, "frameRate": f"{fps}/1",
        "pixelFormat": "yuv420p", "colorSpace": "bt709", "colorPrimaries": "bt709",
        "colorTransfer": "bt709", "decodedFrames": 100,
    }, "audio": finished["loudness"]["audioStream"]}
    monkeypatch.setattr(module, "probe_media", lambda *_args, **_kwargs: probe)
    monkeypatch.setattr(module, "measure_encoded_loudness", lambda *_args, **_kwargs:
                        encoded_aac_receipt(video_sha, targetLufs=probe_target))
    commands = []

    def fake_ffmpeg(command, **_kwargs):
        commands.append(command)
        Image.new("RGB", (4, 4), "red").save(command[-1])

    monkeypatch.setattr(media_validation, "run_media_command", fake_ffmpeg)
    item = {
        "video": video, "bundle": bundle_path, "manifest": manifest,
        "checkpoints": ((source.name, "reveal", 3),),
    }
    if error:
        with pytest.raises(ValueError, match=error):
            module.verify_media(item, ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"))
        assert commands == []
        return

    result = module.verify_media(item, ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"))

    assert len(commands) == 1
    assert commands[0][commands[0].index("-ss") + 1] == f"{51 / fps:.12f}"
    assert result["sourceComparisons"][0]["frame"] == 51
    assert result["sourceComparisons"][0]["meanAbsoluteError"] == 0
    assert result["audioFinishing"] == finished


@pytest.mark.parametrize(
    ("amplitude", "alternate_audio", "admitted"),
    [
        # The louder final three seconds are overrepresented in loudnorm's drain.
        pytest.param("if(gte(t,5),0.12,0.06)", False, False, id="lower-bound-louder-tail"),
        pytest.param("0.105", False, True, id="in-range"),
        pytest.param("if(between(t,1,1.02),0.96,0.105)", False, False, id="true-peak"),
        pytest.param("0.105", True, True, id="validated-stream"),
        pytest.param("0.03", "0.105", False, id="reverse-default-stream"),
    ],
)
def test_encoded_aac_release_admission(
    root, tmp_path, monkeypatch, capsys, request, amplitude, alternate_audio, admitted, audio_finishing_receipt,
):
    ffmpeg = media_validation.media_tool(root, "ffmpeg", system_only=True)
    ffprobe = media_validation.media_tool(root, "ffprobe", system_only=True)
    video = tmp_path / "video.mp4"
    inputs = [
        "-f", "lavfi", "-i", "color=size=32x64:rate=24:duration=8",
        "-f", "lavfi", "-i", f"aevalsrc='{amplitude}*sin(2*PI*1000*t)':c=stereo:s=48000:d=8",
    ]
    maps = ["-map", "0:v:0", "-map", "1:a:0"]
    if alternate_audio:
        # FFmpeg's default track is quieter than the first track the media probe validates.
        alternate_amplitude = alternate_audio if isinstance(alternate_audio, str) else "0.03"
        inputs += [
            "-f", "lavfi", "-i", f"aevalsrc={alternate_amplitude}*sin(2*PI*1000*t):c=stereo:s=48000:d=8",
        ]
        maps += ["-map", "2:a:0", "-disposition:a:0", "0", "-disposition:a:1", "default"]
    media_validation.run_media_command(
        [
            str(ffmpeg), "-hide_banner", "-loglevel", "error", *inputs, *maps,
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            "-c:a", "aac", "-b:a", "192k", str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    monkeypatch.setattr(generate_media_probe, "ROOT", tmp_path)
    bundle = tmp_path / "bundle.json"
    bundle.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(generate_media_probe, "RenderBundleV1", lambda _: SimpleNamespace(
        value={
            "render": {"width": 32, "height": 64, "fps": 24},
            "renderer": {},
            "timeline": {"totalFrames": 192, "segments": []},
        },
        bundle_sha256="synthetic-bundle",
        verify=lambda: True,
    ))
    video_sha = generate_media_probe.sha256(video)
    measurement = _paired_meter_readings(video, ffmpeg, ffprobe, capsys, request.node.name)
    assert media_validation.loudness_within_limits(measurement) is admitted
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "bundleSha256": "synthetic-bundle",
        "video": {"sha256": video_sha, "bytes": video.stat().st_size},
        "audioFinishing": audio_finishing_receipt(
            video_sha, video_size=video.stat().st_size, bundle_sha256="synthetic-bundle",
            **(measurement if admitted else {}),
        ),
    }), encoding="utf-8")
    item = {"video": video, "bundle": bundle, "manifest": manifest, "checkpoints": ()}

    if admitted:
        result = generate_media_probe.verify_media(item, ffmpeg=ffmpeg, ffprobe=ffprobe)
        assert result["sha256"] == video_sha
        assert result["loudness"]["audioStream"]["index"] == 1
        if alternate_audio is True:
            spoofed = {"audio": {**result["loudness"]["audioStream"], "index": 2}}
            with pytest.raises(media_validation.EncodedLoudnessError, match="MP4's first audio stream"):
                media_validation.verify_first_audio_stream(
                    video, repository_root=root, media_probe=spoofed, video_sha256=video_sha,
                )
    else:
        with pytest.raises(ValueError, match="governed audio loudness validation failed"):
            generate_media_probe.verify_media(item, ffmpeg=ffmpeg, ffprobe=ffprobe)


def _paired_meter_readings(video, ffmpeg, ffprobe, capsys, case):
    with media_validation.stable_mp4(video) as snapshot:
        measured = media_validation.measure_encoded_loudness(snapshot, ffmpeg=ffmpeg, ffprobe=ffprobe)
        legacy = media_validation.probe_loudness(
            snapshot.path, ffmpeg=ffmpeg, stream_index=measured["audioStream"]["index"],
        )
    version = media_validation.run_media_command(
        [str(ffmpeg), "-version"], check=True, capture_output=True, text=True, timeout=10,
    )
    evidence = {
        "case": case,
        "ffmpegVersion": version.stdout.splitlines()[0],
        "ffmpegSha256": generate_media_probe.sha256(ffmpeg),
        "loudnorm": legacy,
        "finiteAac": measured,
    }
    # The owning hosted Python shard retains this stdout in its uploaded test log.
    with capsys.disabled():
        print("PAIRED_AAC_METER " + json.dumps(evidence, sort_keys=True, allow_nan=False))
    return measured


def test_true_peak_in_final_partial_ebu_block_and_truncated_aac(root, tmp_path, capsys, request):
    from functools import partial

    from baloot_platform.video.encoded_audio_diagnostics import record_encoded_audio_rejection

    video = tmp_path / "partial-block.mp4"
    ffmpeg = media_validation.media_tool(root, "ffmpeg", system_only=True)
    ffprobe = media_validation.media_tool(root, "ffprobe", system_only=True)
    media_validation.run_media_command(
        [
            str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
            "aevalsrc='if(between(t,8.01,8.03),0.97,0.105)*sin(2*PI*1000*t)':c=stereo:s=48000:d=8.04",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(video),
        ],
        check=True, capture_output=True, timeout=30,
    )
    receipt = _paired_meter_readings(video, ffmpeg, ffprobe, capsys, request.node.name)
    assert receipt["audioStream"]["index"] == 0
    assert receipt["decodedSamplesPerChannel"] // 4_800 == 80
    assert -20.9 <= receipt["integratedLufs"] <= -17.9
    assert receipt["truePeakDbtp"] > -1.5
    assert receipt["videoSha256"] == generate_media_probe.sha256(video)

    video.write_bytes(video.read_bytes()[:-1024])
    with pytest.raises(media_validation.EncodedLoudnessError) as caught:
        media_validation.probe_encoded_loudness(
            video, ffmpeg=ffmpeg, ffprobe=ffprobe, on_rejection=partial(
                record_encoded_audio_rejection, ffmpeg=ffmpeg, ffprobe=ffprobe,
                bundle_sha256="a" * 64, total_frames=193, fps=24, stage="initial_encode",
            ),
        )
    assert caught.value.code == "encoded_audio_packets_invalid"
    diagnostic = caught.value.diagnostic
    assert diagnostic["videoSha256"] == generate_media_probe.sha256(video)
    assert 0 < diagnostic["packetsScanned"] == diagnostic["packetsCounted"] < diagnostic["packetsDeclared"]
    assert diagnostic["durationTs"] > 0
    assert diagnostic["packetScanComplete"] is False
    assert diagnostic["firstPackets"]
    assert diagnostic["lastPackets"] is None
    assert diagnostic["packetDurationSamples48k"] is None


@pytest.mark.parametrize("change_during_measurement", [False, True])
def test_snapshot_refusal_reports_unavailable_media(tmp_path, monkeypatch, change_during_measurement):
    source = tmp_path / "input.mp4"
    callbacks = []

    def replace_source(snapshot, **_options):
        assert snapshot.path.read_bytes() == b"initial"
        source.write_bytes(b"changed")
        return {}

    monkeypatch.setattr(media_validation, "measure_encoded_loudness", replace_source)
    if change_during_measurement:
        source.write_bytes(b"initial")
    with pytest.raises(media_validation.EncodedLoudnessError) as caught:
        media_validation.probe_encoded_loudness(
            source, ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"),
            on_rejection=lambda video, error: callbacks.append((video, error)),
        )
    assert caught.value.code == (
        "encoded_media_changed" if change_during_measurement else "encoded_media_read_failed"
    )
    assert callbacks == [(None, caught.value)]


@pytest.mark.parametrize(("integrated", "peak", "admitted"), [
    ("-20.901", "-1.500001", False),
    ("-20.900", "-1.500000", True),
    ("-17.899", "-1.500000", False),
    ("-19.400", "-1.499999", False),
])
def test_encoded_meter_uses_full_reported_boundary_precision(
    encoded_aac_receipt, encoded_meter_log, integrated, peak, admitted,
):
    log = encoded_meter_log(48_000, blocks=10, integrated=integrated, peak=peak)
    measured_i, measured_tp, samples = media_validation._encoded_meter_values(
        log, duration_samples=48_000,
    )
    assert samples == 48_000
    assert media_validation.loudness_within_limits(
        encoded_aac_receipt("a" * 64, integratedLufs=measured_i, truePeakDbtp=measured_tp)
    ) is admitted
    for incomplete in (
        log.replace(f"lavfi.r128.I={integrated}", "lavfi.r128.I=nan", 1),
        log.replace("192000", "192001"),
        log.replace("NaNs: 0.000000", "NaNs: 0.500000"),
        log.replace("Infs: 0.000000", "Infs: 0.500000"),
    ):
        with pytest.raises(ValueError, match="complete, finite audio decode"):
            media_validation._encoded_meter_values(incomplete, duration_samples=48_000)


@pytest.mark.parametrize(
    ("samples", "duration", "blocks", "reason"),
    [
        (47_999, 48_000, 9, "encoded_meter_decode_short"),
        (47_999, 48_000, 8, "encoded_meter_decode_short"),
        (48_000, 48_000, 9, "encoded_meter_integrated_block_count_invalid"),
        (48_000, 48_000, 11, "encoded_meter_integrated_block_count_invalid"),
        (19_199, 19_199, 3, "encoded_meter_integrated_block_count_invalid"),
        (47_999, 47_999, 9, None),
        (48_000, 48_000, 10, None),
        (48_001, 48_000, 10, None),
    ],
)
def test_encoded_meter_distinguishes_short_decode_from_wrong_block_count(
    encoded_meter_log, samples, duration, blocks, reason
):
    log = encoded_meter_log(samples, blocks=blocks)
    if reason is None:
        measured = media_validation._encoded_meter_values(log, duration_samples=duration)
        assert measured == (-19.4, -2.0, samples)
    else:
        with pytest.raises(media_validation.EncodedLoudnessError) as error:
            media_validation._encoded_meter_values(log, duration_samples=duration)
        assert error.value.code == reason


@pytest.mark.parametrize("operation", ["stream-probe", "encoded-meter"])
@pytest.mark.parametrize("replace", [False, True], ids=["in-place-write", "same-bytes-replacement"])
def test_mp4_probe_rejects_a_race_on_the_original_path(
    tmp_path, monkeypatch, encoded_aac_receipt, operation, replace,
):
    video = tmp_path / "video.mp4"
    original = b"original MP4 stand-in"
    video.write_bytes(original)
    digest = generate_media_probe.sha256(video)
    audio = encoded_aac_receipt(digest)["audioStream"]
    paths = []

    def race(path, *, ffprobe):
        paths.append(path)
        assert path != video and path.read_bytes() == original
        if replace:
            other = tmp_path / "replacement.mp4"
            other.write_bytes(original)
            other.replace(video)
        else:
            video.write_bytes(b"changed! MP4 stand-in")
        assert path.read_bytes() == original
        return audio

    def packets(path, *, ffprobe):
        return race(path, ffprobe=ffprobe), 48, 48_000

    def decode(command, **_kwargs):
        assert Path(command[command.index("-i") + 1]) == paths[0]
        assert paths[0].read_bytes() == original
        return SimpleNamespace(stderr="")

    monkeypatch.setattr(media_validation, "media_tool", lambda *_args, **_kwargs: Path("ffprobe"))
    monkeypatch.setattr(media_validation, "probe_first_audio_stream", race)
    monkeypatch.setattr(media_validation, "probe_first_audio_packets", packets)
    monkeypatch.setattr(media_validation, "run_media_command", decode)
    monkeypatch.setattr(
        media_validation, "_encoded_meter_values", lambda *_args, **_kwargs: (-19.4, -2.0, 48_000),
    )
    with pytest.raises(media_validation.EncodedLoudnessError, match="MP4 changed during verification") as error:
        if operation == "stream-probe":
            media_validation.verify_first_audio_stream(
                video, repository_root=tmp_path, media_probe={"audio": audio}, video_sha256=digest,
            )
        else:
            media_validation.probe_encoded_loudness(video, ffmpeg=Path("ffmpeg"), ffprobe=Path("ffprobe"))
    assert error.value.code == "encoded_media_changed"
    assert not paths[0].exists()


@pytest.mark.parametrize(
    ("kind", "control"),
    [
        (None, "short"),
        ("bounded_linear_gain", "short"),
        ("dynamic_loudnorm", "short"),
        (None, "final"),
        (None, None),
        ("bounded_linear_gain", None),
        ("dynamic_loudnorm", None),
    ],
    ids=["initial-short", "linear-short", "dynamic-short", "final-validation",
         "initial-natural", "linear-natural", "dynamic-natural"],
)
def test_real_finisher_encoded_audio_diagnostics(root, tmp_path, monkeypatch, capsys, kind, control):
    import hashlib
    import re

    from baloot_platform.audit.models import content_hash
    from baloot_platform.video import audio_postprocess

    ffmpeg = media_validation.media_tool(root, "ffmpeg", system_only=True)
    ffprobe = media_validation.media_tool(root, "ffprobe", system_only=True)
    frames = 49 if control is None else 48
    source = tmp_path / "synthetic-source.mp4"
    media_validation.run_media_command([
        str(ffmpeg), "-v", "error", "-f", "lavfi", "-i", "color=size=32x64:rate=24",
        "-frames:v", str(frames), "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", str(source),
    ], check=True, capture_output=True, timeout=30)
    source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    bundle = SimpleNamespace(verify=lambda: True, bundle_sha256="a" * 64, value={
        "render": {"fps": 24, "width": 32, "height": 64, "audio_rate": 48_000},
        "identity": {"gameSerial": "test-synthetic"},
        "presentation": {"audio": {"enabled": True, "reveal_chime": True, "foley": True,
                                   "target_lufs": -19.4, "normalization_true_peak_dbtp": -2.5}},
        "timeline": {"totalFrames": frames, "segments": [
            {"stage": "reveal", "startFrame": 0, "durationFrames": 12},
            {"stage": "outcome", "startFrame": frames // 2, "durationFrames": frames - frames // 2},
        ]},
        "source": {"kind": "research_scenario_result", "exactStateId": "synthetic"},
        "scenes": [{"stage": "continuation", "layers": []}],
    })
    run = media_validation.run_media_command
    probe = audio_postprocess.probe_media
    measure = media_validation.measure_encoded_loudness
    parse_meter = media_validation._encoded_meter_values
    commands = []
    snapshots = []
    injected = False
    natural_short = False

    def trace(command, **options):
        if "-af" in command:
            commands.append(command)
        return run(command, **options)

    def replace_after_final_probe(snapshot_path, **options):
        result = probe(snapshot_path, **options)
        if control == "final" and snapshot_path.name == "finished.mp4":
            # The live finisher path no longer holds the snapshot measured above.
            Path(commands[0][-1]).write_bytes(source.read_bytes())
        return result

    def parse(log, *, duration_samples):
        nonlocal injected, natural_short
        count = re.search(r"Number of samples: (\d+)\n", log)
        assert count is not None
        natural_short = int(count[1]) < duration_samples * 4
        actual = parse_meter(log, duration_samples=duration_samples)
        assert not natural_short
        if control == "short" and len(snapshots) == (2 if kind else 1):
            log, replacements = re.subn(
                r"(Number of samples: )\d+", rf"\g<1>{(duration_samples - 1) * 4}", log,
            )
            assert replacements == 1
            injected = True
            return parse_meter(log, duration_samples=duration_samples)
        return actual

    def inspect(snapshot, **options):
        assert snapshot.sha256 == hashlib.sha256(snapshot.path.read_bytes()).hexdigest()
        pcm = run([
            str(ffmpeg), "-v", "error", "-xerror", "-err_detect", "explode",
            "-i", str(snapshot.path), "-map", "0:a:0", "-f", "s16le", "pipe:1",
        ], check=True, capture_output=True, timeout=30).stdout
        assert len(pcm) % 4 == 0
        snapshots.append((snapshot, len(pcm) // 4))
        measured = measure(snapshot, **options)
        if len(snapshots) == 1:
            # Drive each correction through the real finisher using only controlled readings.
            if kind == "bounded_linear_gain":
                return {**measured, "integratedLufs": -21.0, "truePeakDbtp": -2.0}
            if kind == "dynamic_loudnorm":
                return {**measured, "integratedLufs": -22.0, "truePeakDbtp": 0.5}
        if control == "final":
            return {**measured, "targetLufs": -18.0}
        return measured

    monkeypatch.setattr(audio_postprocess, "run_media_command", trace)
    monkeypatch.setattr(audio_postprocess, "probe_media", replace_after_final_probe)
    monkeypatch.setattr(media_validation, "measure_encoded_loudness", inspect)
    monkeypatch.setattr(media_validation, "_encoded_meter_values", parse)
    reason = None
    receipt = None
    try:
        result = audio_postprocess.finish_remotion_audio(
            source, bundle, repository_root=root, diagnose_encoded_audio=True,
        )
    except media_validation.EncodedLoudnessError as error:
        reason, receipt = error.code, error.diagnostic
    if natural_short:
        with capsys.disabled():
            print("NATURAL_ENCODED_AUDIO_REJECTION " + json.dumps(receipt, sort_keys=True))

    initial = commands[0]
    assert initial[initial.index("-af") + 1].startswith("loudnorm=")
    assert "-shortest" in initial
    if kind and not (natural_short and len(snapshots) == 1):
        corrected = commands[1]
        correction = corrected[corrected.index("-af") + 1]
        assert "-shortest" not in corrected
        if kind == "bounded_linear_gain":
            assert correction.startswith("volume=")
        else:
            assert correction.startswith("loudnorm=") and ":linear=false:" in correction

    assert not list(tmp_path.glob("baloot-audio-finish-*"))
    assert all(not snapshot.path.exists() for snapshot, _ in snapshots)
    if control is None and reason is None:
        assert result["status"] == "passed"
        assert not natural_short
        return

    expected = "encoded_target_invalid" if control == "final" else "encoded_meter_decode_short"
    assert reason == expected
    assert injected is (control == "short")
    assert natural_short is (control is None)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_sha
    assert receipt is not None
    snapshot, pcm_samples = snapshots[-1]
    correction_encountered = kind if len(snapshots) > 1 else None
    expected_stage = "final_validation" if control == "final" else (
        "correction" if correction_encountered else "initial_encode"
    )
    assert receipt["schemaVersion"] == 1 and receipt["reason"] == expected
    assert receipt["stage"] == expected_stage
    assert receipt["correctionAttempt"] == (1 if correction_encountered else None)
    assert receipt["correctionKind"] == correction_encountered
    assert receipt["bundleSha256"] == bundle.bundle_sha256
    assert (receipt["videoSha256"], receipt["videoBytes"]) == (snapshot.sha256, snapshot.size)
    assert receipt["evidenceSha256"] == content_hash({
        key: value for key, value in receipt.items() if key != "evidenceSha256"
    })
    for tool, field in ((ffmpeg, "ffmpegVersion"), (ffprobe, "ffprobeVersion")):
        version = run([str(tool), "-version"], check=True, capture_output=True, timeout=5).stdout.split()[2]
        assert receipt[field] == version.decode("ascii")
    assert receipt["audioStream"] == {
        "index": 1, "id": "0x2", "codec": "aac", "sampleRate": 48_000, "channels": 2,
        "channelLayout": "stereo",
    }
    assert receipt["timeBase"] == "1/48000"
    assert receipt["packetScanComplete"]
    assert receipt["packetsCounted"] == receipt["packetsScanned"] == receipt["packetsDeclared"]
    assert receipt["packetsCounted"] > 3
    assert len(receipt["firstPackets"]) == len(receipt["lastPackets"]) == 3
    assert receipt["firstPackets"][0]["pts"] < receipt["lastPackets"][-1]["pts"]
    assert receipt["firstPackets"][0]["duration"] > 0
    assert receipt["firstPackets"][0]["skipSamples"] > 0
    assert receipt["packetsWithSkipOrDiscard"] >= 1
    assert receipt["skipSamplesTotal"] >= receipt["firstPackets"][0]["skipSamples"]
    assert receipt["withoutEditList"]["firstPacket"]["pts"] == 0
    assert receipt["durationTs"] == receipt["packetDurationSamples48k"]
    assert receipt["meterSamples192k"] == receipt["meterSamples48k"] * 4
    assert receipt["meterRemainder192k"] == 0
    delta = receipt["meterSamples48k"] - receipt["durationTs"]
    assert receipt["meterDeltaFromPacketDuration48k"] == delta
    if injected:
        assert delta == -1
    if natural_short:
        assert delta < 0
    assert receipt["timelineSamples48k"] == frames * 2_000
    assert receipt["nativePcmSamples48k"] == pcm_samples
    assert receipt["nativePcmDeltaFromTimeline48k"] == pcm_samples - frames * 2_000
    assert str(tmp_path) not in json.dumps(receipt)


def test_dynamic_loudnorm_correction_preserves_aac_timeline(root, tmp_path):
    from baloot_platform.video import audio_postprocess

    ffmpeg = media_validation.media_tool(root, "ffmpeg", system_only=True)
    ffprobe = media_validation.media_tool(root, "ffprobe", system_only=True)
    video = tmp_path / "synthetic-replay.mp4"
    fps, seconds, sample_rate = 30, 44, 48_000
    media_validation.run_media_command(
        [
            str(ffmpeg), "-v", "error", "-f", "lavfi", "-i",
            f"color=size=32x64:rate={fps}:duration={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            str(video),
        ],
        check=True, capture_output=True, timeout=30,
    )

    # Sparse replay Foley makes the initial AAC true peak too high for a bounded gain.
    seats = ("north", "west", "south", "east")
    leader = "east"
    tricks = []
    for winner in ("east", "east", "west", "west", "south", "west", "east", "west"):
        start = seats.index(leader)
        plays = [{"seat": seat} for seat in seats[start:] + seats[:start]]
        tricks.append({"winner": winner, "plays": plays})
        leader = winner
    bundle = SimpleNamespace(verify=lambda: True, bundle_sha256="a" * 64, value={
        "render": {"fps": fps, "width": 32, "height": 64, "audio_rate": sample_rate},
        "identity": {"gameSerial": "aac-test"},
        "presentation": {"audio": {
            "enabled": True, "reveal_chime": True, "foley": True, "countdown": True,
            "table_foley": True, "target_lufs": -18, "normalization_true_peak_dbtp": -2.5,
        }},
        "timeline": {"totalFrames": fps * seconds, "segments": [
            {"stage": stage, "startFrame": start, "durationFrames": length}
            for stage, start, length in (
                ("replay", 243, 648), ("question", 891, 70), ("reveal", 971, 48),
                ("continuation", 1019, 216), ("outcome", 1240, 80),
            )
        ]},
        "scenes": [{"stage": "continuation", "layers": [{
            "id": "public-lifecycle", "content": {
                "pauseBeforePlayIndex": 24, "completedTricks": tricks,
            },
        }]}],
    })
    result = audio_postprocess.finish_remotion_audio(video, bundle, repository_root=root)
    corrections = result["postEncodeCorrections"]
    assert [(step["attempt"], step["kind"]) for step in corrections] == [(1, "dynamic_loudnorm")]
    assert result["sourceVideoStreamSha256"] == result["outputVideoStreamSha256"]
    loudness = result["loudness"]
    assert media_validation.loudness_within_limits(loudness)

    probe = media_validation.run_media_command(
        [
            str(ffprobe), "-v", "error", "-select_streams", "a:0",
            "-show_entries",
            "stream=start_pts,duration_ts,time_base:packet=pts,dts,duration:"
            "packet_side_data=skip_samples,discard_padding",
            "-of", "json", str(video),
        ],
        check=True, capture_output=True, timeout=30,
    )
    parsed = json.loads(probe.stdout)
    (stream,) = parsed["streams"]
    packets = parsed["packets"]
    assert stream["start_pts"] == 0 and stream["time_base"] == f"1/{sample_rate}"
    assert len(packets) == loudness["audioPackets"]
    aac_frame_samples = 1024
    for index, packet in enumerate(packets):
        expected_pts = (index - 1) * aac_frame_samples
        assert packet["pts"] == packet["dts"] == expected_pts, f"AAC packet {index} is discontinuous"
        assert 0 < packet["duration"] <= aac_frame_samples
        if index < len(packets) - 1:
            assert packet["duration"] == aac_frame_samples
    assert packets[0]["side_data_list"] == [{"skip_samples": aac_frame_samples, "discard_padding": 0}]
    assert not any(packet.get("side_data_list") for packet in packets[1:])
    duration = stream["duration_ts"]
    assert duration == packets[-1]["pts"] + packets[-1]["duration"]
    decoded = loudness["decodedSamplesPerChannel"]
    assert decoded == (len(packets) - 1) * aac_frame_samples
    assert seconds * sample_rate <= duration <= decoded < seconds * sample_rate + aac_frame_samples

    # Keep the declared timeline while dropping an interior AAC packet.
    shortened = tmp_path / "missing-aac-samples.mp4"
    media_validation.run_media_command(
        [
            str(ffmpeg), "-v", "error", "-i", str(video), "-map", "0", "-c", "copy",
            "-bsf:a", "noise=drop='eq(n,100)'", str(shortened),
        ],
        check=True, capture_output=True, timeout=30,
    )
    with pytest.raises(media_validation.EncodedLoudnessError) as error:
        media_validation.probe_encoded_loudness(shortened, ffmpeg=ffmpeg, ffprobe=ffprobe)
    assert error.value.code == "encoded_meter_decode_short"
    assert error.value.meter_packets == (len(packets) - 1, duration)
