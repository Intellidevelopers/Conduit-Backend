import shlex
import tempfile
from functools import lru_cache
from pathlib import Path

import wasmtime as w

from .api import Problem
from .workspaces import valid_path

ROOT = Path(__file__).resolve().parent.parent / "runtime"


@lru_cache(maxsize=1)
def engine():
    config = w.Config()
    config.cache = True
    config.consume_fuel = True
    config.cranelift_opt_level = "none"
    eng = w.Engine(config)
    return eng, w.Module.from_file(eng, str(ROOT / "python.wasm"))


def execute(command, sources):
    try:
        args = shlex.split(command)
    except ValueError:
        raise Problem("Check command quoting.")
    if args == ["ls"]:
        return 0, "\n".join(sorted(sources)) or "(empty project)"
    if len(args) == 2 and args[0] == "cat" and args[1] in sources:
        return 0, sources[args[1]][:16000]
    if not args or args[0] not in ("python", "python3") or len(args) < 2:
        raise Problem(
            'Use ls, cat <file>, python <file>, python -c "..." or python -m unittest discover.'
        )
    if not (ROOT / "python.wasm").is_file():
        raise Problem("Python runtime unavailable. Run install_runtime.py.")
    eng, module = engine()
    output = bytearray()

    def capture(chunk):
        output.extend(chunk[: max(0, 16000 - len(output))])
        return len(chunk)

    with tempfile.TemporaryDirectory() as temp, w.Store(eng) as store:
        for path, body in sources.items():
            target = Path(temp) / valid_path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise Problem("Overlapping file paths.")
            target.write_bytes(body.encode())
        store.set_limits(memory_size=128 * 1024 * 1024)
        store.set_fuel(5_000_000_000)
        cfg = w.WasiConfig()
        cfg.argv = ["python", "-B", "-u", *args[1:]]
        cfg.env = [("PYTHONHOME", "/runtime"), ("PYTHONPATH", "."), ("PYTHONUTF8", "1")]
        cfg.preopen_dir(str(ROOT / "lib"), "/runtime/lib", fs_mutable=False)
        cfg.preopen_dir(temp, ".", fs_mutable=False)
        cfg.stdout_custom = capture
        cfg.stderr_custom = capture
        store.set_wasi(cfg)
        linker = w.Linker(eng)
        linker.define_wasi()
        instance = linker.instantiate(store, module)
        status = 0
        try:
            instance.exports(store)["_start"](store)
        except w.ExitTrap as exc:
            status = exc.code
        except w.Trap:
            status = 137
            output.extend(b"\nRuntime limit reached or interpreter trapped.")
        return status, output.decode("utf8", "replace").replace("\x00", "") + (
            "\n[output truncated]" if len(output) >= 16000 else ""
        )
