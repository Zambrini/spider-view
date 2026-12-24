#!/usr/bin/env python3
"""Build the standalone procedural film. Python only coordinates local tools."""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parent
SECONDS = 30
MASTER = dict(width=3840, fps=60, quality=3, spatial=1, temporal=31, wing_samples=9,
              shutter=.305, wing_shutter=.92, depth=12)
DRAFT = dict(width=960, fps=30, quality=1, spatial=1, temporal=1, wing_samples=15,
             shutter=.32, wing_shutter=.59, depth=8)
ENV = {**os.environ, 'GOMP_SPINCOUNT': '800', 'OMP_DYNAMIC': 'false'}


def run(*args):
    subprocess.run(list(map(str, args)), check=True, env=ENV)


def render_dir(settings):
    # The score is independent of the RGB plates. Changes to the score
    # alone never invalidate a completed image sequence.
    signature = hashlib.sha256(json.dumps(settings, sort_keys=True).encode())
    for p in [Path('src/film.c'), *sorted(Path('src').glob('*.h'))]:
        signature.update(p.name.encode())
        signature.update(p.read_bytes())
    slug = 'preview' if settings == DRAFT else 'master'
    return Path('work') / f'{slug}-{signature.hexdigest()[:12]}'


def check_frame(p, cfg):
    """The C renderer only publishes complete frames by atomic rename."""
    try:
        with p.open('rb') as f:
            head = f.read(26)
            f.seek(-12, 2)
            last = f.read(12)
    except (FileNotFoundError, OSError):
        return False
    w = cfg['width']
    return (head[:8] == b'\x89PNG\r\n\x1a\n' and head[12:16] == b'IHDR'
            and head[16:] == struct.pack('>IIBB', w, w*9//16, 8 if cfg['depth']==8 else 16, 2)
            and last == b'\0\0\0\0IEND\xaeB`\x82')


def sequences(numbers, step):
    if not numbers:
        return
    begin = prev = numbers[0]
    for n in numbers[1:]:
        if n-prev != step:
            yield begin, prev
            begin = n
        prev = n
    yield begin, prev


def stamp(seconds):
    return str(datetime.timedelta(seconds=int(seconds)))


def frames(cfg, folder, jobs, threads, start, stop):
    run('make', 'film')
    folder.mkdir(exist_ok=True, parents=True)
    (folder / 'settings.json').write_text(json.dumps(cfg, indent=2)+'\n')
    valid = lambda i: check_frame(folder / f'{i:04d}.png', cfg)
    pending = [i for i in range(start, stop) if not valid(i)]
    total = len(pending)
    if not pending:
        print(f'All {stop-start} requested images are already complete', flush=True)
        return
    print(f'{total} frames to render into {folder} with {jobs} processes, {threads} threads each', flush=True)
    run('./film', '-cache', '-j', min(24, threads*jobs))
    cmd = ['./film', '-w', cfg['width'], '-fps', cfg['fps'], '-q', cfg['quality'],
           '-s', cfg['spatial'], '-j', threads, '-m', cfg['wing_samples'],
           '-n', cfg['temporal'], '-shutter', cfg['shutter'], '-wing', cfg['wing_shutter'],
           '-d', cfg['depth'], '-o', str(folder / '%04d.png'), '-step', jobs]
    begin = time.monotonic()
    lock = threading.Lock()
    stopped = threading.Event()
    complete = 0
    children = set()

    def worker(offset):
        nonlocal complete
        missing = [i for i in pending if i % jobs == offset]
        with (folder / f'render-{offset}.log').open('a', buffering=1) as log:
            for first, last in sequences(missing, jobs):
                with lock:
                    if stopped.is_set():
                        return
                    args = list(map(str, [*cmd, '-a', first, '-b', last]))
                    task = subprocess.Popen(args, env=ENV, stderr=subprocess.PIPE, text=True, bufsize=1)
                    children.add(task)
                try:
                    for line in task.stderr:
                        log.write(line)
                        m = re.match(r'frame (\d+)\s+', line)
                        if not m:
                            print(line.rstrip(), file=sys.stderr, flush=True)
                            continue
                        frame = int(m[1])
                        if not valid(frame):
                            raise OSError(f'Incomplete image {frame}')
                        with lock:
                            complete += 1
                            if complete == 1 or complete == total or complete % 10 == 0:
                                elapsed = time.monotonic()-begin
                                print(f'{complete:4d}/{total}  {complete/total:6.1%}  '
                                      f'elapsed {stamp(elapsed)}  last frame {frame:04d}', flush=True)
                    if task.wait() and not stopped.is_set():
                        raise RuntimeError(f'Image worker {offset} exited with {task.returncode}')
                finally:
                    if task.poll() is None:
                        task.terminate()
                        task.wait()
                    with lock:
                        children.discard(task)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        tasks = [pool.submit(worker, n) for n in range(jobs)]
        try:
            for task in concurrent.futures.as_completed(tasks):
                task.result()
        except BaseException:
            with lock:
                stopped.set()
                for child in children:
                    if child.poll() is None:
                        child.terminate()
            raise
    if any(not valid(i) for i in range(start, stop)):
        raise OSError('Some frames are missing, run the same command to resume')
    print('Completed and checked all requested image files.', flush=True)


def sound():
    run('make', 'sound')
    run('./sound', 'work/Silk.wav')


def probe(path, w, fps):
    info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams',
                                               '-show_format', '-of', 'json', str(path)]))
    video, audio = info['streams']
    if (video['width'] != w or video['height'] != w*9//16
            or video.get('sample_aspect_ratio') != '1:1'
            or video.get('display_aspect_ratio') != '16:9'
            or int(video['nb_frames']) != fps*SECONDS or video['avg_frame_rate'] != f'{fps}/1'
            or audio['channels'] != 2 or audio['sample_rate'] != '48000'
            or any(float(a['duration']) != SECONDS for a in (video, audio, info['format']))):
        raise ValueError(f'Unexpected stream properties in {path}')
    print('Verified', path.name, video['width'], video['height'],
          video['nb_frames'], 'frames', audio['sample_rate'], 'Hz', audio['channels'], 'channels', flush=True)


