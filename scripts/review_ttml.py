"""Read-only listening and translation review. All times are in milliseconds."""
import argparse
import json
import math
import re
import struct
import wave
from bisect import bisect_right
from collections import Counter, defaultdict
from pathlib import Path

import ttml_tools as ttml


def flatten(model):
    """Expose both the player's 1-based row number and the TTML parent key."""
    result = []
    for main in model['lines']:
        for index, voice in enumerate([main, *main['backgrounds']]):
            result.append(dict(voice, number=len(result)+1, key=main['id'], background=index,
                               agent=voice['agent'] or main['agent']))
    return result


def repeats(text):
    """Detect an exact repeated phrase or a run of chopped Latin syllables."""
    tokens = re.findall(r"[a-z]+(?:['’][a-z]+)*", text.lower())
    for width in range(1, len(tokens)//2+1):
        count, remainder = divmod(len(tokens), width)
        if not remainder and tokens[:width]*count == tokens:
            return count
    parts = re.split(r'[-‐‑–—]', text.strip().lower().split(' ', 1)[0].rstrip('….'))
    if len(parts) < 3 or not parts[1] or not re.fullmatch('[a-z]+', parts[1]):
        return 0
    chunk = parts[1]
    # A long leading word may be looping only its final syllable.
    if not parts[0].endswith(chunk):
        return 0
    run = 1
    for part in parts[1:]:
        if not part.startswith(chunk):
            break
        run += 1
    return run if run >= 3 else 0


def check_translation(row, emit):
    source = row['text'].strip()
    count = repeats(source)
    for lang, text in row['translations'].items():
        if not lang.lower().startswith('zh'):
            continue
        text = text.strip()
        if text.endswith(('，', '。', ',')):
            emit(row, 'translation_punctuation', language=lang)
        if count >= 2 and text:
            # A cue for a human, not a rule that translations must be literal.
            runs = re.findall(r'[\u3400-\u9fff]+', text)
            chars = ''.join(runs)
            if not chars:
                continue
            if count == 2:
                if len(runs) >= 2 or (len(chars) % 2 == 0 and chars[:len(chars)//2]*2 == chars):
                    continue
            elif max(Counter(chars).values()) >= count:
                continue
            emit(row, 'repeat_translation', language=lang, sourcePulses=count)


def read_pcm(handle, start, stop):
    handle.setpos(start)
    samples = handle.readframes(stop-start)
    return [x[0] for x in struct.iter_unpack('<h', samples)]


def tail_evidence(handle, end, stop, ending):
    """Rank high-frequency releases and sustained energy after a timed unit."""
    if stop-end < 80 or end < 120:
        return None
    stop = min(stop, end+320)
    x = read_pcm(handle, (end-120)*16, stop*16)
    frame = 320  # 20 ms
    def energy(a):
        return 10*math.log10(1+sum(v*v for v in a)/len(a))
    bands = []
    for j in range(0, len(x)-frame+1, frame):
        a = x[j:j+frame]
        diff = [a[k]-2*a[k-1]+a[k-2] for k in range(2, frame)]
        bands.append((energy(a), energy(diff)))
    if len(bands) < 10:
        return None
    full, high = zip(*bands)
    before = max(full[:6])
    upper = sorted(high[:6])[2]
    # Require multiple frames. Isolated clicks and trailing digital silence are common.
    release = max(min(pair) for pair in zip(high[6:], high[7:]))
    sustain = min(full[6:10])
    sibilant = re.search(r"(ch|sh|s|z|ce|se|ve|ge|x|th)\W*$", ending, re.I)
    if release >= 36 and release-upper >= (3 if sibilant else 6):
        return 'tail_consonant', round(release-upper, 1)
    # Affricates may have a closure near the cut before the delayed burst.
    if re.search(r"(ch|dge)\W*$", ending, re.I) and len(high) >= 14:
        burst = max(min(x, y) for x, y in zip(high[9:16], high[10:17]))
        rise = burst - min(high[4:9])
        if burst >= max(40, upper-1) and rise >= 4:
            return 'tail_release', round(rise, 1)
    if sustain >= 40 and sustain >= before-6:
        return 'tail_energy', round(sustain-before, 1)
    return None


def review(path, vocals=None):
    model, checks = ttml.inspect(path)
    rows = flatten(model)
    items = []
    by_key = {}
    repeated = defaultdict(list)
    for row in rows:
        if not row['background']:
            by_key[row['key']] = row
        repeated[row['text'].strip().casefold()].append(row['number'])

    def emit(row, code, **extra):
        units = row['units']
        peers = repeated[row['text'].strip().casefold()]
        if len(peers) > 1:
            extra['sameTextRows'] = peers
        items.append(dict(code=code, row=row['number'], key=row['key'], background=row['background'],
                          agent=row['agent'], startMs=units[0]['start'] if units else row.get('start'),
                          endMs=units[-1]['end'] if units else row.get('end'),
                          ending=row['text'].strip()[-35:], **extra))

    for row in rows:
        check_translation(row, emit)
        if row['units'] and row['background']:
            if (row['start'], row['end']) != (row['units'][0]['start'], row['units'][-1]['end']):
                emit(row, 'background_bounds')
    for line in model['lines']:
        units = [u for part in [line, *line['backgrounds']] for u in part['units']]
        if units and (min(u['start'] for u in units), max(u['end'] for u in units)) != (line['start'], line['end']):
            emit(by_key[line['id']], 'line_bounds')

    if vocals:
        with wave.open(str(vocals), 'rb') as handle:
            if (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) != (16000, 1, 2):
                raise ValueError('Use mono, signed 16-bit PCM WAV at 16000 Hz')
            duration = handle.getnframes()//16
            spans = sorted((u['start'], u['end']) for row in rows for u in row['units'])
            starts = [a for a, _ in spans]
            latest = []
            for _, b in spans:
                latest.append(max(latest[-1], b) if latest else b)
            if spans and max(b for _, b in spans) > duration+1:
                raise ValueError('Vocal file ends before the last timed unit')
            for row in rows:
                if not row['units']:
                    continue
                end = row['units'][-1]['end']
                # Another voice can mask the release. Do not attribute its energy to this one.
                pos = bisect_right(starts, end-1)
                if pos and latest[pos-1] > end:
                    emit(row, 'overlapping_voice')
                    continue
                stop = min(end+320, duration, starts[pos]-20 if pos < len(starts) else duration)
                evidence = tail_evidence(handle, end, stop, row['text'])
                if evidence:
                    emit(row, evidence[0], relativeDb=evidence[1], inspectUntilMs=stop)
    return dict(structure=checks, rows=len(rows), audioChecked=bool(vocals),
                counts=dict(Counter(x['code'] for x in items)), candidates=items)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path)
    parser.add_argument('--vocals', type=Path, help='Local aligned 16 kHz mono PCM16 vocal WAV')
    parser.add_argument('--report', type=Path, help='Full JSON output (new file)')
    parser.add_argument('--limit', type=int, default=10, help='Maximum candidates printed')
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    if args.limit < 0:
        parser.error('limit must be nonnegative')
    data = review(args.file, args.vocals)
    if args.report:
        if any(args.report.resolve() == p.resolve() or
               (args.report.exists() and args.report.samefile(p)) for p in (args.file, args.vocals) if p):
            parser.error('Report must not overwrite an input')
        args.report.parent.mkdir(exist_ok=True, parents=True)
        with args.report.open('w' if args.force else 'x', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
    data['candidates'] = data['candidates'][:args.limit]
    for field in ('warnings', 'errors'):
        values = data['structure'][field]
        data['structure'][field + 'Total'] = len(values)
        data['structure'][field] = values[:args.limit]
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if data['structure']['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
