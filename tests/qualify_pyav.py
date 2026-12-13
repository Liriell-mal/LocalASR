"""Opt-in normal media checks; requires the exact separately approved runtime.

No malformed inputs, vulnerability reproduction, model downloads or benchmarks.
Run with the configured interpreter: python -I -B -S tests/qualify_pyav.py --output <new-directory>
Optionally supply a synthetic --speech-wav to produce fixtures for integration.
"""
import argparse
import hashlib
import json
import math
import sys
import wave
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--speech-wav', type=Path)
    parser.add_argument('--multichannel', action='store_true',
                        help='Use one valid six-channel film-order MOV fixture instead of four stereo fixtures')
    args = parser.parse_args()
    from app.config import offline, settings
    from app.security import enable_reviewed_imports
    from app.worker import deny_network
    offline()
    sys.addaudithook(deny_network)
    enable_reviewed_imports()  # Must fail before importing av if approval is absent.
    if Path(sys.executable).resolve() != Path(settings()['python']).resolve():
        raise PermissionError('CONFIGURED_INTERPRETER_REQUIRED')
    import av
    import numpy as np
    from app.decoder import decode_media
    assert av.__version__ == '18.1.1'
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    rate = 48000
    if args.speech_wav:
        with args.speech_wav.open('rb') as stream:
            audio, _ = decode_media(stream, out/'speech-reference.wav', 45)
        # Preserve timing while changing sample rate with a simple deterministic fixture interpolator.
        signal = np.interp(np.arange(len(audio)*3)/3, np.arange(len(audio)), audio).astype(np.float32)
        fixture_kind = 'original synthetic speech supplied by operator'
    else:
        t = np.arange(rate*3, dtype=np.float64)/rate
        signal = (0.15*np.sin(2*math.pi*440*t)).astype(np.float32)
        fixture_kind = 'generated 440 Hz tone; not linguistic ASR qualification'
    assert 0 < len(signal) <= 45*rate and np.isfinite(signal).all()
    signal = np.clip(signal, -.9, .9)
    if args.multichannel:
        signal = signal * .2  # Avoid downmix clipping with six identical fixture channels.
    duration = len(signal)/rate
    reference = np.round(signal[::3]*32767).astype('<i2').astype(np.float32)/32768
    specs = [('ordinary.wav', 'wav', 'pcm_s16le', 'stereo'),
             ('ordinary.mp3', 'mp3', 'libmp3lame', 'stereo'),
             ('ordinary.mp4', 'mp4', 'aac', 'stereo'),
             ('ordinary.mov', 'mov', 'pcm_s16le', 'stereo')]
    if args.multichannel:
        specs = [('film-order.mov', 'mov', 'pcm_s16le', 'FL+FC+FR+BL+BR+LFE')]
    results = []
    for filename, container_format, codec, layout in specs:
        target = out/filename
        with av.open(str(target), 'w', format=container_format) as container:
            stream = container.add_stream(codec, rate=rate)
            stream.layout = layout
            channel_count = len(stream.layout.channels)
            stream.bit_rate = 192000
            resampler = av.AudioResampler(format=stream.codec_context.format.name, layout=layout, rate=rate)
            for start in range(0, len(signal), 1024):
                chunk = signal[start:start+1024]
                frame = av.AudioFrame.from_ndarray(np.stack([chunk] * channel_count), format='fltp', layout=layout)
                frame.sample_rate = rate
                frame.pts = start
                frame.time_base = Fraction(1, rate)
                for converted in resampler.resample(frame):
                    for packet in stream.encode(converted):
                        container.mux(packet)
            for converted in resampler.resample(None):
                for packet in stream.encode(converted):
                    container.mux(packet)
            for packet in stream.encode(None):
                container.mux(packet)
        before, mtime = sha(target), target.stat().st_mtime_ns
        with target.open('rb') as handle:
            decoded, actual_duration = decode_media(handle, out/(filename+'.decoded.wav'), 60)
        assert sha(target) == before and target.stat().st_mtime_ns == mtime
        assert np.isfinite(decoded).all() and len(decoded) > 0
        assert abs(actual_duration-duration) <= .075
        shared = min(len(decoded), len(reference))
        # Resampling/downmixing can change gain; correlation verifies timing/content preservation.
        correlation = float(np.corrcoef(reference[:shared], decoded[:shared])[0, 1])
        assert correlation >= .98, (filename, correlation)
        with wave.open(str(out/(filename+'.decoded.wav')), 'rb') as wav:
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16000)
            assert wav.getnframes() == len(decoded)
        with av.open(str(target), 'r', options={'protocol_whitelist':'file,pipe'}) as container:
            input_channels = [channel.name for channel in container.streams.audio[0].layout.channels]
            if args.multichannel:
                assert input_channels == ['FL', 'FC', 'FR', 'BL', 'BR', 'LFE'], input_channels
            frames = list(container.decode(audio=0))
            stamps = [float(f.pts*f.time_base) for f in frames if f.pts is not None]
            assert stamps and all(b >= a for a,b in zip(stamps, stamps[1:]))
        results.append({'file': filename, 'sha256': before, 'duration_seconds': actual_duration,
            'duration_error_seconds': abs(actual_duration-duration), 'correlation': correlation,
            'samples': len(decoded), 'input_channels': input_channels,
            'frame_timestamps_monotonic': True, 'source_unchanged': True})
    result = {'passed': True, 'pyav': av.__version__, 'library_versions': av.library_versions,
        'fixture_kind': fixture_kind, 'expected_duration_seconds': duration,
        'normal_media_formats': results, 'vulnerability_or_exploit_tests': False,
        'external_ffmpeg_used': False}
    (out/'results.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
