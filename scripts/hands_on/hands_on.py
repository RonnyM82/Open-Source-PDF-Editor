"""Run the hands-on scenarios. Started by ``scripts/hands_on.ps1``."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import tempfile
import time
from pathlib import Path

import form_scenarios  # noqa: F401 - adds its scenarios to the list
from app import default_printer, extract_portable, restore_default_printer
from checks import Report, now
from scenarios import SCENARIOS, SELF_TEST, WRONG_ON_PURPOSE, Run
from winput import DEFAULT_IDLE_FILE, IDLE_SECONDS, HumanReturned, IdleWatch, Screen, StopRun


class Tee:
    """Everything printed also goes into results.txt beside the pictures."""

    def __init__(self, *streams) -> None:
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--only", default="", help="scenario names, comma separated")
    parser.add_argument("--idle-file", type=Path, default=DEFAULT_IDLE_FILE)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.list:
        for name in SCENARIOS:
            print(name)
        return 0
    names = [n.strip() for n in args.only.split(",") if n.strip()] or list(SCENARIOS)
    if unknown := [n for n in names if n not in SCENARIOS]:
        parser.error(f"no scenario called {', '.join(unknown)}; there are {', '.join(SCENARIOS)}")
    scenarios = {SELF_TEST.__name__: SELF_TEST} if args.self_test else SCENARIOS
    if args.self_test:
        names = list(scenarios)

    out = args.out or Path(tempfile.gettempdir()) / "pdf-editor-hands-on" / time.strftime(
        "%Y%m%d-%H%M%S"
    )
    out.mkdir(parents=True, exist_ok=True)
    idle = IdleWatch(args.idle_file)
    if idle.idle_seconds() < IDLE_SECONDS:  # say so before unpacking anything
        print(f"STOPPED: the computer was used {idle.idle_seconds():.0f} s ago; try again later")
        return 2
    # The console may not know every character a PDF holds; the file does.
    sys.stdout.reconfigure(errors="replace")
    sys.stdout = sys.stderr = Tee(
        sys.__stdout__, (out / "results.txt").open("w", encoding="utf-8", newline="\n")
    )
    print(f"{now()}  testing {args.zip}\nresults in {out}")
    if args.zip.is_file():
        with args.zip.open("rb") as file:
            print(f"sha256 {hashlib.file_digest(file, 'sha256').hexdigest()}")
    bundle = Path(tempfile.mkdtemp(prefix="pdf-editor-hands-on-"))
    report = Report(out)
    screen = Screen(idle)
    stopped: StopRun | None = None
    printer = default_printer()
    try:
        exe = extract_portable(args.zip, bundle / "app")
        with screen.session():
            for name in names:
                report.start(name)
                work = bundle / name
                work.mkdir()
                run = Run(screen, report, exe, work, bundle / "home")
                try:
                    scenarios[name](run)
                except Exception as error:  # noqa: BLE001 - a scenario's failure is a result
                    report.crash(error)
                    report.shot(run.editors[-1].shot() if run.editors else _blank(), "stuck")
                finally:
                    screen.release_everything()
                    screen.allowed_shell = set()
                    screen.close_programs()
                    for file in work.glob("*.pdf"):
                        shutil.copyfile(file, out / f"{name}-{file.name}")
    except StopRun as stop:
        stopped = stop
    finally:
        restore_default_printer(printer)
        shutil.rmtree(bundle, ignore_errors=True)
    report.summary()
    left = default_printer()
    print(f"default printer: {left} ({'as before the run' if left == printer else 'CHANGED'})")
    print(f"finished {now()}")
    if stopped is not None:
        why = "someone came back" if isinstance(stopped, HumanReturned) else "stopped for safety"
        print(f"\nSTOPPED ({why}): {stopped}")
        return 2
    failures = report.failures()
    if args.self_test:
        proved = [name for _scenario, name in failures] == [WRONG_ON_PURPOSE]
        print(
            "\nSELF-TEST " + ("OK: the wrong expectation was reported as FAIL" if proved else "BAD")
        )
        return 0 if proved else 1
    print("\nHANDS-ON " + ("FAILED" if failures or not report.results else "OK"))
    return 1 if failures or not report.results else 0


def _blank():
    from winput import Image

    return Image.new("RGB", (10, 10))


if __name__ == "__main__":
    sys.exit(main())
