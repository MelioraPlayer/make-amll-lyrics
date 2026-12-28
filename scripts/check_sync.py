"""Compare local authorized recordings at multiple positions without retiming."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import wave

RATE = 16000
# These are listening triage defaults, not AMLL submission requirements.
WINDOW = RATE * 3
SEARCH = RATE * 2


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read(handle, start, frames):
    import numpy as np
    handle.setpos(start)
    data = np.frombuffer(handle.readframes(frames), dtype='<i2')
    if len(data) != frames:
        raise ValueError('Incomplete PCM data')
    return data.astype(np.float64) / 32768


def match(x, y, nominal):
    """Normalized correlation at every valid offset, removing local DC bias."""
    import numpy as np
    x -= x.mean()
    norm = np.linalg.norm(x)
    if norm < 0.001 * math.sqrt(len(x)):
        return {'status': 'quiet'}
    size = 1 << (len(x)+len(y)-2).bit_length()
    convolution = np.fft.irfft(np.fft.rfft(y, size)*np.fft.rfft(x[::-1], size), size)
    cross = convolution[len(x)-1:len(y)]

    def rolling_sum(a):
        c = np.cumsum(np.r_[0., a])
        return c[len(x):] - c[:-len(x)]

    energy = rolling_sum(y*y) - rolling_sum(y)**2/len(x)
    # Polarity reversal does not move a timestamp.
    scores = np.abs(cross)/(norm*np.sqrt(np.maximum(energy, 1e-12)))
    scores[energy < len(x)*1e-6] = 0
    k = int(scores.argmax())
    peak = float(scores[k])
    rivals = scores[np.abs(np.arange(len(scores))-k) > RATE*.060]
    second = float(rivals.max(initial=0.))
    status = 'ok'
    if peak < .8:
        status = 'weak'
    elif peak-second < .06:
        status = 'ambiguous'
    return dict(status=status, offsetMs=(k-nominal)*1000/RATE,
                correlation=round(peak, 5), alternative=round(second, 5))


def compare(reference, candidate, tolerance=40, drift=25, dense=False):
    if not all(math.isfinite(v) and v >= 0 for v in (tolerance, drift)):
        raise ValueError('Tolerances must be finite and nonnegative')
    evidence = []
    with wave.open(str(reference), 'rb') as a, wave.open(str(candidate), 'rb') as b:
        for f in (a, b):
            if (f.getframerate(), f.getsampwidth(), f.getnchannels()) != (RATE, 2, 1):
                raise ValueError('Use mono 16 kHz PCM16 WAV inputs, without trimming silence')
        na, nb = a.getnframes(), b.getnframes()
        if min(na, nb) < WINDOW*3:
            raise ValueError('Need at least 9 seconds per recording')
        gap = (nb-na)*1000/RATE
        if dense:
            starts = [*range(0, na-WINDOW, WINDOW), na-WINDOW]
        else:
            starts = [round((na-WINDOW)*f) for f in (.03, .17, .33, .50, .67, .83, .97)]
        for start in starts:
            left, right = max(0, start-SEARCH), min(nb, start+WINDOW+SEARCH)
            row = {'referenceMs': round(start*1000/RATE)}
            if right-left < WINDOW:
                row['status'] = 'missing'
            else:
                row.update(match(read(a, start, WINDOW), read(b, left, right-left), start-left))
            evidence.append(row)
    offsets = [r['offsetMs'] for r in evidence if r['status'] == 'ok']
    spread = max(offsets)-min(offsets) if offsets else None
    reasons = []
    if abs(gap) > tolerance:
        reasons.append('duration')
    if len(offsets) != len(evidence):
        reasons.append('incomplete_evidence')
    if any(abs(offset) > tolerance for offset in offsets):
        reasons.append('offset')
    if spread is not None and spread > drift:
        reasons.append('drift')
    return dict(referenceSha256=digest(reference), candidateSha256=digest(candidate),
                durationDeltaMs=gap, spreadMs=spread, windows=evidence,
                coverage='full_windows' if dense else 'seven_samples',
                toleranceMs=tolerance, maxDriftMs=drift, reasons=reasons,
                verdict='review' if reasons else 'samples_aligned')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reference', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--tolerance-ms', type=float, default=40)
    parser.add_argument('--max-drift-ms', type=float, default=25)
    parser.add_argument('--dense', action='store_true', help='Cover the reference in consecutive 3 s windows')
    parser.add_argument('--report', type=Path, help='Save JSON to a new file')
    args = parser.parse_args()
    try:
        data = compare(args.reference, args.candidate, args.tolerance_ms, args.max_drift_ms, args.dense)
    except ImportError:
        parser.error('Install NumPy or use uv run --with numpy')
    except (ValueError, OSError, wave.Error, EOFError) as exc:
        parser.error(str(exc))
    text = json.dumps(data, indent=2)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        with args.report.open('x', encoding='utf-8') as output:
            output.write(text+'\n')
    if args.report:
        windows = data.pop('windows')
        data['windowsChecked'] = len(windows)
        data['report'] = str(args.report)
    print(json.dumps(data, indent=2))
    return 0 if data['verdict'] == 'samples_aligned' else 1


if __name__ == '__main__':
    raise SystemExit(main())
