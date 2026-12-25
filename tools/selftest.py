"""Run whole desktop sessions of the laser task with nobody at the keyboard.

    python tools/selftest.py                          # every preset, full length
    python tools/selftest.py --preset SLEPS_default --framing win
    python tools/selftest.py --max-block-frames 1200  # quick smoke run
    python tools/selftest.py --set allow_shield_adjustment=true

For each preset the task is copied to a scratch folder, configured and given
sequences by wizard.py's own functions, and started through the real main.py.
Nothing in this checkout (config.json, sequences/, data/) is read or written.

Replaced by stand-ins: the person (dialog answers, key events), the sound
output, the wait for the monitor's refresh, and the wall clock on instruction
screens. Everything else is the real task, PsychoPy and pyglet code.

With --realtime only the person is replaced: 60 frames per second, the normal
clock, and the real sound output at volume 0. A session then takes as long as with
a participant, and the time between frames is reported.

Exit code 0 only if every session ran to its last screen and saved one row per
frame. Python errors print a traceback, native crashes a faulthandler dump.

Windows is pinned to pyglet 1.4.11, other systems to 1.5.27. To run the Windows
version elsewhere, install it into a folder of its own and put that first:

    uv pip install --target /tmp/pyglet-1.4.11 pyglet==1.4.11
    PYTHONPATH=/tmp/pyglet-1.4.11 python tools/selftest.py

On Windows it needs a logged-in user (the screen may be locked) and a PC that
does not go to sleep: in standby, frames nearly stop.

On Linux the window opens on a private Xvfb (from PATH or $XVFB) unless
--display native is given.
"""
import argparse
import csv
import faulthandler
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import weakref
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


# ── parent process: prepare a scratch copy per preset, run, summarise ───────

PREPARE = """
import json, sys, wizard
wizard.prompt_yn = lambda *a, **k: False
cfg = wizard._read_laser_task_config()
preset = wizard._load_preset(wizard.PRESET_DIR / (sys.argv[1] + ".json"))
cfg = wizard._apply_preset(preset, cfg)
cfg.update(json.loads(sys.argv[2]))
wizard._write_laser_task_config(cfg)
sys.exit(0 if wizard.run_sequence_generation(cfg) else 1)
"""


def prepare(preset, overrides, work):
    skip = shutil.ignore_patterns("__pycache__", "config.json", ".preset_origin.json")
    for name in ("laserTask", "stimgen", "presets", "images"):
        shutil.copytree(REPO / name, work / name, ignore=skip)
    for name in ("main.py", "wizard.py", "offline.py"):
        shutil.copy(REPO / name, work / name)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "MPLBACKEND": "Agg"}
    done = subprocess.run(
        [sys.executable, "-c", PREPARE, preset, json.dumps(overrides)],
        cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace",
    )
    if done.returncode:
        raise RuntimeError(f"wizard could not set up {preset}:\n{done.stdout}\n{done.stderr}")


def start_xvfb():
    exe = os.environ.get("XVFB") or shutil.which("Xvfb")
    if not exe:
        sys.exit("Xvfb not found: install it, set $XVFB, or pass --display native.")
    read_fd, write_fd = os.pipe()
    proc = subprocess.Popen(
        [exe, "-displayfd", str(write_fd), "-screen", "0", "1920x1080x24", "-nolisten", "tcp"],
        pass_fds=[write_fd], stderr=subprocess.DEVNULL,
    )
    os.close(write_fd)
    with os.fdopen(read_fd) as fh:
        number = fh.readline().strip()
    if not number:
        sys.exit("Xvfb did not start.")
    return proc, f":{number}"


def session_env(work, display):
    """Fresh user profile, so no PsychoPy settings leak in or out."""
    home = work / "home"
    home.mkdir()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "HOME": str(home),
           "USERPROFILE": str(home), "APPDATA": str(home),
           "OPENBLAS_NUM_THREADS": "1"}     # threads only slow down 2x2 matrices
    if display:
        env.update(DISPLAY=display, QT_QPA_PLATFORM="xcb", LIBGL_ALWAYS_SOFTWARE="1")
        env.pop("WAYLAND_DISPLAY", None)
    return env


