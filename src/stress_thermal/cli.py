"""stress-thermal: ストレステストを流しながら CPU / GPU / SSD などの温度・電力を記録する CLI。

使い方の例:
    uv run stress-thermal --config configs/default.yaml
    uv run stress-thermal --scale 0.02 --only idle-start,cpu-all   # 短縮版で動作確認
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console
from rich.logging import RichHandler
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn, TimeRemainingColumn
from rich.table import Table

from .report import aggregate, cpu_temp_columns, cpu_temp_name, full_table, key_metrics, markdown_table
from .runner import OverheatError, PhaseResult, PhaseRunner, RecordingError, Sampler, TempGuard, describe_temp_stop
from .sensors import SensorSet

REPO = Path(__file__).resolve().parents[2]
console = Console()
log = logging.getLogger("stress_thermal")

EXIT_TEMP_STOP = 3  # 指定した温度に達して止めたときの終了コード (NG や中断の 1、引数の誤りの 2 と区別する)

# カーネルログから拾うハードウェアエラーのパターン (MCE / WHEA 相当)
HW_ERROR_PATTERN = r"mce:|machine check|hardware error|\[Hardware Error\]|EDAC|corrected error"
# 起動時に毎回出る情報行 (エラーではない) は除外する
HW_ERROR_IGNORE = r"MCE decoding enabled|EDAC MC: Ver:|EDAC .*: (Ver|Giving out device)"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """コマンドライン引数を解釈する。"""
    p = argparse.ArgumentParser(prog="stress-thermal", description="ストレステストを流しながら温度・電力を記録する")
    p.add_argument("--config", type=Path, help="フェーズ定義の YAML (既定: configs/default.yaml。--summarize では計測時に保存した config.yaml)")
    p.add_argument("--out", type=Path, help="出力ディレクトリ (既定: runs/<日時>)")
    p.add_argument("--only", help="実行するフェーズ名をカンマ区切りで指定 (既定: 全部)")
    p.add_argument("--scale", type=float, default=1.0, help="全フェーズの時間に掛ける倍率 (動作確認用に 0.02 など)")
    p.add_argument("--interval", type=float, help="サンプリング間隔 [秒] (設定ファイルより優先)")
    p.add_argument("--cpu-stop-temp", type=float, metavar="℃", help="CPU がこの温度に達したら負荷を止める (設定ファイルより優先。既定: 止めない)")
    p.add_argument("--gpu-stop-temp", type=float, metavar="℃", help="どれかの GPU がこの温度に達したら負荷を止める (設定ファイルより優先。既定: 止めない)")
    p.add_argument("--log", type=Path, help="ログファイル (既定: <出力ディレクトリ>/run.log)")
    p.add_argument("--summarize", type=Path, metavar="RUN_DIR", help="計測せず、既存の出力ディレクトリの集計だけやり直す")
    return p.parse_args(argv)


def setup_logging(log_path: Path) -> None:
    """コンソール (rich) とファイルの両方にログを出す。"""
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(fh)
    log.addHandler(RichHandler(console=console, show_path=False, log_time_format="%H:%M:%S"))


def sh(cmd: str, timeout: float = 30) -> str:
    """シェルコマンドを実行して標準出力を返す (失敗しても例外にしない)。"""
    try:
        return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, check=False).stdout.strip()
    except subprocess.TimeoutExpired:
        return ""


def nvme_thermal_counters() -> dict[str, dict[str, int]]:
    """各 NVMe の SMART のサーマルスロットリング回数・時間 (sudo -n nvme が使える場合のみ)。"""
    out: dict[str, dict[str, int]] = {}
    for dev in sorted(Path("/dev").glob("nvme[0-9]")):
        try:
            log_json = json.loads(sh(f"sudo -n nvme smart-log {dev} -o json") or "{}")
        except json.JSONDecodeError:
            continue
        # 警告温度・臨界温度の超過時間 [分] と、サーマルスロットリング (T1/T2) の回数・秒数
        keys = ("warning_temp_time", "critical_comp_time", "thm_temp1_trans_count", "thm_temp2_trans_count", "thm_temp1_total_time", "thm_temp2_total_time")
        vals = {k: int(log_json[k]) for k in keys if k in log_json}
        if vals:
            out[dev.name] = vals
    return out


def hw_errors_since(epoch: float | None) -> list[str]:
    """指定時刻以降 (None なら今回の起動以降) のカーネルログからハードウェアエラーの行を拾う。"""
    since = "-b" if epoch is None else f"--since @{int(epoch)}"
    text = sh(f"journalctl -k {since} --no-pager -o short-iso")
    return [ln for ln in text.splitlines() if re.search(HW_ERROR_PATTERN, ln, re.I) and not re.search(HW_ERROR_IGNORE, ln)]


def write_env(run_dir: Path, cfg: dict[str, Any], sensors: SensorSet) -> None:
    """実行環境のスナップショット (BIOS 設定メモ・HW 構成・センサー一覧) を env.md に書く。"""
    dmi = Path("/sys/class/dmi/id")
    rd = lambda n: (dmi / n).read_text().strip() if (dmi / n).exists() else "-"  # noqa: E731
    cpu_model = sh("grep -m1 'model name' /proc/cpuinfo | cut -d: -f2").strip()
    lines = [
        "# 実行環境",
        "",
        f"- 日時: {datetime.now().isoformat(timespec='seconds')}",
        f"- ホスト: {sh('hostname')} / カーネル {sh('uname -r')}",
        f"- マザーボード: {rd('board_vendor')} {rd('board_name')} / BIOS {rd('bios_version')} ({rd('bios_date')})",
        f"- CPU: {cpu_model}",
        f"- cpufreq ドライバ: {sh('cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver')} / EPP: {sh('cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference')}",
        f"- GPU: {sh('nvidia-smi --query-gpu=index,name,driver_version,power.limit --format=csv,noheader')}".replace("\n", " / "),
        f"- RAPL (CPU パッケージ電力): {'取得可' if sensors.rapl.available else '取得不可 (energy_uj が root 専用)'}",
        f"- stress-ng: {sh('stress-ng --version')}",
        "",
        "## 設定メモ",
        "",
        str(cfg.get("notes", "")).strip(),
        "",
        "## 記録した hwmon チャンネル",
        "",
        ", ".join(ch.key for ch in sensors.hwmon),
        "",
        "## sensors (開始時)",
        "",
        "```",
        sh("sensors"),
        "```",
    ]
    (run_dir / "env.md").write_text("\n".join(lines) + "\n")


def save_json(path: Path, data: Any) -> None:
    """JSON を書く (書きかけを残さないよう、別名に書いてから置き換える)。"""
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())  # 直後に機械が固まっても残るように
    tmp.replace(path)


def save_results(run_dir: Path, results: list[PhaseResult]) -> None:
    """フェーズごとの結果を results.json に書く。"""
    save_json(run_dir / "results.json", [
        {"phase": r.phase, "sub": r.sub, "start": r.start, "end": r.end, "ok": r.ok,
         "commands": [vars(c) for c in r.commands]} for r in results])


def prepare_guard(cfg: dict[str, Any], sensors: SensorSet) -> TempGuard | None:
    """止める温度の設定を確認する。指定があるのに温度を読めなければ、負荷を始める前に終わる。"""
    try:
        guard = TempGuard.from_config(cfg)
    except ValueError as e:
        sys.exit(str(e))
    if guard is None:
        return None
    for attempt in range(3):  # nvidia-smi は初回だけ時間切れになることがある
        if attempt:
            time.sleep(1)
        row = sensors.sample()
        if not (missing := guard.missing(row)):
            guard.expect(row)
            return guard
    sys.exit(f"止める温度が指定されていますが、{' と '.join(missing)} の温度を読めません。負荷は始めていません")


def summarize(run_dir: Path, cfg: dict[str, Any], extra: dict[str, Any] | None = None) -> None:
    """samples.csv を集計し、rich の表を表示して summary.md / summary.json に書く。"""
    limit = float(cfg.get("cpu_temp_limit", 85))
    groups = aggregate(run_dir / "samples.csv", cpu_temp_limit=limit)
    groups.pop("init", None)
    results = json.loads((run_dir / "results.json").read_text()) if (run_dir / "results.json").exists() else []
    verdict: dict[str, str] = {}
    for r in results:
        if not r["ok"]:
            verdict[r["phase"]] = "NG"
        verdict.setdefault(r["phase"], "OK")
    temp_stop = (extra or {}).get("temp_stop")
    if temp_stop and verdict.get(temp_stop["phase"]) != "NG":
        verdict[temp_stop["phase"]] = "STOP"  # 途中で止めたフェーズ。最後まで試せていないので OK にしない

    # 主要指標の表 (指標 × フェーズ。フェーズの方が少ないので列にする)
    metrics = {name: key_metrics(g) for name, g in groups.items()}
    cols = list(dict.fromkeys(k for m in metrics.values() for k in m))
    names = list(metrics)
    temp = cpu_temp_name({c for g in groups.values() for c in g.columns})  # AMD なら Tctl
    table = Table(title=f"フェーズ別の最高値 (上限付近 = {temp} ≥ {limit - 1:.0f}℃ だった時間の割合)")
    table.add_column("指標")
    for n in names:
        table.add_column(n, justify="right")
    verdict_row = [verdict.get(n, "-") for n in names]
    table.add_row("結果", *[{"OK": "[green]OK[/]", "NG": "[bold red]NG[/]", "STOP": "[bold red]STOP[/]"}.get(v, v) for v in verdict_row])
    md_rows = [["結果", *verdict_row]]
    for c in cols:
        row = [c] + [metrics[n].get(c, "-") or "-" for n in names]
        table.add_row(*row)
        md_rows.append(row)
    console.print(table)

    # per_core フェーズはコアごとの表も作る
    per_core = {k: g for k, g in aggregate(run_dir / "samples.csv", by_sub=True, cpu_temp_limit=limit).items() if "/cpu" in k}
    core_rows = []
    if per_core:
        ok_by_sub = {f"{r['phase']}/{r['sub']}": ("OK" if r["ok"] else "NG") for r in results if r["sub"]}
        if temp_stop and temp_stop["sub"]:
            ok_by_sub[f"{temp_stop['phase']}/{temp_stop['sub']}"] = "STOP"
        ct = Table(title="コアごとの単スレッド負荷")
        for h in ("コア", "結果", "クロック最高", f"{temp} 最高", "CPU 電力最大"):
            ct.add_column(h, justify="right")
        for k, g in per_core.items():
            m = key_metrics(g)
            row = [k.split("/")[-1], ok_by_sub.get(k, "-"), m["CPU クロック最高"], m.get(f"{temp} 最高", "-"), m["CPU 電力 最大/平均"].split("/")[0]]
            ct.add_row(*row)
            core_rows.append(row)
        console.print(ct)

    extra = extra or {}
    md = [
        "# ストレステスト結果",
        "",
        *([f"**温度で停止 (STOP)**: {describe_temp_stop(temp_stop)}", ""] if temp_stop else []),
        markdown_table(["指標"] + names, md_rows),
        "",
    ]
    if core_rows:
        md += ["## コアごとの単スレッド負荷", "", markdown_table(["コア", "結果", "クロック最高", f"{temp} 最高", "CPU 電力最大"], core_rows), ""]
    md += ["## ハードウェアエラー (カーネルログ)", ""]
    if "hw_errors" in extra:
        md += [f"- `{ln}`" for ln in extra["hw_errors"]] or ["- なし"]
    else:  # 計測の途中で機械が固まった場合など
        md.append("- 未確認 (計測が最後まで終わっていない)")
    md += ["", "## NVMe のサーマルスロットリング回数 (開始→終了)", ""]
    before, after = extra.get("nvme_before", {}), extra.get("nvme_after", {})
    # 変化した項目だけ出す (全部 0 のままなら「変化なし」)
    for d in sorted(after):
        b, a = before.get(d, {}), after[d]
        diff = [f"{k} {b.get(k)} → {v}" for k, v in a.items() if b.get(k) != v]
        md.append(f"- {d}: " + (", ".join(diff) if diff else "変化なし"))
    if not after:
        md.append("- 取得不可")
    md += ["", "## NG の詳細", ""]
    ng = [r for r in results if not r["ok"]]
    for r in ng:
        for c in r["commands"]:
            if not (c["returncode"] == 0 and not c["fail_lines"]):
                md.append(f"- {r['phase']}/{r['sub']} rc={c['returncode']} `{c['command']}`")
                md += [f"  - `{ln}`" for ln in c["fail_lines"][:5]]
    if not ng:
        md.append("- なし")
    header, rows = full_table(groups)
    md += ["", "## 全センサーの最大値 (平均)", "", markdown_table(header, rows), ""]
    (run_dir / "summary.md").write_text("\n".join(md))
    (run_dir / "summary.json").write_text(json.dumps({"metrics": metrics, "verdict": verdict, **extra}, ensure_ascii=False, indent=2))
    console.print(f"集計: {run_dir / 'summary.md'}")


def status_line(row: dict[str, Any]) -> str:
    """進捗表示用に、最新サンプルから主要な値を1行にまとめる。"""
    def g(k: str, unit: str) -> str:
        v = row.get(k)
        return "-" if v is None else f"{float(v):.0f}{unit}"
    temps = [float(row[k]) for k in cpu_temp_columns(row) if row[k] is not None]
    gpus = sorted({k.split("/")[0] for k in row if re.match(r"gpu\d+/temp$", k)})
    nvme = [float(v) for k, v in row.items() if re.match(r"nvme:.*/Composite$", k) and v is not None]
    parts = [
        f"{cpu_temp_name(row)} " + (f"{max(temps):.0f}℃" if temps else "-"),
        f"CPU {g('rapl/package-0_w', 'W')} {g('cpu/freq_max_mhz', 'MHz')}",
        *[f"{x.upper()} {g(x + '/temp', '℃')} {g(x + '/power_w', 'W')}" for x in gpus],
        f"NVMe {max(nvme):.0f}℃" if nvme else "NVMe -",
    ]
    fans = [f"{float(v):.0f}" for k, v in sorted(row.items()) if re.match(r"nct\d+/fan\d+$", k) and v]
    if fans:
        parts.append("FAN " + "/".join(fans) + "rpm")
    return " | ".join(parts)


def _interrupt(signum: int, frame: Any) -> None:
    """SIGTERM / SIGHUP を Ctrl+C と同じ扱いにする。"""
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    """エントリポイント。"""
    args = parse_args(argv)
    config = args.config or REPO / "configs" / "default.yaml"
    if args.summarize and not args.config and (args.summarize / "config.yaml").exists():
        config = args.summarize / "config.yaml"  # 温度上限などを計測時と揃える
    cfg: dict[str, Any] = yaml.safe_load(config.read_text())
    if args.interval is not None:
        cfg["interval"] = args.interval
    if args.cpu_stop_temp is not None:
        cfg["cpu_stop_temp"] = args.cpu_stop_temp
    if args.gpu_stop_temp is not None:
        cfg["gpu_stop_temp"] = args.gpu_stop_temp

    if args.summarize:
        extra_path = args.summarize / "extra.json"
        extra = json.loads(extra_path.read_text()) if extra_path.exists() else {}
        summarize(args.summarize, cfg, extra)
        return 0

    if args.only:
        names = {n.strip() for n in args.only.split(",") if n.strip()}
        known = [p["name"] for p in cfg["phases"]]
        # 打ち間違いのまま、何も試さずに「問題なし」で終わらないようにする
        if not names or (unknown := names - set(known)):
            sys.exit(f"--only に無いフェーズ名です: {', '.join(sorted(unknown)) if names else '(空)'} (あるもの: {', '.join(known)})")
        cfg["phases"] = [p for p in cfg["phases"] if p["name"] in names]
    sensors = SensorSet()
    guard = prepare_guard(cfg, sensors)
    run_dir = args.out or REPO / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(args.log or run_dir / "run.log")
    # 実際に使った設定を保存 (コマンドライン上書き後)
    (run_dir / "config.yaml").write_text(yaml.safe_dump({**cfg, "scale": args.scale}, allow_unicode=True, sort_keys=False))

    for tool in ("stress-ng", "nvidia-smi", "sensors"):
        if shutil.which(tool) is None:
            log.warning("%s が見つかりません", tool)
    if not sensors.rapl.available:
        log.warning("CPU パッケージ電力 (RAPL) を読めません。読むには: sudo chmod a+r /sys/class/powercap/intel-rapl:*/energy_uj (再起動で戻る)")
    if not any(ch.key.startswith("nct") for ch in sensors.hwmon):
        log.warning("マザーボードのセンサー (nct6775 / nct6683) が未ロードです。ファン回転数・基板温度は記録されません")
    write_env(run_dir, cfg, sensors)

    t_start = time.time()
    extra: dict[str, Any] = {"nvme_before": nvme_thermal_counters(), "hw_errors_boot_before_run": len(hw_errors_since(None))}
    sampler = Sampler(sensors, run_dir / "samples.csv", float(cfg.get("interval", 1.0)), guard)
    sampler.start()

    progress = Progress(
        TextColumn("[bold]{task.description}"), BarColumn(), TextColumn("{task.percentage:>3.0f}%"),
        TimeElapsedColumn(), TextColumn("残り"), TimeRemainingColumn(), TextColumn("{task.fields[status]}"),
        console=console, refresh_per_second=2,
    )
    runner = PhaseRunner(cfg, run_dir, sampler, scale=args.scale)
    plan = runner.plan()
    total = sum(d for _, _, d, _ in plan)
    log.info("出力先: %s (tail -f %s で経過を追える)", run_dir, run_dir / "run.log")
    log.info("予定: %d項目, 合計 %.1f分", len(plan), total / 60)
    if guard:
        log.info("止める温度: %s (%g秒続いたとき)", ", ".join(f"{k} {v:g}℃" for k, v in guard.limits.items()), guard.hold)
    for name, sub, dur, cmds in plan:
        log.info("  %-14s %-6s %5d秒  %s", name, sub, dur, " ; ".join(cmds) or "(アイドル)")

    done = 0.0
    last_log = [time.monotonic()]
    aborted = False
    with progress:
        overall = progress.add_task("全体", total=total, status="")
        phase_task = progress.add_task("", total=1, status="")

        def on_tick(label: str, el: float, dur: float) -> None:
            st = status_line(sampler.latest)
            progress.update(phase_task, description=label, completed=el, total=dur, status=st)
            progress.update(overall, completed=done + el, status="")
            # ファイル側にも1分ごとに現在値を残す (無音期間を作らない)
            if time.monotonic() - last_log[0] >= 60:
                last_log[0] = time.monotonic()
                logging.getLogger("stress_thermal.status").info("%s: %s", label, st)

        runner.on_tick = on_tick
        # 負荷コマンドは別セッションで動くので、kill や端末の切断でこちらだけが終わると負荷が残ってしまう。
        # nohup などで無視する設定になっているシグナルはそのままにする
        for sig in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(sig) == signal.SIG_DFL:
                signal.signal(sig, _interrupt)
        try:
            for name, sub, dur, cmds in plan:
                runner.run_item(name, sub, dur, cmds)
                # 途中で機械が固まっても、そこまでの結果を --summarize で集計できるように毎回書く
                save_results(run_dir, runner.results)
                done += dur
        except KeyboardInterrupt:
            aborted = True
            log.warning("中断されました。負荷コマンドを停止します")
        except OverheatError:
            aborted = True
            log.error("指定した温度に達したため、負荷コマンドを停止します")
        except (RecordingError, OSError) as e:  # OSError: フェーズごとの結果や負荷のログを書けないとき
            aborted = True
            log.error("記録を続けられないため、負荷コマンドを停止して終わります: %s", e)
        finally:
            # 想定外の例外でも負荷を残さない。止めている間に再度中断されても最後まで止める
            saved = {s: signal.signal(s, signal.SIG_IGN) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
            runner.abort()
            for s, h in saved.items():
                signal.signal(s, h)
    sampler.stop()
    sampler.join(timeout=10)
    if sampler.error is not None and not aborted:  # 最後のフェーズの終わり際に止まった場合
        aborted = True
        log.error("センサーの記録が途中で止まりました: %s", sampler.error)

    temp_stop = guard.tripped if guard else None
    if temp_stop:  # 最後のフェーズの終わり際に達した場合も、成功にしない
        aborted = True
        log.error("温度で停止: %s", describe_temp_stop(temp_stop))
        extra["temp_stop"] = temp_stop
    extra.update(
        aborted=aborted,
        start=datetime.fromtimestamp(t_start).isoformat(timespec="seconds"),
        end=datetime.now().isoformat(timespec="seconds"),
        hw_errors=hw_errors_since(t_start),
        nvme_after=nvme_thermal_counters(),
    )
    if extra["hw_errors"]:
        log.error("カーネルログにハードウェアエラーが %d 行あります (summary.md 参照)", len(extra["hw_errors"]))
    try:
        save_results(run_dir, runner.results)
        save_json(run_dir / "extra.json", extra)
        summarize(run_dir, cfg, extra)
    except OSError as e:
        log.error("結果を書けませんでした: %s。空きを作ってから --summarize %s で集計し直せます", e, run_dir)
        return EXIT_TEMP_STOP if temp_stop else 1
    if temp_stop:
        return EXIT_TEMP_STOP
    ok = all(r.ok for r in runner.results) and not extra["hw_errors"] and not aborted
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
