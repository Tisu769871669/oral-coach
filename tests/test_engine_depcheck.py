"""oral_coach.engine.depcheck: broken torch companions are removed, self-check names failing modules."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from oral_coach.engine.depcheck import (
    ASSESS_MODULES,
    probe_imports,
    repair_torch_companions,
    required_modules,
    self_check,
    summarize,
    uninstall_cmd,
)

NMS = "RuntimeError: operator torchvision::nms does not exist"


def test_probe_imports_in_a_subprocess() -> None:
    res = probe_imports(["json", "no_such_module_xyz", "json:no_such_attr", "os.path:join"])
    assert res["json"] == "ok" and res["no_such_module_xyz"] == "missing" and res["os.path:join"] == "ok"
    assert res["json:no_such_attr"].startswith("AttributeError")


def test_repair_uninstalls_only_broken_companions() -> None:
    calls: list[list[str]] = []
    state = {"torch": "ok", "torchvision": NMS, "torchaudio": "OSError: undefined symbol", "torchcodec": "ok"}

    def probe(specs):
        return {s: state.get(s, "missing") for s in specs}

    def run(cmd):
        calls.append(cmd)
        for p in cmd:
            state.pop(p, None)
        return 0

    removed = repair_torch_companions(run, probe=probe, which=lambda n: "/usr/bin/uv", log=lambda m: None)
    assert removed == ["torchvision", "torchaudio"]
    assert calls == [["uv", "pip", "uninstall", "--system", "torchvision", "torchaudio"]]


def test_repair_is_a_noop_when_everything_imports_or_torch_is_broken() -> None:
    def never(cmd):
        raise AssertionError("must not uninstall")

    assert repair_torch_companions(never, probe=lambda s: {x: "ok" for x in s}, log=lambda m: None) == []
    assert repair_torch_companions(never, probe=lambda s: {x: "missing" if x != "torch" else "ok" for x in s},
                                   log=lambda m: None) == []
    broken_torch = {"torch": "ImportError: libcudart", "torchvision": NMS}
    assert repair_torch_companions(never, probe=lambda s: {x: broken_torch.get(x, "ok") for x in s}, log=lambda m: None) == []


def test_uninstall_cmd_without_uv() -> None:
    cmd = uninstall_cmd(["torchvision"], which=lambda n: None)
    assert cmd[1:] == ["-m", "pip", "uninstall", "-y", "-q", "torchvision"]


def test_self_check_groups_and_summary() -> None:
    cfg = SimpleNamespace(duplex=SimpleNamespace(enabled=True, backend="moshi"))
    groups = required_modules(cfg, assess=True)
    assert set(groups) == {"coach", "duplex", "assess"} and "transformers:Wav2Vec2ForCTC" in groups["assess"]
    assert set(required_modules(SimpleNamespace(duplex=SimpleNamespace(enabled=False)), assess=False)) == {"coach"}
    seen: list[list[str]] = []

    def probe(specs):
        seen.append(specs)
        return {s: ("ModuleNotFoundError: x" if s == "transformers:Wav2Vec2ForCTC" else "ok") for s in specs}

    failures = self_check(cfg, assess=True, probe=probe)
    assert len(seen) == 1 and len(seen[0]) == len(set(seen[0]))  # one subprocess, no duplicates
    assert failures == {"coach": {}, "duplex": {}, "assess": {"transformers:Wav2Vec2ForCTC": "ModuleNotFoundError: x"}}
    assert summarize(failures) == "发音评测：Wav2Vec2ForCTC"
    assert summarize({"coach": {}, "duplex": {}}) == ""
    assert "torch" in ASSESS_MODULES


@pytest.mark.parametrize("has_uv", [True, False])
def test_step2_install_runs_the_repair(monkeypatch, has_uv: bool) -> None:
    from oral_coach.engine import bootstrap

    cmds: list[list[str]] = []
    cfg = SimpleNamespace(gpu=SimpleNamespace(tier=SimpleNamespace(value="CPU")),
                          duplex=SimpleNamespace(enabled=True, backend="moshi"))
    monkeypatch.setattr(bootstrap.shutil, "which", lambda n: "/usr/bin/uv" if n == "uv" and has_uv else None)
    import oral_coach.install as install

    monkeypatch.setattr(install, "install_llama_cpp_python", lambda **kw: "cpu")
    state = {"torch": "ok", "torchvision": NMS}

    def run(cmd):
        cmds.append(cmd)
        if "uninstall" in cmd:
            state.pop("torchvision")
        return 0

    bootstrap.step2_install(cfg, run=run, log=lambda m: None, probe=lambda s: {x: state.get(x, "missing") for x in s})
    pip = [sys.executable, "-m", "pip"]
    assert cmds[-1] == (["uv", "pip", "uninstall", "--system"] if has_uv else [*pip, "uninstall", "-y", "-q"]) + ["torchvision"]
    assert any("moshi>=0.2.10" in c for c in cmds)  # duplex packages were installed before the repair
