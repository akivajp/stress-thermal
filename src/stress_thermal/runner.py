"""フェーズの実行 (負荷コマンドの起動・停止) と、並行して動くセンサーの記録スレッド。"""

from __future__ import annotations

import csv
import logging
import math
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TextIO

from .report import cpu_temp_columns
from .sensors import TEMP_VALID_RANGE, SensorSet, physical_cores

log = logging.getLogger("stress_thermal")

# 負荷コマンドのログから「計算結果の不一致・失敗」を拾う正規表現。
# stress-ng は検証失敗時に "fail:" 行を出し、最後に "failed: N" (N>0) を出す。
FAIL_PATTERN = re.compile(r"fail:|verif\w* fail|failed: *[1-9]|error:|Segmentation|Illegal instruction", re.I)


@dataclass
class CommandResult:
    """1本の負荷コマンドの結果。"""

    command: str
    log_path: str
    returncode: int | None = None
    killed: bool = False  # 時間内に終わらず止めたか
    fail_lines: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """終了コード 0 かつ失敗行なしなら True。"""
        return self.returncode == 0 and not self.fail_lines


@dataclass
class PhaseResult:
    """1フェーズ (per_core の場合は1コア分) の結果。"""

    phase: str
    sub: str
    start: float
    end: float = 0.0
    commands: list[CommandResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """全コマンドが成功したら True (コマンドなしのアイドルも True)。"""
        return all(c.ok for c in self.commands)


class RecordingError(RuntimeError):
    """センサーの記録を続けられなくなった (ディスクが一杯など)。"""


class OverheatError(RuntimeError):
    """指定した温度に達したため、負荷を止める。"""


class TempGuard:
    """指定した温度に達したか、温度を読めなくなったかを見張る。

    一瞬の値の跳ねでは止めず、上限以上が hold 秒続いたら止める (最低でも2回続けて読んだ値で決める。hold=0 なら1回)。
    CPU は集計と同じ列 (AMD は Tctl、Intel は Package)、GPU は全 GPU の中で最も高い温度を使う。
    """

    def __init__(self, limits: dict[str, float], hold: float = 5.0, lost_after: float = 30.0) -> None:
        self.limits = limits  # "CPU" / "GPU" -> 止める温度 [℃]
        self.hold = hold
        self.lost_after = lost_after  # 読めない状態がこの秒数続いたら、保護できないとみなす
        self.tripped: dict[str, Any] | None = None  # 達したときの記録 (extra.json にそのまま入れる)
        self._over_since: dict[str, float] = {}
        self._last_ok: dict[str, float] = {}  # 列名 -> 最後に読めた時刻。開始前に読めた列だけを見張る

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> TempGuard | None:
        """設定から作る。どちらの温度も指定が無ければ None。おかしな値は ValueError にする。"""
        def number(key: str, default: float | None = None) -> float | None:
            v = cfg.get(key)
            if v is None:
                return default
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"{key} は数値で指定してください: {v!r}")
            return float(v)

        limits: dict[str, float] = {}
        for name, key in (("CPU", "cpu_stop_temp"), ("GPU", "gpu_stop_temp")):
            if (v := number(key)) is not None:
                if not 0 < v < TEMP_VALID_RANGE[1]:  # 範囲外の温度は読み取りの時点で捨てるので、指定しても止まらない
                    raise ValueError(f"{key} は 0 より大きく {TEMP_VALID_RANGE[1]:.0f} より小さい値にしてください: {v:g}")
                limits[name] = v
        hold = number("stop_temp_seconds", 5.0)
        assert hold is not None
        if hold < 0:
            raise ValueError(f"stop_temp_seconds は 0 以上にしてください: {hold:g}")
        # サンプリング間隔が長いときは、1〜2回読めなかっただけで止めない
        return cls(limits, hold, max(30.0, 3 * float(cfg.get("interval", 1.0)))) if limits else None

    @staticmethod
    def _columns(name: str, row: dict[str, Any]) -> list[str]:
        """見張る温度の列のうち、値を読めているもの。"""
        cols = cpu_temp_columns(row) if name == "CPU" else [c for c in row if re.fullmatch(r"gpu\d+/temp", c)]
        return [c for c in cols if row[c] is not None]

    def missing(self, row: dict[str, Any]) -> list[str]:
        """温度を指定したのに読めないもの ("CPU" / "GPU")。"""
        return [name for name in self.limits if not self._columns(name, row)]

    def expect(self, row: dict[str, Any]) -> None:
        """開始前に読めた列を、以後ずっと読めるべきものとして覚える。"""
        self._last_ok = {c: time.monotonic() for name in self.limits for c in self._columns(name, row)}

    def restart_clock(self) -> None:
        """読めない時間の起点を今にする (開始前の環境の記録に時間がかかっても、読めないとみなさない)。"""
        self._last_ok = dict.fromkeys(self._last_ok, time.monotonic())

    def update(self, row: dict[str, Any]) -> None:
        """サンプルを1つ受け取る (記録スレッドから呼ぶ)。"""
        now = time.monotonic()
        for name, limit in self.limits.items():
            cols = self._columns(name, row)
            self._last_ok.update({c: now for c in cols if c in self._last_ok})
            if not cols:
                continue  # 読めなかった回は、上限を下回ったとはみなさない
            col = max(cols, key=lambda c: row[c])
            if row[col] < limit:
                self._over_since.pop(name, None)
                continue
            since = self._over_since.setdefault(name, now)
            if self.tripped is None and now - since >= self.hold:
                self.tripped = {"sensor": col, "temp": row[col], "limit": limit, "seconds": self.hold,
                                "time": row.get("time"), "phase": row.get("phase", ""), "sub": row.get("sub", "")}

    def check(self) -> None:
        """達していたら OverheatError、温度を読めない状態が続いていたら RecordingError にする (負荷を動かす側から呼ぶ)。

        読めたかどうかは時刻で見るので、記録スレッドがセンサーの読み取りで止まったままでも気付ける。
        """
        if self.tripped is not None:
            raise OverheatError(describe_temp_stop(self.tripped))
        now = time.monotonic()
        if lost := [c for c, t in list(self._last_ok.items()) if now - t > self.lost_after]:
            raise RecordingError(f"見張っている温度を {self.lost_after:.0f} 秒以上読めません: {', '.join(sorted(lost))}")


