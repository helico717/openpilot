"""One bounded offroad capture session. Binary stdout belongs to the agent."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[5]
sys.path[:0] = [str(ROOT), str(ROOT / 'pydeps')]

from .protocol import MAX_PAYLOAD, encode_frame
from .media import NalFrameAssembler
from .probe import active_camera_processes, require_offroad, stop_owned, param_bool
from .compatibility import require_runtime


MAX_ALLOWED_SECONDS = 72000  # 20 hours hard safety cap
ALL_CAMERA_SOCKETS = {
    'wide': 'livestreamWideRoadEncodeData',
    'road': 'livestreamRoadEncodeData',
    'driver': 'livestreamDriverEncodeData',
}


NO_IR_FLAG_PATH = Path('/tmp/carrot-ha-no-ir')


def run(session_id, *, max_seconds=300, cameras=('wide', 'road', 'driver'), no_ir=False):
    from openpilot.common.params import Params
    from openpilot.cereal import messaging

    max_seconds = max(30, min(int(max_seconds), MAX_ALLOWED_SECONDS))
    selected = tuple(c for c in dict.fromkeys(cameras) if c in ALL_CAMERA_SOCKETS) or ('wide', 'driver')

    params = Params()
    require_offroad(params)
    if params.get_bool('IsTakingSnapshot') or active_camera_processes():
        raise RuntimeError('Camera already in use')
    original = params.get('IsTakingSnapshot')
    if original is not None and param_bool(original) is None:
        raise RuntimeError('Unknown camera ownership flag')
    lease = {'last': time.monotonic(), 'stopped': False}

    def controls():
        try:
            for line in sys.stdin:
                if line.strip() == 'renew':
                    lease['last'] = time.monotonic()
                else:
                    break
        finally:
            lease['stopped'] = True

    threading.Thread(target=controls, daemon=True).start()
    def interrupted(signum, frame):
        raise RuntimeError('Capture interrupted')
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
        signal.signal(sig, interrupted)
    children, sockets, muxes = [], [], {}
    flag_owned = False
    no_ir_owned = False
    started = time.monotonic()
    # Nonblocking writes avoid holding cameras open when HA stops reading.
    os.set_blocking(sys.stdout.fileno(), False)
    pending = bytearray()
    last_progress = time.monotonic()
    try:
        poller = messaging.Poller()
        names = {ALL_CAMERA_SOCKETS[c]: c for c in selected}
        # H.264 delta frames depend on earlier frames. Conflation can discard
        # both the bootstrap keyframe and reference frames during scheduling
        # delays; only decoded display frames may safely be conflated.
        sockets = [messaging.sub_sock(name, poller=poller, conflate=False) for name in names]
        muxes = {name: NalFrameAssembler(name) for name in names.values()}
        require_offroad(params)
        if active_camera_processes() or params.get_bool('IsTakingSnapshot'):
            raise RuntimeError('Camera became busy')
        params.put_bool('IsTakingSnapshot', True)
        flag_owned = True
        if no_ir:
            NO_IR_FLAG_PATH.write_text('1\n')
            no_ir_owned = True
        signal.alarm(max_seconds + 5)
        time.sleep(2)
        require_offroad(params)
        if active_camera_processes():
            raise RuntimeError('Another camera owner started')
        environment = dict(os.environ, STREAM_BITRATE='600000')
        for relative, arguments in (('system/camerad/camerad', []),
                                    ('system/loggerd/encoderd', ['--stream'])):
            require_offroad(params)
            binary = ROOT / 'openpilot' / relative
            children.append(subprocess.Popen(
                ['/usr/bin/timeout', '--signal=INT', '--kill-after=3s', f'{max_seconds + 10}s', str(binary), *arguments],
                cwd=binary.parent, env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
        seen = {}
        dropping_until_key = set()
        while not lease['stopped'] and time.monotonic() - started < max_seconds:
            require_offroad(params)
            now = time.monotonic()
            if now - lease['last'] >= 12:
                raise RuntimeError('Camera lease expired')
            if any(child.poll() is not None for child in children):
                raise RuntimeError('Camera process exited')
            for sock in poller.poll(50):
                event = messaging.recv_one_or_none(sock)
                if event is None or event.which() not in names:
                    continue
                camera = names[event.which()]
                packet = getattr(event, event.which())
                sof_ns = int(packet.idx.timestampSof)
                is_key = bool(packet.idx.flags & 1) if hasattr(packet.idx, 'flags') else False
                has_header = bool(packet.header)
                is_keyframe = bool(is_key or has_header)
                # Under transient cellular congestion, drop delta frames cleanly until next keyframe.
                if len(pending) > 1024 * 1024:
                    if not is_keyframe:
                        dropping_until_key.add(camera)
                        continue
                if camera in dropping_until_key:
                    if not is_keyframe:
                        continue
                    dropping_until_key.discard(camera)
                wire = muxes[camera].process(bytes(packet.header), bytes(packet.data), sof_ns, is_key=is_key)
                if wire:
                    seen[camera] = now
                    pending.extend(struct.pack('!I', len(wire)))
                    pending.extend(wire)
            if len(pending) > 3 * 1024 * 1024:
                raise RuntimeError('Camera consumer too slow')
            if pending:
                try:
                    written = os.write(sys.stdout.fileno(), pending)
                    del pending[:written]
                    last_progress = now
                except BlockingIOError:
                    if now - last_progress > 8:
                        raise RuntimeError('Camera output blocked')
            else:
                last_progress = now
            min_seen = min(2, len(names))
            if now - started > 20 and (len(seen) < min_seen or any(now - value > 10 for value in seen.values())):
                raise RuntimeError('Camera frames unavailable')
    finally:
        signal.alarm(0)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        errors = []
        for child in reversed(children):
            try:
                stop_owned(child)
            except Exception:
                errors.append('process_cleanup_failed')
        for sock in sockets:
            with __import__('contextlib').suppress(Exception):
                if hasattr(sock, 'close'):
                    sock.close()
        sockets.clear()
        if no_ir_owned:
            with __import__('contextlib').suppress(OSError):
                NO_IR_FLAG_PATH.unlink()
        if flag_owned:
            try:
                if param_bool(params.get('IsTakingSnapshot')) is True:
                    if original is None:
                        params.remove('IsTakingSnapshot')
                    else:
                        params.put_bool('IsTakingSnapshot', param_bool(original))
            except Exception:
                errors.append('flag_cleanup_failed')
        for mux in muxes.values():
            with __import__('contextlib').suppress(Exception):
                mux.close()
        if errors:
            raise RuntimeError('Capture cleanup incomplete')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--session', required=True)
    parser.add_argument('--max-seconds', type=int, default=300)
    parser.add_argument('--cameras', default='wide,road,driver')
    parser.add_argument('--no-ir', action='store_true')
    args = parser.parse_args()
    import uuid
    uuid.UUID(args.session)
    if not 30 <= args.max_seconds <= MAX_ALLOWED_SECONDS:
        raise ValueError('Invalid max_seconds')
    cameras = tuple(c.strip() for c in args.cameras.split(',') if c.strip())
    if not cameras or any(c not in ALL_CAMERA_SOCKETS for c in cameras):
        raise ValueError('Invalid cameras')
    require_runtime(ROOT)
    with open('/tmp/carrot-camera-smoke.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args.session, max_seconds=args.max_seconds, cameras=cameras, no_ir=args.no_ir)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # No URLs, credentials, images or arbitrary server text in this log.
        print(f'capture stopped: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
        sys.exit(1)
