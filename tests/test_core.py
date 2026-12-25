"""センサーの解釈・失敗検出・集計のテスト。"""

from __future__ import annotations

import csv
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from stress_thermal.cli import status_line
from stress_thermal.report import aggregate, key_metrics
from stress_thermal.runner import FAIL_PATTERN, OverheatError, RecordingError, Sampler, TempGuard
from stress_thermal.sensors import RaplReader, decode_gpu_reasons, discover_hwmon, parse_nvidia_smi, physical_cores, read_hwmon


def test_parse_nvidia_smi_handles_na_and_hex() -> None:
    """N/A は None、クロック制限理由の16進は整数として読む。"""
    out = parse_nvidia_smi("0, 54, N/A, 38.95, 210, 0, 0, 0x0000000000000024\n1, 46, N/A, 12.48, 210, 30, 0, 0x1\n")
    assert out["gpu0/temp"] == 54
    assert out["gpu0/mem_temp"] is None
    assert out["gpu0/power_w"] == pytest.approx(38.95)
    assert out["gpu0/clk_reasons"] == 0x24
    assert out["gpu1/fan_pct"] == 30


def test_decode_gpu_reasons_ignores_idle() -> None:
    """GpuIdle (0x1) は名前に出さない。"""
    assert decode_gpu_reasons(0x1) == []
    assert decode_gpu_reasons(0x24) == ["SwPowerCap", "SwThermal"]


def _make_hwmon(root: Path, idx: int, name: str, files: dict[str, str]) -> None:
    d = root / f"hwmon{idx}"
    d.mkdir(parents=True)
    (d / "name").write_text(name + "\n")
    for k, v in files.items():
        (d / k).write_text(v + "\n")


def test_discover_and_read_hwmon(tmp_path: Path) -> None:
    """ラベル付きの温度を読み、範囲外の温度は None、HID の電池は除外する。"""
    _make_hwmon(tmp_path, 0, "k10temp", {"temp1_input": "62125", "temp1_label": "Tctl"})
    _make_hwmon(tmp_path, 1, "hid_0003:17EF_battery", {"temp1_input": "30000"})
    _make_hwmon(tmp_path, 2, "nvme", {"temp2_input": "-273150", "temp2_label": "Sensor 1"})
    _make_hwmon(tmp_path, 3, "amdgpu", {"power1_input": "6000", "fan1_input": "1200"})
    chans = discover_hwmon(tmp_path)
    vals = read_hwmon(chans)
    assert vals["k10temp/Tctl"] == pytest.approx(62.125)
    assert not any(k.startswith("hid") for k in vals)
    assert vals["nvme/Sensor 1"] is None
    assert vals["amdgpu/power1"] == pytest.approx(0.006)
    assert vals["amdgpu/fan1"] == 1200


def test_rapl_wraparound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """カウンタが折り返しても正の電力になる。"""
    d = tmp_path / "intel-rapl:0"
    d.mkdir()
    (d / "name").write_text("package-0\n")
    (d / "max_energy_range_uj").write_text("1000000\n")
    (d / "energy_uj").write_text("900000\n")
    times = iter([10.0, 11.0])
    monkeypatch.setattr("stress_thermal.sensors.time.monotonic", lambda: next(times))
    r = RaplReader(root=tmp_path)
    assert r.available
    assert r.read() == {"rapl/package-0_w": None}  # 初回は基準値のみ
    (d / "energy_uj").write_text("100000\n")  # 900000 → 1000000 で折り返して 100000 (差 200000μJ)
    assert r.read()["rapl/package-0_w"] == pytest.approx(0.2)


def test_physical_cores_picks_first_sibling(tmp_path: Path) -> None:
    """SMT の兄弟のうち小さい番号を代表にする。"""
    for cpu, sib in [(0, "0,2"), (1, "1,3"), (2, "0,2"), (3, "1,3")]:
        t = tmp_path / f"cpu{cpu}" / "topology"
        t.mkdir(parents=True)
        (t / "thread_siblings_list").write_text(sib + "\n")
    assert physical_cores(tmp_path) == [0, 1]