def describe_temp_stop(stop: dict[str, Any]) -> str:
    """温度で止めた記録を1文にする。"""
    where = f"{stop['phase']}/{stop['sub']}" if stop["sub"] else stop["phase"]
    return f"{where} で {stop['sensor']} が {stop['temp']:g}℃ (止める温度 {stop['limit']:g}℃ 以上が {stop['seconds']:g} 秒続いた)"


class Sampler(threading.Thread):
    """一定間隔でセンサーを読み、CSV に1行ずつ追記するスレッド。

    最新値は `latest` から参照でき、進捗表示に使う。記録に失敗して止まったときは、原因が `error` に入る。
    """

    def __init__(self, sensors: SensorSet, csv_path: Path, interval: float, guard: TempGuard | None = None) -> None:
        super().__init__(daemon=True)
        self.sensors = sensors
        self.csv_path = csv_path
        self.interval = interval
        self.guard = guard  # 温度で止める設定がある場合だけ
        if guard:
            guard.restart_clock()
        self.phase = "init"
        self.sub = ""
        self.latest: dict[str, Any] = {}
        self.error: Exception | None = None
        # 名前を _stop にすると Thread の内部メソッドを上書きし、Python 3.12 以前では join() が TypeError になる
        self._stop_event = threading.Event()
        self.t0 = time.monotonic()

    def stop(self) -> None:
        """スレッドを止める (join は呼び出し側で行う)。"""
        self._stop_event.set()

    def run(self) -> None:
        """記録する。続けられなくなったら原因を error に残して終わる (負荷を止めるのは PhaseRunner)。"""
        try:
            self._record()
        except Exception as e:
            self.error = e

    def _record(self) -> None:
        """記録ループ。最初の1行に無かった列 (nvidia-smi の初回の時間切れなど) は、出てきた時点で足す。"""
        fields: list[str] = []
        f = self.csv_path.open("w", newline="")
        try:
            next_t = time.monotonic()
            while not self._stop_event.is_set():
                row: dict[str, Any] = {
                    "time": datetime.now().isoformat(timespec="seconds"),
                    "elapsed_s": round(time.monotonic() - self.t0, 1),
                    "phase": self.phase,
                    "sub": self.sub,
                }
                try:
                    vals = self.sensors.sample()
                except Exception as e:  # センサー読み取りの失敗で記録全体を止めない
                    log.warning("センサー読み取り失敗: %s", e)
                    vals = {}
                row.update({k: (None if v is None else round(v, 3)) for k, v in vals.items()})
                if new := [k for k in row if k not in fields]:
                    fields += new
                    f.close()
                    f = self._reopen_with(fields)
                csv.DictWriter(f, fieldnames=fields).writerow(row)
                f.flush()
                self.latest = row
                if self.guard:
                    self.guard.update(row)
                next_t += self.interval
                self._stop_event.wait(max(0.0, next_t - time.monotonic()))
        finally:
            f.close()

    def _reopen_with(self, fields: list[str]) -> TextIO:
        """列を fields にして CSV を書き直し (それまでの行は残す)、追記できる状態で開く。"""
        tmp = self.csv_path.with_name(f".{self.csv_path.name}.tmp")
        with self.csv_path.open(newline="") as src, tmp.open("w", newline="") as dst:
            writer = csv.DictWriter(dst, fieldnames=fields)
            writer.writeheader()
            writer.writerows(csv.DictReader(src))
        tmp.replace(self.csv_path)
        return self.csv_path.open("a", newline="")


