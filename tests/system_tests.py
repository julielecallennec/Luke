"""Small, dependency-free system checks for the Luke Docker Compose stack.

Run from the repository root after starting the stack. The failover mode is
opt-in and stops exactly one named MongoDB container, then always attempts to
start it again (including when the probe is interrupted).
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ALLOWED_MONGO_CONTAINERS = {
    "luke_configsvr1", "luke_configsvr2", "luke_configsvr3",
    "luke_shard1a", "luke_shard1b", "luke_shard1c",
    "luke_shard2a", "luke_shard2b", "luke_shard2c",
}


def request(url: str, timeout: float) -> tuple[int | None, float, str, str]:
    """Return HTTP status, elapsed milliseconds and any transport error."""
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, (time.perf_counter() - started) * 1000, "", body
    except urllib.error.HTTPError as error:
        return error.code, (time.perf_counter() - started) * 1000, str(error), ""
    except Exception as error:  # Network errors are test observations, not crashes.
        return None, (time.perf_counter() - started) * 1000, str(error), ""


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write timestamped probe results for later review and reporting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(
            output,
            fieldnames=["timestamp_utc", "elapsed_seconds", "url", "status", "latency_ms", "error"],
        )
        writer.writeheader()
        writer.writerows(rows)


def availability(args: argparse.Namespace) -> int:
    """Poll an HTTP endpoint; optionally observe a controlled single-node outage."""
    if args.container:
        if args.container not in ALLOWED_MONGO_CONTAINERS:
            raise SystemExit("Conteneur refusé : choisissez un nœud MongoDB de la liste autorisée dans le script.")
        if args.confirm_container_stop != args.container:
            raise SystemExit(f"Pour autoriser l'arrêt temporaire, ajoutez --confirm-container-stop {args.container}")
        if args.require_primary:
            primary_check = subprocess.run(
                [
                    "docker", "exec", args.container, "mongosh", "--quiet", "--eval",
                    'if (!db.adminCommand("hello").isWritablePrimary) { throw new Error("target is not primary"); }',
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
            )
            if primary_check.returncode != 0:
                raise SystemExit(f"Refusing test: {args.container} did not confirm Primary role.")


    rows: list[dict[str, Any]] = []
    started_at = time.monotonic()
    stop_requested = False
    stop_ok = False
    restart_ok = True
    stop_process: subprocess.Popen[str] | None = None
    stop_at: float | None = None
    deadline = started_at + args.duration
    try:
        while time.monotonic() < deadline:
            elapsed = time.monotonic() - started_at
            if args.container and not stop_requested and elapsed >= args.stop_after:
                # docker stop may take several seconds while MongoDB shuts down.
                # Keep probing throughout the replica-set election window.
                stop_at = time.monotonic()
                stop_process = subprocess.Popen(
                    ["docker", "stop", args.container],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                stop_requested = True
                print(f"Stop requested for {args.container}; continuing HTTP probes.")

            probe_url = args.url.rstrip("/") + args.path
            status, latency, error, body = request(probe_url, args.timeout)
            # /health currently returns HTTP 200 even when MongoDB is degraded;
            # inspect its payload so degraded responses count as unavailable.
            if status == 200 and args.path == "/health":
                try:
                    if json.loads(body).get("status") != "healthy":
                        error = "health payload is not healthy"
                        status = 503
                except (ValueError, AttributeError):
                    error = "invalid health payload"
                    status = 503
            row = {
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "elapsed_seconds": round(time.monotonic() - started_at, 3),
                "url": probe_url,
                "status": status if status is not None else "transport_error",
                "latency_ms": round(latency, 2),
                "error": error,
            }
            rows.append(row)
            print(f"{row['timestamp_utc']} status={row['status']} latency={row['latency_ms']} ms {error}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("Sondage interrompu; restauration du conteneur si nécessaire.")
    finally:
        if stop_process is not None and args.container:
            try:
                stop_exit = stop_process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                stop_process.kill()
                stop_exit = stop_process.wait()
                print("docker stop exceeded 30 seconds; stopped its command process.")
            stop_ok = stop_exit == 0
            if not stop_ok:
                print(f"docker stop failed with exit code {stop_exit}.")
            # Always try to restore the requested node after a stop attempt,
            # including a timed-out stop command.
            start_result = subprocess.run(
                ["docker", "start", args.container],
                check=False,
                timeout=30,
                capture_output=True,
                text=True,
            )
            restart_ok = start_result.returncode == 0
            if restart_ok:
                print(f"Restarted {args.container}.")
            else:
                print(f"Could not restart {args.container}: {start_result.stderr.strip()}")

    write_csv(Path(args.output), rows)
    successes = sum(1 for row in rows if row["status"] == 200)
    print(f"Résultat: {successes}/{len(rows)} réponses HTTP 200; sondes en échec={len(rows)-successes}; CSV={args.output}")
    if stop_at is not None:
        first_failure = next((row for row in rows if row["status"] != 200), None)
        if first_failure:
            recovery = next(
                (row for row in rows if row["elapsed_seconds"] >= first_failure["elapsed_seconds"] and row["status"] == 200),
                None,
            )
            window = (
                f"{recovery['elapsed_seconds'] - first_failure['elapsed_seconds']:.2f} s"
                if recovery else "toujours en échec à la fin du sondage"
            )
            print(f"Première erreur à t={first_failure['elapsed_seconds']:.2f} s; fenêtre observée jusqu'à reprise: {window}.")
        else:
            print("Aucune erreur observée sur l’endpoint pendant l’arrêt du conteneur.")
        print(f"Stop requested at t={stop_at - started_at:.1f} s.")
    stop_ok = stop_ok if args.container else True
    return 0 if rows and successes == len(rows) and stop_ok and restart_ok else 1


def load(args: argparse.Namespace) -> int:
    """Run bounded concurrent GET requests and report throughput/latency percentiles."""
    url = args.url.rstrip("/") + args.path
    results: list[tuple[int | None, float, str]] = []
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = [pool.submit(request, url, args.timeout) for _ in range(args.requests)]
        for future in as_completed(futures):
            status, latency, error, _ = future.result()
            results.append((status, latency, error))
    elapsed = time.perf_counter() - started
    latencies = sorted(result[1] for result in results)

    def percentile(p: float) -> float:
        # Nearest-rank percentile, suitable for a compact diagnostic report.
        return latencies[max(0, min(len(latencies) - 1, int((p * len(latencies) + 0.999999) - 1)))]

    successes = sum(1 for status, _, _ in results if status is not None and 200 <= status < 300)
    report = {
        "url": url, "requests": args.requests, "concurrency": args.concurrency,
        "duration_seconds": round(elapsed, 3), "successful_2xx": successes,
        "errors_or_non_2xx": args.requests - successes,
        "requests_per_second": round(args.requests / elapsed, 2),
        "latency_ms": {
            "min": round(min(latencies), 2), "mean": round(statistics.mean(latencies), 2),
            "p95": round(percentile(0.95), 2), "p99": round(percentile(0.99), 2),
            "max": round(max(latencies), 2),
        },
    }
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"Rapport: {args.output}")
    return 0 if successes == args.requests else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="mode", required=True)

    probe = subparsers.add_parser("availability", help="Sonder le health check, avec panne optionnelle d'un nœud MongoDB")
    probe.add_argument("--url", default="http://localhost:8000")
    probe.add_argument("--path", default="/health", help="Endpoint HTTP sondé (ex. /api/companies pour l'application)")
    probe.add_argument("--duration", type=float, default=60)
    probe.add_argument("--interval", type=float, default=0.5)
    probe.add_argument("--timeout", type=float, default=3)
    probe.add_argument("--output", default="artifacts/availability.csv")
    probe.add_argument("--container", help="Nœud MongoDB unique à arrêter puis redémarrer")
    probe.add_argument("--confirm-container-stop", help="Doit répéter exactement le nom du conteneur")
    probe.add_argument("--require-primary", action="store_true", help="Verify target is Primary before stopping it")
    probe.add_argument("--stop-after", type=float, default=10, help="Délai avant l'arrêt contrôlé, en secondes")
    probe.set_defaults(func=availability)

    load_parser = subparsers.add_parser("load", help="Charge HTTP bornée sur un endpoint GET")
    load_parser.add_argument("--url", default="http://localhost:8000")
    load_parser.add_argument("--path", default="/api/companies")
    load_parser.add_argument("--requests", type=int, default=200)
    load_parser.add_argument("--concurrency", type=int, default=10)
    load_parser.add_argument("--timeout", type=float, default=10)
    load_parser.add_argument("--output", default="artifacts/load.json")
    load_parser.set_defaults(func=load)

    args = parser.parse_args()
    if args.mode == "availability" and (args.duration <= 0 or args.interval <= 0 or args.timeout <= 0):
        parser.error("duration, interval and timeout must be positive")
    if args.mode == "availability" and args.require_primary and not args.container:
        parser.error("--require-primary requires --container")
    if args.mode == "load" and (args.requests <= 0 or args.concurrency <= 0 or args.timeout <= 0):
        parser.error("requests, concurrency et timeout doivent être positifs")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
