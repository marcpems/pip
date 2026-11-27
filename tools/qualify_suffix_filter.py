"""Public, synthetic wheel-install A/B qualification; no external input data."""
from __future__ import annotations

import base64
import csv
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import struct
import subprocess
import sys
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "qualification-work"
OUT = ROOT / "qualification-results"
BASE = "5b4d45102eb54ceb77740f83c80ef09017565a67"
MEMBER = Path("pip") / "_internal" / "operations" / "install" / "wheel.py"


def command(args, *, env=None, log=None, check=True):
    p = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True)
    if log:
        (OUT / log).write_text(
            json.dumps(args) + "\n" + p.stdout + p.stderr, encoding="utf-8"
        )
    if check and p.returncode:
        raise RuntimeError(f"{args}: exit {p.returncode}\n{p.stdout}\n{p.stderr}")
    return p


def test():
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    args = [sys.executable, "-m", "pytest", "tests/unit/test_wheel.py", "-q", "--color=no",
            "--basetemp", str(WORK / "unit-tmp")]
    first = command(args, env=env, log="initial-tests.log", check=False)
    if first.returncode:
        if "No module named" not in first.stdout + first.stderr:
            raise RuntimeError("Initial tests failed; see initial-tests.log")
        command([sys.executable, "-m", "pip", "install", "--group", "test"],
                log="dependencies.log")
        command(args, env=env, log="unit-tests.log")
    else:
        (OUT / "unit-tests.log").write_text(first.stdout + first.stderr)
    command([sys.executable, "-m", "pip", "wheel", "--group", "test-common-wheels",
             "-w", str(ROOT / "tests" / "data" / "common_wheels")],
            log="common-wheels.log")
    command([sys.executable, "-m", "pytest",
             "tests/functional/test_install_wheel.py", "-q", "--color=no",
             "-k", "compiles_pyc or compile_syntax_error or compilation_blocks_cold_codecs",
             "--basetemp", str(WORK / "functional-tmp")],
            env=env, log="functional-tests.log")
    env["PYTHONPATH"] = str(WORK / "baseline-src")
    negative = command([sys.executable, "-m", "pytest",
                        "tests/unit/test_wheel.py", "-q", "--color=no",
                        "-k", "test_compilation_filters_non_python_files_before_stat",
                        "--basetemp", str(WORK / "negative-tmp")],
                       env=env, log="baseline-regression-negative.log", check=False)
    assert negative.returncode == 1
    assert "2 failed, 2 passed" in negative.stdout


def fixture(name, py_count, data_count):
    folder = WORK / name
    folder.mkdir()
    files = {"perf_fixture/__init__.py": b"value = 42\n"}
    for i in range(py_count - 1):
        files[f"perf_fixture/mod_{i:04d}.py"] = f"value = {i}\n".encode()
    for i in range(data_count):
        files[f"perf_fixture/data_{i:04d}.txt"] = f"synthetic data {i}\n".encode()
    dist = "perf_fixture-1.0.dist-info/"
    files[dist + "METADATA"] = (
        b"Metadata-Version: 2.1\nName: perf-fixture\nVersion: 1.0\n"
    )
    files[dist + "WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: synthetic\nRoot-Is-Purelib: true\n"
        b"Tag: py3-none-any\n"
    )
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for path, content in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest())
        writer.writerow([path, "sha256=" + digest.rstrip(b"=").decode(), len(content)])
    writer.writerow([dist + "RECORD", "", ""])
    files[dist + "RECORD"] = record.getvalue().encode()
    path = folder / "perf_fixture-1.0-py3-none-any.whl"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for member, content in files.items():
            info = zipfile.ZipInfo(member, date_time=(2020, 1, 1, 0, 0, 0))
            z.writestr(info, content)
    return path, files