@pytest.mark.parametrize(
    ("line", "hit"),
    [
        ("stress-ng: fail:  [1234] cpu: fft verification failed", True),
        ("stress-ng: info:  [1] passed: 32: cpu (16) matrix (16)", False),
        ("stress-ng: info:  [1] failed: 0", False),
        ("stress-ng: info:  [1] failed: 2: cpu (2)", True),
        ("fail: 行列積の結果が基準と一致しない (iter=200)", True),
        ("  read: IOPS=17.9k, BW=17.5GiB/s; err= 0", False),
    ],
)
def test_fail_pattern(line: str, hit: bool) -> None:
    """stress-ng / gpu_load の失敗行だけを拾い、正常行は拾わない。"""
    assert bool(FAIL_PATTERN.search(line)) is hit


def test_aggregate_and_metrics(tmp_path: Path) -> None:
    """フェーズごとの最大・平均と、温度上限付近の割合を出す。"""
    csv_path = tmp_path / "samples.csv"
    csv_path.write_text(
        "time,elapsed_s,phase,sub,k10temp/Tctl,rapl/package-0_w,gpu0/temp,gpu0/power_w,gpu0/clk_reasons,nvme:nvme0/Composite\n"
        "t,0,idle,,50,30,40,20,1,45\n"
        "t,1,load,,84.5,140,70,400,4,60\n"
        "t,2,load,,85,142,72,420,32,62\n"
        "t,3,load,,80,,,,,\n"
    )
    g = aggregate(csv_path, cpu_temp_limit=85)
    assert g["load"].columns["k10temp/Tctl"].max == 85
    assert g["load"].hot_rows == 2
    m = key_metrics(g["load"])
    assert m["CPU 電力 最大/平均"] == "142/141W"
    assert m["GPU0 制限"] == "SwPowerCap,SwThermal"
    assert m["nvme0 最高"] == "62℃"
    assert m["上限付近の割合"] == "67%"


def test_board_sensors_in_metrics(tmp_path: Path) -> None:
    """マザーボードのサーミスタは個別に、ファンは回っているものだけ出す。"""
    csv_path = tmp_path / "samples.csv"
    csv_path.write_text(
        "time,elapsed_s,phase,sub,nct6686/Thermistor 14,nct6686/AMD TSI Addr 98h,nct6686/fan1,nct6686/fan2\n"
        "t,0,load,,61,52,900,0\n"
        "t,1,load,,63,80,1100,0\n"
    )
    m = key_metrics(aggregate(csv_path)["load"])
    assert m["MB Thermistor 14"] == "63℃"
    assert m["fan1 最高/平均"] == "1100/1000rpm"
    assert "fan2 最高/平均" not in m
    assert not any("TSI" in k for k in m)


def test_unconnected_thermistor_is_dropped(tmp_path: Path) -> None:
    """未接続サーミスタの -40℃ は None にする。"""
    _make_hwmon(tmp_path, 0, "nct6686", {"temp3_input": "-40000", "temp3_label": "Thermistor 16"})
    assert read_hwmon(discover_hwmon(tmp_path))["nct6686/Thermistor 16"] is None


def _coretemp(root: Path, package: bool = True) -> dict[str, float | None]:
    """2ソケットの Intel の hwmon を模したファイルを作り、読んだ値を返す。"""
    for i, (pkg, core) in enumerate([("70000", "68000"), ("84000", "83000")]):
        files = {"temp2_input": core, "temp2_label": f"Core {i * 8}"}
        if package:
            files |= {"temp1_input": pkg, "temp1_label": f"Package id {i}"}
        _make_hwmon(root, i, "coretemp", files)
    return read_hwmon(discover_hwmon(root))


@pytest.mark.parametrize(("package", "expected"), [(True, "84℃"), (False, "83℃")])
def test_intel_coretemp_is_summarized(tmp_path: Path, package: bool, expected: str) -> None:
    """Intel (coretemp) でも CPU の温度と上限付近の割合が出る。Package の無い CPU ではコアの温度を使う。"""
    vals = _coretemp(tmp_path / "hwmon", package)
    csv_path = tmp_path / "samples.csv"
    with csv_path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "elapsed_s", "phase", "sub", *vals])
        w.writerow(["t", 0, "load", "", *vals.values()])
        w.writerow(["t", 1, "load", "", *[40.0] * len(vals)])
    m = key_metrics(aggregate(csv_path, cpu_temp_limit=84)["load"])
    assert (m["CPU 温度 最高"], m["コア 最高"], m["上限付近の割合"]) == (expected, "83℃", "50%")
    assert "Tctl 最高" not in m
    assert status_line(vals).startswith(f"CPU 温度 {expected}")