def main(args):
    presets = ([p.stem for p in sorted((REPO / "presets").glob("*.json"))]
               if args.preset == "all" else [args.preset])
    overrides = {"trigger_mode": args.trigger, "keyboard_backend": "ptb"}
    if args.realtime:
        overrides["tone_volume"] = 0.0
    for item in args.set:
        key, _, value = item.partition("=")
        try:
            overrides[key] = json.loads(value)
        except ValueError:
            overrides[key] = value

    xvfb = display = None
    if sys.platform.startswith("linux") and args.display == "auto":
        xvfb, display = start_xvfb()
    results = {}
    try:
        for preset in presets:
            print(f"\n=== {preset}", flush=True)
            work = Path(tempfile.mkdtemp(prefix=f"laser_{preset}_"))
            try:
                prepare(preset, overrides, work)
                code = subprocess.run(
                    [sys.executable, __file__, "--child", str(work), *sys.argv[1:]],
                    cwd=work, env=session_env(work, display), timeout=args.timeout,
                ).returncode
                results[preset] = "ok" if code == 0 else f"FAILED (exit code {code})"
            except subprocess.TimeoutExpired:
                results[preset] = f"FAILED (no end after {args.timeout} s)"
            except Exception:
                traceback.print_exc()
                results[preset] = "FAILED (setup)"
            if args.keep or results[preset] != "ok":
                print(f"kept {work}")
            else:
                shutil.rmtree(work, ignore_errors=True)
    finally:
        if xvfb:
            xvfb.terminate()
    print("\n" + "\n".join(f"{name:28s} {res}" for name, res in results.items()))
    return any(res != "ok" for res in results.values())


# ── child process: counting GL / pyglet / PsychoPy work ─────────────────────