def sample(mode, wheel, files, py_count, compile_enabled, config, pair):
    prefix = WORK / "installed"
    assert not prefix.exists()
    source = ROOT / "src" if mode == "candidate" else WORK / "baseline-src"
    env = dict(os.environ, PYTHONPATH=str(source), PYTHONNOUSERSITE="1",
               PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_CACHE_DIR=str(WORK / "cache"),
               TEMP=str(WORK / "scratch"), TMP=str(WORK / "scratch"))
    for key in ("PYTHONHOME", "PIP_TARGET", "PIP_PREFIX", "PIP_USER",
                "PYTHONDONTWRITEBYTECODE", "SOURCE_DATE_EPOCH"):
        env.pop(key, None)
    args = [sys.executable, "-m", "pip", "install", "--no-index",
            "--no-deps", "--no-cache-dir", "--disable-pip-version-check",
            "--prefix", str(prefix), str(wheel)]
    if not compile_enabled:
        args.append("--no-compile")
    start = time.perf_counter()
    result = command(args, env=env)
    elapsed = time.perf_counter() - start
    metadata = list(prefix.rglob("perf_fixture-1.0.dist-info"))
    assert len(metadata) == 1
    lib = metadata[0].parent
    for path, expected in files.items():
        if not path.endswith("/RECORD"):
            assert (lib / path).read_bytes() == expected
    pycs = list((lib / "perf_fixture").rglob("*.pyc"))
    assert len(pycs) == (py_count if compile_enabled else 0)
    with (metadata[0] / "RECORD").open(newline="", encoding="utf-8") as f:
        recorded = list(csv.reader(f))
    for relative, digest, size in recorded:
        path = lib / relative
        assert path.is_file(), relative
        if digest:
            actual = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest())
            assert digest == "sha256=" + actual.rstrip(b"=").decode()
        if size:
            assert path.stat().st_size == int(size)
    import_env = dict(env, PYTHONPATH=str(lib), PYTHONDONTWRITEBYTECODE="1")
    command([sys.executable, "-c",
             "import perf_fixture; assert perf_fixture.value == 42"], env=import_env)
    snapshot = {}
    for path in prefix.rglob("*"):
        if not path.is_file():
            continue
        content = path.read_bytes()
        if path.suffix == ".pyc":
            source = Path(importlib.util.source_from_cache(str(path)))
            flags, mtime, size = struct.unpack("<III", content[4:16])
            assert content[:4] == importlib.util.MAGIC_NUMBER
            assert flags == 0
            assert mtime == int(source.stat().st_mtime) & 0xFFFFFFFF
            assert size == source.stat().st_size
            # Validate the timestamp first; only it varies between fresh installs.
            content = content[:8] + bytes(4) + content[12:]
        snapshot[path.relative_to(prefix).as_posix()] = hashlib.sha256(content).hexdigest()
    snapshot_hash = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    (OUT / f"manifest-{config}-{mode}.json").write_text(json.dumps(snapshot, indent=2))
    row = dict(config=config, pair=pair, mode=mode, seconds=elapsed,
               command=args, returncode=result.returncode, stdout=result.stdout,
               stderr=result.stderr, snapshot_sha256=snapshot_hash,
               file_count=len(snapshot), pyc_count=len(pycs), correctness=True,
               snapshot_semantics="pyc mtime validated then normalized; other bytes exact")
    with (OUT / "samples.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    shutil.rmtree(prefix)
    return row


def main():
    OUT.mkdir(exist_ok=True)
    WORK.mkdir(exist_ok=True)
    (WORK / "scratch").mkdir(exist_ok=True)
    shutil.copytree(ROOT / "src", WORK / "baseline-src")
    baseline = subprocess.check_output(
        ["git", "show", f"{BASE}:src/pip/_internal/operations/install/wheel.py"], cwd=ROOT
    )
    (WORK / "baseline-src" / MEMBER).write_bytes(baseline)
    test()
    metadata = dict(
        baseline=BASE, candidate=command(["git", "rev-parse", "HEAD"]).stdout.strip(),
        python=sys.version, pip_source_version="27.0.dev0",
        executable=sys.executable, os=platform.platform(),
        cpu=platform.processor(), source_hashes={
            mode: hashlib.sha256(path.read_bytes()).hexdigest()
            for mode, path in [("baseline", WORK / "baseline-src" / MEMBER),
                               ("candidate", ROOT / "src" / MEMBER)]},
        conditions="Fresh identical prefix; local synthetic immutable wheel; no network "
                   "or pip cache during samples; OS cache warm/uncontrolled; "
                   "default timestamp pycs; no security policy changes",
        metric="Whole pip install subprocess wall time, not environment creation",
    )
    (OUT / "environment.json").write_text(json.dumps(metadata, indent=2))
    command([sys.executable, "-m", "pip", "freeze"], log="test-dependencies.txt")
    summary = {}
    for config, py_count, data_count, compile_enabled in [
        ("data-heavy", 32, 2000, True),
        ("python-only", 512, 0, True),
        ("data-no-compile-control", 32, 2000, False),
    ]:
        wheel, files = fixture(config, py_count, data_count)
        rows = []
        expected = None
        for pair in range(-1, 7):
            modes = ("baseline", "candidate") if pair % 2 == 0 else ("candidate", "baseline")
            for mode in modes:
                row = sample(mode, wheel, files, py_count, compile_enabled, config, pair)
                expected = expected or row["snapshot_sha256"]
                assert row["snapshot_sha256"] == expected, "A/B installed output differs"
                if pair >= 0:
                    rows.append(row)
        groups = {mode: [r["seconds"] for r in rows if r["mode"] == mode]
                  for mode in ("baseline", "candidate")}
        deltas = [a - b for a, b in zip(groups["baseline"], groups["candidate"])]
        summary[config] = {
            "fixture": {"py_files": py_count, "data_files": data_count,
                        "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()},
            **{mode: {"n": len(v), "median": statistics.median(v), "min": min(v),
                      "max": max(v), "stdev": statistics.stdev(v), "samples": v}
               for mode, v in groups.items()},
            "paired_savings_seconds": deltas,
            "paired_median_savings_seconds": statistics.median(deltas),
            "paired_median_savings_percent": statistics.median(
                [(a - b) / a * 100 for a, b in zip(groups["baseline"], groups["candidate"])]),
            "all_normalized_outputs_identical": True,
        }
        (OUT / "summary.json").write_text(json.dumps(summary, indent=2))
        print(json.dumps({config: summary[config]}), flush=True)


if __name__ == "__main__":
    main()