def test_intel_summary_and_core_table(tmp_path: Path, fake_commands: Path) -> None:
    """集計のやり直しで、表の見出しとコアごとの表も Intel に合わせる。"""
    (tmp_path / "config.yaml").write_text("cpu_temp_limit: 100\n")
    (tmp_path / "samples.csv").write_text("time,elapsed_s,phase,sub,coretemp/Package id 0,coretemp/Core 0\nt,0,core,cpu0,77,75\n")
    subprocess.run([sys.executable, "-m", "stress_thermal.cli", "--summarize", str(tmp_path)], capture_output=True, check=True)
    md = (tmp_path / "summary.md").read_text()
    assert "| CPU 温度 最高 | 77℃ |" in md
    assert "| コア | 結果 | クロック最高 | CPU 温度 最高 | CPU 電力最大 |" in md and "| cpu0 | - | - | 77℃ | - |" in md
    assert "Tctl" not in md


def test_status_line_for_amd() -> None:
    """AMD の進捗表示は Tctl のまま。"""
    assert status_line({"k10temp/Tctl": 62.1, "coretemp/x": 1}).startswith("Tctl 62℃ | CPU - -")
    assert status_line({}).startswith("Tctl - | ")


class FakeSensors:
    """決めた値を順に返すセンサー (最後の値を繰り返す)。"""

    def __init__(self, *values: dict[str, float | None]) -> None:
        self.values = list(values)

    def sample(self) -> dict[str, float | None]:
        """次の値を返す。"""
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


def run_sampler(path: Path, *values: dict[str, float | None]) -> list[dict[str, str]]:
    """短い間隔で少しだけ記録し、CSV の行を返す。"""
    s = Sampler(FakeSensors(*values), path, 0.01)  # type: ignore[arg-type]
    s.start()
    time.sleep(0.2)
    s.stop()
    s.join(timeout=5)
    assert not s.is_alive()
    with path.open() as f:
        return list(csv.DictReader(f))


def test_sampler_can_be_stopped_and_joined(tmp_path: Path) -> None:
    """記録スレッドを止めて join できる (Python 3.12 以前で TypeError になっていた)。"""
    rows = run_sampler(tmp_path / "s.csv", {"a": 1.0})
    assert rows and rows[0]["a"] == "1.0"


# ---- CLI を偽のコマンドで動かすテスト ----


def write_config(path: Path, phases: list[dict[str, Any]], **extra: Any) -> Path:
    """テスト用の設定ファイル (JSON は YAML としても読める)。"""
    path.write_text(json.dumps({"interval": 0.1, "grace": 1, "scratch_dir": str(path.parent / "scratch"), "phases": phases, **extra}))
    return path


