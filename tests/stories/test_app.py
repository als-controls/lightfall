"""SimApp boots the real main window headless on the sim (in a child process: a full app
boot must not share singletons with other tests)."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPT = textwrap.dedent("""
    import os, sys, threading
    from lightfall.stories.app import SimApp
    from lightfall.ui.surface.snapshot import snapshot
    from lightfall.ui.surface.act import act

    with SimApp(seed="a") as sim:
        text = snapshot()
        box = {}
        t = threading.Thread(target=lambda: box.update(r=act("open_panel", value="Devices")))
        t.start()
        sim.pump(lambda: not t.is_alive(), 30)
        dev = snapshot(scope="Devices")
        from lightfall.logbook.client import LogbookClient
        lb = LogbookClient.get_instance()
        print("WINDOW", 'window "Lightfall' in text)
        print("SIDEBAR_DEVICES", 'toggle "Devices"' in text)
        print("AMPERSAND", 'toggle "Agents & Skills"' in text)
        print("OPENED", box.get("r", {}).get("ok"))
        print("DOCK", 'dock "Devices"' in dev)
        print("LOGBOOK_ISOLATED", str(lb._db_path).startswith(str(sim.workdir)), lb._offline_only)
    sys.stdout.flush()
    os._exit(0)
""")


@pytest.mark.timeout(400)
def test_sim_app_boots_and_is_operable(tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8",
               PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))
    proc = subprocess.run([sys.executable, "-c", SCRIPT], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=380)
    lines = {ln.split(" ", 1)[0]: ln.split(" ", 1)[1] for ln in proc.stdout.splitlines()
             if " " in ln and ln.split(" ", 1)[0].isupper()}
    assert proc.returncode == 0, proc.stderr[-3000:]
    assert lines.get("WINDOW") == "True"
    assert lines.get("SIDEBAR_DEVICES") == "True"
    assert lines.get("OPENED") == "True"
    assert lines.get("DOCK") == "True"
    assert lines.get("LOGBOOK_ISOLATED") == "True True"