def export(cfg, folder, w, crf, output, encoder_threads):
    fps = cfg['fps']
    missing = [i for i in range(SECONDS*fps) if not check_frame(folder / f'{i:04d}.png', cfg)]
    if missing:
        raise RuntimeError(f'{len(missing)} missing frames in {folder}')
    target = Path(output)
    intermediate = target.with_suffix('.writing.mp4')
    filt = (f'scale={w}:{w*9//16}:flags=lanczos+accurate_rnd+full_chroma_int'
            ':in_range=full:out_range=tv:out_color_matrix=bt709,setsar=1,format=yuv420p,'
            'setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv')
    # Constrain the queue of decoded 48-bit RGB plates. At UHD each occupies
    # nearly 50 MB before the 4:2:0 conversion and encoder lookahead.
    run('ffmpeg', '-hide_banner', '-loglevel', 'warning', '-nostdin', '-stats', '-y',
        '-stats_period', 5, '-xerror', '-filter_threads', '3',
        '-threads', '3', '-framerate', fps, '-start_number', 0, '-i', folder / '%04d.png',
        '-i', 'work/Silk.wav', '-map', '0:v:0', '-map', '1:a:0', '-t', SECONDS,
        '-vf', filt, '-fps_mode', 'cfr', '-c:v', 'libx264', '-threads', encoder_threads,
        '-preset', 'medium' if cfg==DRAFT else 'slower', '-crf', crf, '-pix_fmt', 'yuv420p',
        '-x264-params', 'rc-lookahead=24:ref=4:colorprim=bt709:transfer=bt709:colormatrix=bt709',
        '-profile:v', 'high', '-tune', 'film', '-colorspace', 'bt709', '-color_trc', 'bt709',
        '-color_primaries', 'bt709', '-color_range', 'tv', '-g', 2*fps, '-c:a', 'aac',
        '-b:a', '256k', '-ar', 48000, '-movflags', '+faststart', '-video_track_timescale', 60000,
        '-metadata', 'title=Silk', intermediate)
    probe(intermediate, w, fps)
    intermediate.replace(target)


def main():
    os.chdir(ROOT)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('stage', nargs='?', choices=['all', 'frames', 'sound', 'encode', 'path'], default='all')
    ap.add_argument('--draft', action='store_true', help='960 x 540, 30 fps for quick review')
    ap.add_argument('--jobs', type=int, default=None, help='concurrent render processes')
    ap.add_argument('--threads', type=int, default=None, help='OpenMP threads per process')
    ap.add_argument('--start', type=int, default=0, help='first frame for the frames stage')
    ap.add_argument('--stop', type=int, default=None, help='exclusive limit for the frames stage')
    ap.add_argument('--version', choices=['both', '4k', '1080p'], default='both')
    args = ap.parse_args()
    cfg = DRAFT if args.draft else MASTER
    folder = render_dir(cfg)
    if args.stage == 'path':
        print(folder)
        return
    if (args.start or args.stop is not None) and args.stage != 'frames':
        ap.error('Ranges require the frames stage')
    if args.stop is None:
        args.stop = SECONDS*cfg['fps']
    if not 0 <= args.start < args.stop <= SECONDS*cfg['fps']:
        ap.error('Invalid range')
    cpu = os.cpu_count() or 1
    jobs = args.jobs if args.jobs is not None else max(1, min(4, cpu//4))
    threads = args.threads if args.threads is not None else max(1, min(6, cpu//jobs)) if jobs>0 else 1
    if min(jobs, threads) <= 0:
        ap.error('Positive job and thread counts are required')
    Path('work').mkdir(exist_ok=True)
    if args.stage in ('sound','all'):
        sound()
    if args.stage in ('frames','all'):
        frames(cfg, folder, jobs, threads, args.start, args.stop)
    if args.stage in ('encode','all'):
        if args.draft:
            export(cfg, folder, 960, 17, 'work/preview.mp4', min(cpu, 16))
        else:
            if args.version in ('both','4k'):
                export(cfg, folder, 3840, 14, 'Silk_4K.mp4', min(cpu, 6))
            if args.version in ('both','1080p'):
                export(cfg, folder, 1920, 15, 'Silk_1080p.mp4', min(cpu, 6))


if __name__ == '__main__':
    main()