def format_command(template: str, **kwargs: Any) -> str:
    """コマンド文字列のプレースホルダ ({duration}, {cpu}, {scratch} など) を埋める。"""
    return template.format(**kwargs)


def scan_fail_lines(log_path: Path, limit: int = 20) -> list[str]:
    """ログから失敗を示す行を最大 limit 行拾う。"""
    try:
        lines = log_path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    return [ln.strip() for ln in lines if FAIL_PATTERN.search(ln)][:limit]


def _kill_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    """プロセスグループごとシグナルを送る (シェル経由で起動した子も止めるため)。"""
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def _group_alive(proc: subprocess.Popen[bytes]) -> bool:
    """プロセスグループに1つでも残っているか (シェルが先に終わり、子だけが残ることもある)。"""
    if proc.poll() is None:
        return True
    try:
        os.killpg(proc.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def stop_groups(procs: list[subprocess.Popen[bytes]], timeout: float = 10.0) -> None:
    """プロセスグループごと SIGTERM で止め、timeout 秒で終わらないグループは SIGKILL で止める。"""
    for p in procs:
        _kill_group(p, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while (alive := [p for p in procs if _group_alive(p)]) and time.monotonic() < deadline:
        time.sleep(0.1)
    for p in alive:
        _kill_group(p, signal.SIGKILL)
    for p in procs:
        p.wait()


class PhaseRunner:
    """設定に従ってフェーズを順に実行する。"""

    def __init__(
        self,
        cfg: dict[str, Any],
        run_dir: Path,
        sampler: Sampler,
        scale: float = 1.0,
        on_tick: Callable[[str, float, float], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.run_dir = run_dir
        self.sampler = sampler
        self.scale = scale  # 動作確認用に全時間を縮める倍率
        self.on_tick = on_tick  # (表示名, フェーズ内経過秒, フェーズ長) を毎秒通知
        self.results: list[PhaseResult] = []
        self.scratch = Path(os.path.expanduser(cfg.get("scratch_dir", "~/.cache/stress-thermal")))
        self.scratch.mkdir(parents=True, exist_ok=True)
        (run_dir / "logs").mkdir(exist_ok=True)
        self._procs: list[subprocess.Popen[bytes]] = []

    def plan(self) -> list[tuple[str, str, int, list[str]]]:
        """(フェーズ名, サブ名, 秒数, コマンド列) のリストに展開する。per_core は1コア1項目。"""
        items: list[tuple[str, str, int, list[str]]] = []
        for ph in self.cfg["phases"]:
            if "per_core" in ph:
                dur = max(1, int(ph["per_core"] * self.scale))
                cores = ph.get("cores") or physical_cores()
                for cpu in cores:
                    items.append((ph["name"], f"cpu{cpu}", dur, [format_command(ph["command"], cpu=cpu, duration=dur, scratch=self.scratch)]))
            else:
                dur = max(1, int(ph["duration"] * self.scale))
                cmds = [format_command(c, duration=dur, scratch=self.scratch, nproc=os.cpu_count()) for c in ph.get("commands", [])]
                items.append((ph["name"], "", dur, cmds))
        return items

    def abort(self) -> None:
        """実行中の負荷コマンドをすべて止める (中断・例外のとき)。"""
        stop_groups(self._procs, timeout=5)
        self._procs = []

    def _check_recording(self) -> None:
        """記録が止まっていたら RecordingError にする (温度を記録できないまま負荷だけを続けない)。止める温度も確認する。"""
        if self.sampler.error is not None:
            raise RecordingError(f"センサーの記録が止まりました: {self.sampler.error}")
        if self.sampler.guard:
            self.sampler.guard.check()

    def run_item(self, phase: str, sub: str, duration: int, commands: list[str]) -> PhaseResult:
        """1項目を実行する。コマンドは duration 秒で自ら終わる前提で、超えたら grace 秒後に止める。"""
        self._check_recording()
        label = f"{phase}/{sub}" if sub else phase
        self.sampler.phase, self.sampler.sub = phase, sub
        res = PhaseResult(phase=phase, sub=sub, start=time.time())
        log.info("開始: %s (%d秒, コマンド%d本)", label, duration, len(commands))
        self._procs = []
        handles = []
        for i, cmd in enumerate(commands):
            safe = re.sub(r"[^\w.-]", "_", label)
            lp = self.run_dir / "logs" / f"{safe}-{i}.log"
            fh = lp.open("wb")
            fh.write(f"$ {cmd}\n".encode())
            fh.flush()
            log.info("  $ %s", cmd)
            p = subprocess.Popen(cmd, shell=True, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True, cwd=Path(__file__).resolve().parents[2])
            self._procs.append(p)
            handles.append(fh)
            res.commands.append(CommandResult(cmd, str(lp)))

        t0 = time.monotonic()
        reported: set[int] = set()
        while (el := time.monotonic() - t0) < duration:
            self._check_recording()
            if self.on_tick:
                self.on_tick(label, el, duration)
            # 予定より早く異常終了したコマンドはすぐ知らせる
            for i, p in enumerate(self._procs):
                if p.poll() not in (None, 0) and i not in reported and el < duration - 5:
                    reported.add(i)
                    log.error("  コマンド%dが %d 秒で異常終了 (rc=%s): %s", i, int(el), p.returncode, commands[i])
            time.sleep(min(1.0, duration - el))

        grace = float(self.cfg.get("grace", 60))
        deadline = time.monotonic() + grace
        for i, p in enumerate(self._procs):
            # 温度で止める設定があれば、終わるのを待つ間も見張る
            while self.sampler.guard and p.poll() is None and time.monotonic() < deadline:
                self._check_recording()
                time.sleep(0.1)
            try:
                p.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                log.warning("  時間内に終わらないため停止: %s", commands[i])
                res.commands[i].killed = True
                stop_groups([p])
            res.commands[i].returncode = p.returncode
        self._procs = []
        for fh in handles:
            fh.close()
        for c in res.commands:
            c.fail_lines = scan_fail_lines(Path(c.log_path))
            if c.killed:  # 止めたコマンドは終了コードが非0になるが、時間切れ自体は失敗扱いしない
                c.returncode = 0 if not c.fail_lines else c.returncode
        res.end = time.time()
        status = "OK" if res.ok else "NG"
        log.info("終了: %s → %s", label, status)
        for c in res.commands:
            if not c.ok:
                log.error("  NG (rc=%s): %s", c.returncode, c.command)
                for ln in c.fail_lines[:5]:
                    log.error("    %s", ln)
        self.results.append(res)
        return res
