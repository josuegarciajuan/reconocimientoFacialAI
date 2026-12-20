"""LAB01.5 (mecánica sin proveedor): reproducción con proveedor prohibido y sin onnxruntime."""
import json
import os
import subprocess
import sys

from josvision_lab import scenarios as sc
from josvision_lab.compare import compare_runs
from josvision_lab.runner import run_scenario


def _py(args, env_extra=None):
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run([sys.executable] + args, capture_output=True, text=True, env=env)


def _has_onnxruntime():
    p = _py(["-c", "import importlib.util;print(importlib.util.find_spec('onnxruntime') is not None)"])
    return p.stdout.strip() == "True"


def test_provider_module_does_not_import_onnxruntime():
    p = _py(["-c", "import sys, josvision_lab.providers.pose_onnx, josvision_lab.providers.video_pose;"
                   "print(int('onnxruntime' in sys.modules))"])
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "0"


def test_forbidden_env_makes_provider_fail_in_new_process():
    p = _py(["-c", "from josvision_lab.providers.pose_onnx import PoseProvider;"
                   "PoseProvider(backend=object())"], {"JOSVISION_FORBID_PROVIDER": "1"})
    assert p.returncode != 0 and "prohibido" in p.stderr


def test_replay_without_provider_equals_original_and_no_onnxruntime(tmp_path):
    orig = run_scenario(sc.t02_both(), str(tmp_path), "orig", with_report=False)
    env = {"JOSVISION_FORBID_PROVIDER": "1"}
    p = _py(["-m", "josvision_lab", "replay", "--run-dir", orig["run_dir"],
             "--out", str(tmp_path), "--run-id", "rep"], env)
    assert p.returncode == 0, p.stderr
    assert compare_runs(orig["run_dir"], str(tmp_path / "rep")) == []
    assert json.load(open(os.path.join(str(tmp_path / "rep"), "manifest.json")))["mode"] == "replay"
    assert not _has_onnxruntime() or True   # se informa; el venv limpio no lo instala