class GLProbe:
    """Counts the calls that create native objects, and checks client arrays.

    Legacy GL vertex arrays are raw pointers into numpy memory. A stimulus that
    leaves such an array enabled lets every later glDrawArrays read it, even
    after numpy freed it. Drivers may or may not do so; the probe reports the
    state itself, so the result does not depend on the driver used here.
    """

    def __init__(self):
        self.count = Counter()
        self.live = Counter()
        self.stale_from = Counter()
        self.unit = 0
        self.arrays = {}      # (array, texture unit) -> (weakref to numpy array, n, source)
        self.enabled = set()

    def install(self):
        """Call after the task and PsychoPy are imported."""
        import pyglet.graphics.vertexdomain as vertexdomain
        import pyglet.text
        from pyglet import gl
        from psychopy.visual.basevisual import ContainerMixin

        self.before(pyglet.text.Label, "__init__", "textlayout")
        for cls in (vertexdomain.VertexDomain, vertexdomain.IndexedVertexDomain):
            self.before(cls, "create", "vertexlist")
        self.before(ContainerMixin, "_updateVertices", "npverts")

        self.VERTEX, self.TEXCOORD, self.UNIT0 = (
            gl.GL_VERTEX_ARRAY, gl.GL_TEXTURE_COORD_ARRAY, gl.GL_TEXTURE0)
        hooks = {
            "gluTessBeginPolygon": lambda *a: self.count.update(tess=1),
            "glGenBuffers": lambda n, *a: self.add("buffer", n),
            "glDeleteBuffers": lambda n, *a: self.drop("buffer", n),
            "glGenLists": lambda n: self.add("displaylist", n),
            "glDeleteLists": lambda first, n: self.drop("displaylist", n),
            "glGenTextures": lambda n, *a: self.add("texture", n),
            "glDeleteTextures": lambda n, *a: self.drop("texture", n),
            "glClientActiveTexture": self.on_unit,
            "glEnableClientState": lambda a: self.enabled.add(self.slot(a)),
            "glDisableClientState": lambda a: self.enabled.discard(self.slot(a)),
            "glVertexPointer": lambda *a: self.on_pointer(self.VERTEX, *a),
            "glTexCoordPointer": lambda *a: self.on_pointer(self.TEXCOORD, *a),
            "glDrawArrays": self.on_draw,
        }
        for name, hook in hooks.items():
            original = getattr(gl, name)

            def wrapped(*a, _original=original, _hook=hook):
                _hook(*a)
                return _original(*a)

            # many modules copied these names at import; replace those copies too
            for mod_name, mod in list(sys.modules.items()):
                if mod_name.startswith(("pyglet", "psychopy")) and vars(mod).get(name) is original:
                    setattr(mod, name, wrapped)

    def before(self, cls, name, key):
        original = getattr(cls, name)

        def wrapped(obj, *a, **k):
            self.count[key] += 1
            return original(obj, *a, **k)
        setattr(cls, name, wrapped)

    def add(self, key, n=1):
        self.count[key] += int(n)
        self.live[key] += int(n)

    def drop(self, key, n=1):
        self.live[key] -= int(n)

    def slot(self, array):
        return (array, self.unit if array == self.TEXCOORD else 0)

    def on_unit(self, unit):
        self.unit = unit - self.UNIT0

    def on_pointer(self, array, size, _type, _stride, pointer):
        data = getattr(pointer, "_arr", None)    # numpy's `.ctypes` object
        if data is None:
            self.arrays.pop(self.slot(array), None)   # offset into a bound buffer
            return
        caller = sys._getframe(3).f_locals.get("self")
        name = getattr(caller, "name", type(caller).__name__)
        self.arrays[self.slot(array)] = (weakref.ref(data), data.size // size, name)

    def on_draw(self, _mode, first, count):
        self.count["draw"] += 1
        for slot in self.enabled:
            ref, length, name = self.arrays.get(slot, (None, 0, None))
            if ref is None:
                continue
            if ref() is None:
                self.count["draw_freed"] += 1
                self.stale_from[name] += 1
            elif first + count > length:
                self.count["draw_overrun"] += 1
                self.stale_from[name] += 1


# ── child process: the scripted participant ─────────────────────────────────

class FakeKeyQueue:
    """Stands in for PsychoPy's Psychtoolbox key buffer (one physical keyboard).

    PsychoPy's own KeyboardDevice still turns these raw events into KeyPress
    objects and filters them, exactly as it does on the Windows lab PCs.
    """

    def __init__(self, key_names):
        import psychtoolbox as ptb
        self.now = ptb.GetSecs
        self.codes = {name: code for code, name in key_names.items()}
        self._evts, self._keys, self._keysStillDown = [], [], []
        self.dev = None

    def send(self, name, down):
        self._evts.append({"keycode": self.codes[name], "down": down, "time": self.now()})

    def _flushEvts(self):
        pass

    def _clearEvents(self):
        self._evts.clear()

    flush = start = stop = _flushEvts


class Player:
    """Follows the visible beam with a lag, noise and overlapping key presses."""

    def __init__(self, cfg, keys, seed):
        import random
        self.rng = random.Random(seed)
        self.cfg, self.keys = cfg, keys
        self.stims = None
        self.down = []
        self.taps = {}          # key -> flip at which to let go
        self.flips = 0
        self.aim = 0.0

    @property
    def in_trial(self):
        return self.stims is not None and bool(self.stims["shield"].autoDraw)

    def press(self, name):
        if name not in self.down:
            self.down.append(name)
            self.keys.send(name, True)

    def release(self, name):
        if name in self.down:
            self.down.remove(name)
            self.keys.send(name, False)

    def tap(self, name):
        """Press for 5 frames. PsychoPy's getKeys(waitRelease=False) drops a key
        that went down and up between two polls."""
        self.press(name)
        self.taps[name] = self.flips + 5

    def after_flip(self):
        self.flips += 1
        for name in [n for n, until in self.taps.items() if self.flips >= until]:
            del self.taps[name]
            self.release(name)
        if self.in_trial:
            self.play()
            return
        for name in set(self.down) - set(self.taps):
            self.release(name)
        if self.flips % 15 == 0:     # instruction screens: participant key, then RETURN
            self.tap(self.cfg.key_next or "space")
            self.tap("return")

    def play(self):
        cfg, rng = self.cfg, self.rng
        if cfg.allow_shield_adjustment and rng.random() < 0.01:
            self.tap(rng.choice([cfg.shield_sizes.key_shrink, cfg.shield_sizes.key_grow]))
        if self.flips % 12 == 0:
            self.aim = float(self.stims["laser"].ori) + rng.gauss(0, 5)
        error = (self.aim - float(self.stims["shield"].ori) + 180) % 360 - 180
        if abs(error) < 4:
            for name in (cfg.key_left, cfg.key_right):
                self.release(name)
            return
        wanted, other = ((cfg.key_right, cfg.key_left) if error > 0
                         else (cfg.key_left, cfg.key_right))
        self.press(wanted)
        if rng.random() < 0.3:       # usually both keys are down for a few frames
            self.release(other)


# ── child process: run main.py with the stand-ins in place ──────────────────

COLUMNS = ("tess", "textlayout", "vertexlist", "buffer", "displaylist", "texture",
           "npverts", "draw", "draw_freed", "draw_overrun")


class Session:
    def __init__(self, args):
        self.args = args
        self.probe = GLProbe()
        self.blocks = []
        self.triggers = Counter()
        self.tones = 0
        self.block = None

    def rss(self):
        import psutil
        return psutil.Process().memory_info().rss / 2**20

    def after_flip(self):
        if self.player.in_trial:
            if self.block is None:
                self.intervals = []
                self.block = {"t": time.perf_counter(), "rss": self.rss(), "frames": 0,
                              "count": self.probe.count.copy()}
            self.block["frames"] += 1
        elif self.block is not None:
            self.end_block()
        self.player.after_flip()

    def end_block(self):
        b, n = self.block, self.block["frames"]
        self.block = None
        self.blocks.append(n)
        per_frame = {k: (self.probe.count[k] - b["count"][k]) / n for k in COLUMNS}
        live = "  ".join(f"{k} {self.probe.live[k]}" for k in ("buffer", "displaylist", "texture"))
        print(f"block {len(self.blocks):2d}: {n:6d} frames {n / (time.perf_counter() - b['t']):6.0f}/s"
              f"  RSS {self.rss():6.0f} MB ({self.rss() - b['rss']:+.1f})"
              f"  live: {live}\n"
              "          per frame: " + "  ".join(f"{k} {v:.3g}" for k, v in per_frame.items()),
              flush=True)
        if self.args.realtime:
            ms = sorted(1000 * t for t in self.intervals)
            late = sum(t > 25 for t in ms)       # 1.5 frames at 60 Hz
            print(f"          ms between frames: median {ms[n // 2]:.2f}  99% {ms[int(n * .99)]:.2f}"
                  f"  longest {ms[-1]:.1f}  late frames {late}", flush=True)

    def patch(self):
        from unittest.mock import MagicMock
        sys.modules.setdefault("wx", MagicMock())       # as main.py does

        # First import as in main.py: it decides whether pyglet checks GL errors
        from laserTask import experiment
        from PyQt6.QtWidgets import QApplication, QComboBox, QMessageBox
        from psychopy import visual
        from psychopy.hardware import keyboard
        from psychopy.tools import systemtools
        from laserTask import audio, dialog, instructions, triggers
        from laserTask.config import get_config
        self.probe.install()
        args, cfg = self.args, get_config()

        # keyboard
        keyboard.havePTB = True
        keyboard.hid = MagicMock(get_keyboard_indices=lambda: ([0], ["scripted"], [None]))
        keys = FakeKeyQueue(keyboard.keyNames)
        keyboard._keyBuffers.getBuffer = lambda *a: keys
        # Except on Linux, PsychoPy drops keys while its window has no focus; on a
        # locked or disconnected PC no window ever has it.
        systemtools.isRegisteredApp = lambda: True
        self.player = Player(cfg, keys, args.seed)

        # session dialog: the real window, filled in and accepted
        answers = {"participant": args.participant, "order": args.order, "session": args.session,
                   "visit": args.visit, "framing": args.framing,
                   "practice_mode": args.practice_mode, "trigger_mode": args.trigger}

        def answer(dlg):
            dlg.show()
            QApplication.processEvents()
            for name, widget in dlg._widgets.items():
                value = answers.get(name, "selftest")
                if isinstance(widget, QComboBox):
                    if widget.findText(value) < 0:
                        raise ValueError(f"dialog field {name!r} has no option {value!r}")
                    widget.setCurrentText(value)
                else:
                    widget.setText(value)
            dlg._on_accept()
            return dlg.result()

        def refuse(box):
            raise RuntimeError("dialog rejected the answers: " + box.text())
        dialog.SessionDialog.exec = answer
        QMessageBox.exec = refuse

        # window: no wait for vertical blank, unless --realtime
        window_init, window_flip = visual.Window.__init__, visual.Window.flip

        def init(win, *a, **k):
            k["waitBlanking"] = args.realtime
            if not args.fullscreen:
                k["fullscr"] = False
                k["size"] = [int(v) for v in args.window.split("x")]
            window_init(win, *a, **k)
            win.winHandle.set_vsync(args.realtime)
            from pyglet.gl import gl_info
            import pyglet
            print(f"pyglet {pyglet.version}, {gl_info.get_renderer()}, GL {gl_info.get_version()}, "
                  f"window {win.size[0]}x{win.size[1]}, GL error checking "
                  f"{'on' if pyglet.gl.lib._debug_gl else 'off'}", flush=True)

        last_flip = time.perf_counter()

        def flip(win, *a, **k):
            nonlocal last_flip
            result = window_flip(win, *a, **k)
            if args.realtime:
                # without an active display nothing holds the flip back to 60 Hz
                # (no sleep(): on Windows it can take 15 ms too long)
                while time.perf_counter() - last_flip < 0.998 / 60:
                    pass
                now = time.perf_counter()
                if self.block is not None:
                    self.intervals.append(now - last_flip)
                last_flip = now
            self.after_flip()
            return result
        visual.Window.__init__, visual.Window.flip = init, flip

        def create_stimuli(*a):
            self.player.stims = original_create(*a)
            return self.player.stims
        original_create, experiment.create_stimuli = experiment.create_stimuli, create_stimuli

        # instruction screens with a minimum duration: 50x faster clock
        real_core = instructions.core

        class FastClock(real_core.Clock):
            def getTime(self, *a, **k):
                return super().getTime(*a, **k) * 50
        if not args.realtime:
            instructions.core = MagicMock(Clock=FastClock, quit=real_core.quit)

        # sound output and trigger console
        def play(*a, **k):
            self.tones += 1
        if args.realtime and not args.no_sound:
            real_play = audio.AudioStimulationManager._play

            def counted_play(manager):
                self.tones += 1
                real_play(manager)
            audio.AudioStimulationManager._play = counted_play
        else:
            experiment.require_sound_device = lambda: None
            if sys.platform == "win32":
                audio.sound = MagicMock()
                audio.sound.Sound.return_value.play = play
            else:
                audio.ToneOutput = MagicMock()
                audio.ToneOutput.return_value.play = play
        send = triggers.TriggerManager.send

        def counted_send(manager, code):
            self.triggers[code] += 1
            send(manager, code)
        triggers.TriggerManager.send = counted_send
        triggers.print = lambda *a, **k: None

        if args.max_block_frames:
            load = experiment.load_stimulus_stream
            experiment.load_stimulus_stream = lambda path: load(path)[:args.max_block_frames]

    def check(self):
        """Compare what was saved with what was shown."""
        from laserTask.config import TRIGGER_CODES as T
        saved = list(Path("data").glob("sub-*.csv"))
        rows = list(csv.DictReader(saved[0].open())) if len(saved) == 1 else []
        moved = len({r["shieldRotation"] for r in rows})
        problems = []
        if self.triggers[T["exp_end"]] != 1:
            problems.append("the session did not reach exp_end")
        if len(rows) != sum(self.blocks) or not rows:
            problems.append(f"{sum(self.blocks)} frames shown, {len(rows)} rows saved in {saved}")
        if moved < 10 or not (self.triggers[T["key_right"]] and self.triggers[T["key_release"]]):
            problems.append("the scripted key presses did not move the shield")
        hits = sum(r["currentHit"] == "1" for r in rows) / max(len(rows), 1)
        print(f"{len(self.blocks)} blocks, {len(rows)} rows saved, {hits:.0%} of frames caught, "
              f"{self.tones} tones, triggers {dict(sorted(self.triggers.items()))}")
        if self.probe.stale_from:
            problems.append("draws made while a freed or too short array was enabled, by stimulus "
                            f"that left it enabled: {dict(self.probe.stale_from)}")
        return problems

    def run(self):
        import runpy
        self.patch()
        try:
            runpy.run_path("main.py", run_name="__main__")
        except SystemExit as stop:      # core.quit() ends every session, finished or not
            if stop.code:
                raise
        problems = self.check()
        for text in problems:
            print("PROBLEM:", text)
        return bool(problems)


def child(args):
    faulthandler.enable()
    faulthandler.dump_traceback_later(max(args.timeout - 5, 1))   # shows where a hang is
    os.chdir(args.child)
    sys.path[0] = args.child
    try:
        code = int(Session(args).run())
    except BaseException:
        traceback.print_exc()
        code = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)          # interpreter teardown of Qt + GL is not under test


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--preset", default="all")
    ap.add_argument("--participant", default="901")
    ap.add_argument("--order", default="1")
    ap.add_argument("--session", default="1")
    ap.add_argument("--visit", default="1")
    ap.add_argument("--framing", default="loss", choices=["loss", "win"])
    ap.add_argument("--practice-mode", default="Practice + Main",
                    choices=["Practice + Main", "Practice Only", "Skip Practice (Main Only)"])
    ap.add_argument("--trigger", default="dummy", choices=["dummy", "lsl"])
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override a laserTask config value (repeatable)")
    ap.add_argument("--max-block-frames", type=int, help="cut every block to this length")
    ap.add_argument("--realtime", action="store_true",
                    help="60 frames per second, normal clock, real sound output at volume 0")
    ap.add_argument("--no-sound", action="store_true",
                    help="with --realtime: no sound output, for a PC that offers no sound device "
                         "(also the case in a disconnected remote session)")
    ap.add_argument("--window", default="640x416")
    ap.add_argument("--fullscreen", action="store_true", help="use the preset's fullscreen setting")
    ap.add_argument("--display", default="auto", choices=["auto", "native"])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--timeout", type=int, default=3600, help="seconds per preset")
    ap.add_argument("--keep", action="store_true", help="keep the scratch folders")
    ap.add_argument("--child", help=argparse.SUPPRESS)
    options = ap.parse_args()
    if options.child:
        child(options)
    sys.exit(main(options))
