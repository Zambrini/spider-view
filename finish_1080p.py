#!/usr/bin/env python3
"""Render and finish only the 1920 x 1080, 60 fps edition of Silk."""
import argparse
import os
from pathlib import Path
import wave
import render as film

HD = dict(film.MASTER, width=1920, temporal=19)
FPS = HD['fps']
COUNT = film.SECONDS * FPS
END_OF_ORIGINAL = 1176
OVERLAP = 30
SOUND = Path('work/Silk.wav')
FLAGS = 'lanczos+accurate_rnd+full_chroma_int'


def frame(folder, n):
    return folder / f'{n:04d}.png'


def layout():
    # The original sequence is a read-only cache. Neither this script nor
    # the render workers it launches write to that directory.
    original = film.render_dir(film.MASTER)
    native = film.render_dir(HD)
    cut = 0
    while cut < END_OF_ORIGINAL and film.check_frame(frame(original, cut), film.MASTER):
        cut += 1
    if cut < OVERLAP + 1:
        cut = 0
    return original, native, cut, max(0, cut - OVERLAP)


def plates(folder, start, stop):
    return ['-threads', 3, '-framerate', FPS, '-start_number', start,
            '-t', f'{(stop-start)/FPS:.9f}', '-i', folder / '%04d.png']


def pictures(original, native, cut, start, first=0, stop=COUNT):
    # Both sources refer to the same instants. The weights change only the
    # proportion of downsampled vs. native RGB at a given instant.
    rgb = f'format=gbrp16le,setsar=1,settb=1/{FPS},setpts=N'
    if cut:
        assert 0 <= first < start < cut < stop <= COUNT
        inputs = plates(original, first, cut) + plates(native, start, stop)
        seconds = (cut - start - 1) / FPS
        offset = (start - first) / FPS
        graph = (f'[0:v]scale=1920:1080:flags={FLAGS}:in_range=full:out_range=full,{rgb}[hi];'
                 f'[1:v]{rgb}[hd];'
                 f'[hi][hd]xfade=transition=custom:duration={seconds:.9f}:offset={offset:.9f}:'
                 "expr='A*P*P*(3-2*P)+B*(1-P*P*(3-2*P))'[rgb]")
    else:
        inputs = plates(native, first, stop)
        graph = f'[0:v]{rgb}[rgb]'
    return inputs, graph


def yuv(graph):
    return (graph + f';[rgb]scale=1920:1080:flags={FLAGS}:in_range=full:out_range=tv:'
            'out_color_matrix=bt709,format=yuv420p,setsar=1,'
            'setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[out]')


def encode(original, native, cut, start, output):
    missing = [n for n in range(start, COUNT) if not film.check_frame(frame(native, n), HD)]
    if missing:
        raise ValueError(f'{len(missing)} missing HD pictures, starting at {missing[0]}')
    with wave.open(str(SOUND)) as pcm:
        if (pcm.getnchannels(), pcm.getframerate(), pcm.getnframes()) != (2, 48000, 1440000):
            raise ValueError('Expected 30 seconds of stereo, 48 kHz audio')
    if output.exists():
        raise FileExistsError(f'{output} exists. Choose another path with --output.')
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(f'.{os.getpid()}.writing.mp4')
    inputs, graph = pictures(original, native, cut, start)
    audio_index = 2 if cut else 1
    film.run('ffmpeg', '-hide_banner', '-nostdin', '-n', '-xerror', '-loglevel', 'warning',
             '-stats', '-stats_period', 10, '-filter_complex_threads', 4,
             *inputs, '-i', SOUND, '-filter_complex', yuv(graph), '-map', '[out]',
             '-map', f'{audio_index}:a:0', '-fps_mode', 'cfr', '-r', FPS, '-t', film.SECONDS,
             '-c:v', 'libx264', '-threads', min(os.cpu_count() or 1, 8), '-preset', 'slower',
             '-crf', 15, '-tune', 'film',
             '-x264-params', 'rc-lookahead=36:ref=4:colorprim=bt709:transfer=bt709:colormatrix=bt709',
             '-pix_fmt', 'yuv420p', '-profile:v', 'high', '-colorspace', 'bt709',
             '-color_trc', 'bt709', '-color_primaries', 'bt709', '-color_range', 'tv',
             '-g', 2*FPS, '-c:a', 'aac', '-b:a', '256k', '-ar', 48000,
             '-movflags', '+faststart', '-video_track_timescale', 60000,
             '-metadata', 'title=Silk', tmp)
    film.probe(tmp, HD['width'], FPS)
    film.run('python3', 'review/verify.py', '--width', HD['width'], tmp)
    tmp.rename(output)
    print(f'Finished {output}', flush=True)


def main():
    os.chdir(film.ROOT)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('stage', nargs='?', choices=['all', 'frames', 'encode', 'path'], default='all')
    ap.add_argument('--jobs', type=int, default=min(4, max(1, (os.cpu_count() or 1)//4)))
    ap.add_argument('--threads', type=int, default=None)
    ap.add_argument('--output', type=Path, default=Path('Silk_1080p.mp4'))
    args = ap.parse_args()
    if args.jobs < 1 or (args.threads is not None and args.threads < 1):
        ap.error('Expected positive job and thread counts')
    threads = args.threads or max(1, min(6, (os.cpu_count() or 1)//args.jobs))
    original, native, cut, start = layout()
    if args.stage == 'path':
        print(native)
        return
    print(f'{cut} previously rendered source frames. Native HD frames {start} to {COUNT-1}.', flush=True)
    if args.stage in ('all', 'frames'):
        film.frames(HD, native, args.jobs, threads, start, COUNT)
    if args.stage in ('all', 'encode'):
        if not SOUND.exists():
            film.sound()
        encode(original, native, cut, start, args.output)


if __name__ == '__main__':
    main()