@pytest.fixture
def fake_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """外部コマンド (sudo・nvidia-smi など) を、何もしない偽物に差し替える。"""
    fake = tmp_path / "bin"
    fake.mkdir()
    for name in ("sudo", "nvidia-smi", "sensors", "stress-ng", "journalctl"):
        (fake / name).write_text("#!/bin/sh\nexit 0\n")
        (fake / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    return fake


def default_sigint() -> None:
    """テスト自体がバックグラウンドで動くと SIGINT が無視の設定になり、子にも引き継がれるので戻す。"""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def alive(pid: int) -> bool:
    """プロセスが動いているか (ゾンビは終わったとみなす)。"""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_load_is_stopped_when_interrupted(tmp_path: Path, fake_commands: Path, sig: signal.Signals) -> None:
    """Ctrl+C・kill・端末の切断のどれでも負荷を残さず、それまでの結果を保存する。"""
    pid_file = tmp_path / "pid"
    # シェルは SIGTERM ですぐ終わるが、子は SIGTERM を無視する負荷
    child = f"import os,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    cfg = write_config(tmp_path / "c.yaml", [
        {"name": "first", "duration": 1, "commands": ["true"]},
        {"name": "load", "duration": 60, "commands": [f'{sys.executable} -c "{child}"; true']},
    ])
    out = tmp_path / "out"
    proc = subprocess.Popen([sys.executable, "-m", "stress_thermal.cli", "--config", str(cfg), "--out", str(out)],
                            preexec_fn=default_sigint, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid = 0
    try:
        deadline = time.monotonic() + 20
        while not (pid_file.exists() and pid_file.read_text()):
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.05)
        pid = int(pid_file.read_text())
        proc.send_signal(sig)
        assert proc.wait(timeout=20) == 1
        assert not alive(pid)
        assert [r["phase"] for r in json.loads((out / "results.json").read_text())] == ["first"]
        assert json.loads((out / "extra.json").read_text())["aborted"] is True
    finally:
        proc.kill()
        if pid and alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_results_survive_a_freeze_and_can_be_summarized(tmp_path: Path, fake_commands: Path) -> None:
    """途中で突然止まっても (固まった場合の代わりに SIGKILL)、終わったフェーズの結果を集計できる。"""
    cfg = write_config(tmp_path / "c.yaml", [
        {"name": "first", "duration": 1, "commands": ["true"]},
        {"name": "load", "duration": 60},
    ])
    out = tmp_path / "out"
    cmd = [sys.executable, "-m", "stress_thermal.cli", "--config", str(cfg)]
    proc = subprocess.Popen([*cmd, "--out", str(out)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 20
        while "load" not in ((out / "samples.csv").read_text() if (out / "samples.csv").exists() else ""):
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.05)
    finally:
        proc.kill()
        proc.wait()
    # 固まった直後のファイルの末尾には、書きかけの行や NUL が残ることがある
    with (out / "samples.csv").open("ab") as f:
        f.write(b"2026-01-01T00:00:00,9.9,load,,-\n2026-01-0\n" + b"\0" * 64)
    assert subprocess.run([*cmd, "--summarize", str(out)], capture_output=True).returncode == 0
    assert json.loads((out / "summary.json").read_text())["verdict"] == {"first": "OK"}
    assert "未確認" in (out / "summary.md").read_text()


# 途中から samples.csv への書き込みだけを /dev/full (常に「空きがありません」になる) に向けて CLI を動かす。
# 引数: 失敗し始めるフェーズ名、結果のファイルも書けなくするか (0/1)、以降は CLI の引数
DISK_FULL = """
import sys
from stress_thermal import cli, runner

class Csv:
    class DictWriter(runner.csv.DictWriter):
        def writerow(self, row):
            super().writerow(row)
            if row["phase"] == sys.argv[1]:
                with open("/dev/full", "w") as f:
                    f.write("x")
    DictReader = runner.csv.DictReader

runner.csv = Csv
if sys.argv[2] == "1":
    def full(path, data):
        with open("/dev/full", "w") as f:
            f.write("x")
    save = cli.save_json
    cli.save_json = lambda path, data: (full if path.name == "extra.json" else save)(path, data)
sys.exit(cli.main(sys.argv[3:]))
"""


@pytest.mark.parametrize("results_fail", ["0", "1"])
def test_load_is_stopped_when_recording_fails(tmp_path: Path, fake_commands: Path, results_fail: str) -> None:
    """ディスクが一杯で記録できなくなったら、負荷を止めて失敗で終わる。終わったフェーズは集計できる。"""
    pid_file = tmp_path / "pid"
    cfg = write_config(tmp_path / "c.yaml", [
        {"name": "first", "duration": 1, "commands": ["true"]},
        {"name": "load", "duration": 60, "commands": [f"echo $$ > {pid_file}; exec sleep 60"]},
        {"name": "never", "duration": 60},
    ])
    out = tmp_path / "out"
    t0 = time.monotonic()
    res = subprocess.run([sys.executable, "-c", DISK_FULL, "load", results_fail, "--config", str(cfg), "--out", str(out)],
                         capture_output=True, text=True, timeout=40)
    assert res.returncode == 1 and time.monotonic() - t0 < 30
    assert "Traceback" not in res.stderr
    assert "No space left" in (out / "run.log").read_text()
    assert not pid_file.exists() or not alive(int(pid_file.read_text()))
    assert [r["phase"] for r in json.loads((out / "results.json").read_text())] == ["first"]
    # 書きかけの extra.json を残さず、空きができた後に集計し直せる
    subprocess.run([sys.executable, "-m", "stress_thermal.cli", "--summarize", str(out)], capture_output=True, check=True)
    assert json.loads((out / "summary.json").read_text())["verdict"] == {"first": "OK"}


def test_recording_failure_at_the_very_end_is_not_a_success(tmp_path: Path, fake_commands: Path) -> None:
    """最後のフェーズの終わり際に記録が止まっても、成功 (終了コード 0) にしない。"""
    # 1秒のフェーズでは、記録が止まったことを見る前に時間が来る
    cfg = write_config(tmp_path / "c.yaml", [{"name": "load", "duration": 1}], interval=0.5)
    res = subprocess.run([sys.executable, "-c", DISK_FULL, "load", "0", "--config", str(cfg), "--out", str(tmp_path / "out")],
                         capture_output=True, text=True, timeout=40)
    assert res.returncode == 1


@pytest.mark.parametrize("only", ["frist", "first,laod", ","])
def test_only_rejects_unknown_phase(tmp_path: Path, fake_commands: Path, only: str) -> None:
    """--only の打ち間違いを、成功 (終了コード 0) にしない。"""
    cfg = write_config(tmp_path / "c.yaml", [{"name": "first", "duration": 1}, {"name": "load", "duration": 1}])
    res = subprocess.run([sys.executable, "-m", "stress_thermal.cli", "--config", str(cfg), "--out", str(tmp_path / "out"), "--only", only], capture_output=True, text=True, timeout=30)
    assert res.returncode != 0
    assert "first, load" in res.stderr
    assert not (tmp_path / "out").exists()


def test_only_allows_spaces_after_comma(tmp_path: Path, fake_commands: Path) -> None:
    """「a, b」のように空白を入れても両方のフェーズを動かす。"""
    cfg = write_config(tmp_path / "c.yaml", [{"name": n, "duration": 1} for n in ("a", "b", "c")])
    subprocess.run([sys.executable, "-m", "stress_thermal.cli", "--config", str(cfg), "--out", str(tmp_path / "out"), "--only", "a, b"], capture_output=True, timeout=30, check=True)
    assert [r["phase"] for r in json.loads((tmp_path / "out" / "results.json").read_text())] == ["a", "b"]


def test_summarize_uses_config_of_the_run(tmp_path: Path, fake_commands: Path) -> None:
    """集計のやり直しでは、計測したときの温度上限を使う。"""
    (tmp_path / "config.yaml").write_text("cpu_temp_limit: 95\n")
    (tmp_path / "samples.csv").write_text("time,elapsed_s,phase,sub,k10temp/Tctl\nt,0,load,,90\n")
    subprocess.run([sys.executable, "-m", "stress_thermal.cli", "--summarize", str(tmp_path)], capture_output=True, check=True)
    assert json.loads((tmp_path / "summary.json").read_text())["metrics"]["load"]["上限付近の割合"] == "0%"


def test_sampler_adds_columns_that_appear_later(tmp_path: Path) -> None:
    """最初の読み取りで取れなかったセンサーも、取れるようになった時点から記録する。"""
    rows = run_sampler(tmp_path / "s.csv", {"a": 1.0}, {"a": 2.0, "gpu0/temp": 50.0}, {"a": 3.0})
    assert [r["a"] for r in rows[:3]] == ["1.0", "2.0", "3.0"]
    assert [r["gpu0/temp"] for r in rows[:3]] == ["", "50.0", ""]


# ---- 指定した温度で止める ----


class Clock:
    """テストから進める時計。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 100.0
        monkeypatch.setattr("stress_thermal.runner.time.monotonic", lambda: self.now)

    def feed(self, guard: TempGuard, *temps: float | None, col: str = "k10temp/Tctl") -> None:
        """1秒おきに温度を渡す。"""
        for t in temps:
            guard.update({"phase": "load", "sub": "", col: t})
            self.now += 1


def make_guard(row: dict[str, Any], **cfg: Any) -> TempGuard:
    """設定から作り、開始前の確認まで済ませる。"""
    guard = TempGuard.from_config(cfg)
    assert guard is not None and guard.missing(row) == []
    guard.expect(row)
    return guard


def test_temperature_limit_is_off_by_default() -> None:
    """指定が無ければ見張らない (集計用の cpu_temp_limit では止めない)。"""
    assert TempGuard.from_config({"cpu_temp_limit": 85, "cpu_stop_temp": None}) is None


def test_temperature_spike_does_not_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """一瞬の跳ねでは止めず、続いたときだけ止める。読めなかった回は、下回ったとはみなさない。"""
    clock = Clock(monkeypatch)
    guard = make_guard({"k10temp/Tctl": 50.0}, cpu_stop_temp=95, stop_temp_seconds=3)
    clock.feed(guard, 99, 99, 99, 94, 99, None, 99)
    guard.check()
    clock.feed(guard, 95)
    with pytest.raises(OverheatError, match="k10temp/Tctl が 95℃"):
        guard.check()


def test_temperature_limit_watches_the_right_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """GPU は最も高い1枚で判断し、GPU のメモリやほかのセンサーでは止めない。"""
    clock = Clock(monkeypatch)
    row: dict[str, Any] = {"coretemp/Package id 0": 60.0, "gpu0/temp": 60.0, "gpu1/temp": 60.0}
    guard = make_guard(row, cpu_stop_temp=90, gpu_stop_temp=80, stop_temp_seconds=0)
    guard.update({**row, "gpu0/mem_temp": 99.0, "nvme:nvme0/Composite": 99.0, "coretemp/Core 0": 99.0})
    guard.check()
    clock.feed(guard, 80, col="gpu1/temp")
    with pytest.raises(OverheatError, match="gpu1/temp"):
        guard.check()


def test_losing_a_watched_sensor_stops_the_load(monkeypatch: pytest.MonkeyPatch) -> None:
    """途中から読めなくなったら止める。2枚の GPU の片方だけが消えた場合も気付く。"""
    clock = Clock(monkeypatch)
    guard = make_guard({"gpu0/temp": 60.0, "gpu1/temp": 60.0}, gpu_stop_temp=90)
    clock.feed(guard, *[60.0] * 30, col="gpu0/temp")
    guard.check()  # 30秒までは待つ (nvidia-smi の一時的な時間切れ)
    clock.feed(guard, 60.0, 60.0, col="gpu0/temp")
    with pytest.raises(RecordingError, match="gpu1/temp"):
        guard.check()


@pytest.fixture
def hot_gpu(fake_commands: Path) -> Path:
    """温度をファイルで決められる偽の GPU。"""
    temp = fake_commands / "temp"
    temp.write_text("50")
    (fake_commands / "nvidia-smi").write_text(
        f'#!/bin/sh\ncase "$*" in *temperature.gpu*) echo "0, $(cat {temp}), N/A, 100, 1000, 50, 100, 0x0" ;; esac\n')
    return temp


def run_cli(cfg: Path, out: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """CLI を最後まで動かす。"""
    return subprocess.run([sys.executable, "-m", "stress_thermal.cli", "--config", str(cfg), "--out", str(out), *args],
                          capture_output=True, text=True, timeout=40)


def test_load_is_stopped_at_the_temperature_limit(tmp_path: Path, hot_gpu: Path) -> None:
    """達したら負荷を止め、終了コードと結果から分かる。集計し直しても残る。"""
    pid_file = tmp_path / "pid"
    cfg = write_config(tmp_path / "c.yaml", [
        {"name": "first", "duration": 1, "commands": ["true"]},
        {"name": "load", "duration": 60, "commands": [f"echo $$ > {pid_file}; echo 91 > {hot_gpu}; exec sleep 60"]},
        {"name": "never", "duration": 60},
    ], stop_temp_seconds=0.3)
    out = tmp_path / "out"
    t0 = time.monotonic()
    assert run_cli(cfg, out, "--gpu-stop-temp", "90").returncode == 3
    assert time.monotonic() - t0 < 30
    assert not alive(int(pid_file.read_text()))
    assert "gpu_stop_temp: 90" in (out / "config.yaml").read_text()
    subprocess.run([sys.executable, "-m", "stress_thermal.cli", "--summarize", str(out)], capture_output=True, check=True)
    summary = json.loads((out / "summary.json").read_text())
    assert summary["verdict"] == {"first": "OK", "load": "STOP"}
    assert (summary["temp_stop"]["sensor"], summary["temp_stop"]["temp"]) == ("gpu0/temp", 91)
    assert "温度で停止" in (out / "summary.md").read_text()


def test_temperature_is_watched_while_waiting_for_slow_commands(tmp_path: Path, hot_gpu: Path) -> None:
    """フェーズの時間を過ぎても終わらない負荷を待つ間 (grace) も見張る。"""
    cfg = write_config(tmp_path / "c.yaml", [
        {"name": "load", "duration": 1, "commands": [f"sleep 2; echo 91 > {hot_gpu}; exec sleep 60"]},
    ], grace=60, gpu_stop_temp=90, stop_temp_seconds=0.3)
    t0 = time.monotonic()
    assert run_cli(cfg, tmp_path / "out").returncode == 3
    assert time.monotonic() - t0 < 30


def test_hot_gpu_does_not_stop_without_the_setting(tmp_path: Path, hot_gpu: Path) -> None:
    """指定しなければ、熱くても今までどおり最後まで動く。"""
    hot_gpu.write_text("99")
    cfg = write_config(tmp_path / "c.yaml", [{"name": "load", "duration": 1, "commands": ["true"]}])
    assert run_cli(cfg, tmp_path / "out").returncode == 0
    assert "temp_stop" not in json.loads((tmp_path / "out" / "extra.json").read_text())


@pytest.mark.parametrize(("setting", "message"), [
    ({"gpu_stop_temp": 90}, "GPU の温度を読めません"),
    ({"gpu_stop_temp": "90C"}, "数値で指定"),
    ({"cpu_stop_temp": 200}, "150 より小さい"),
    ({"cpu_stop_temp": 90, "stop_temp_seconds": -1}, "0 以上"),
])
def test_bad_temperature_limit_fails_before_the_load(tmp_path: Path, fake_commands: Path, setting: dict[str, Any], message: str) -> None:
    """温度を読めない・値がおかしい場合は、負荷を始める前に止まる。"""
    started = tmp_path / "started"
    cfg = write_config(tmp_path / "c.yaml", [{"name": "load", "duration": 1, "commands": [f"touch {started}"]}], **setting)
    res = run_cli(cfg, tmp_path / "out")
    assert res.returncode == 1 and message in res.stderr
    assert not started.exists() and not (tmp_path / "out").exists()


# ---- scripts/gpu_power_sweep.sh ----

SWEEP = Path(__file__).resolve().parents[1] / "scripts" / "gpu_power_sweep.sh"


@pytest.fixture
def fake_gpu(fake_commands: Path) -> Path:
    """電力上限 300W の GPU に見える nvidia-smi と、uv の代わりの負荷。"""
    (fake_commands / "nvidia-smi").write_text(
        '#!/bin/bash\ncase "$*" in\n  *"-l 1"*) exec sleep 60 ;;\n  *power.limit*) echo 300.00 ;;\n  *) echo "Fake GPU, 1" ;;\nesac\n')
    (fake_commands / "sudo").write_text(f'#!/bin/sh\necho "$*" >> {fake_commands}/sudo.log\n')
    (fake_commands / "uv").write_text(f'#!/bin/sh\necho $$ > {fake_commands}/load.pid\nexec sleep "${{FAKE_LOAD:-0}}"\n')
    (fake_commands / "uv").chmod(0o755)
    return fake_commands


def test_power_sweep_continues_when_load_is_too_short(tmp_path: Path, fake_gpu: Path) -> None:
    """性能の行 (30秒ごと) が1つも出ない短い負荷でも、途中で黙って終わらず全段を試す。"""
    out = tmp_path / "sweep"
    subprocess.run(["bash", str(SWEEP), "-t", "1", "-o", str(out), "300", "200"], capture_output=True, check=True, timeout=30)
    rows = (out / "summary.md").read_text().splitlines()[2:]
    assert [r.split(" | ")[:2] for r in rows] == [["| 300W", "-"], ["| 200W", "-"]]
    assert (fake_gpu / "sudo.log").read_text().splitlines()[-1].endswith("-pl 300")  # 元の上限に戻す


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_power_sweep_stops_load_when_interrupted(tmp_path: Path, fake_gpu: Path, monkeypatch: pytest.MonkeyPatch, sig: signal.Signals) -> None:
    """途中で止められたら、負荷を止めて電力上限を戻す。"""
    monkeypatch.setenv("FAKE_LOAD", "60")
    proc = subprocess.Popen(["bash", str(SWEEP), "-o", str(tmp_path / "sweep"), "200"],
                            preexec_fn=default_sigint, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid_file = fake_gpu / "load.pid"
    deadline = time.monotonic() + 20
    while not (pid_file.exists() and pid_file.read_text().strip()):
        assert time.monotonic() < deadline and proc.poll() is None
        time.sleep(0.05)
    proc.send_signal(sig)
    try:
        assert proc.wait(timeout=20) != 0
    finally:
        proc.terminate()
    assert not alive(int(pid_file.read_text()))
    assert (fake_gpu / "sudo.log").read_text().splitlines()[-1].endswith("-pl 300")
