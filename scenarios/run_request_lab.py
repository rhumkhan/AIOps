"""Run isolated workloads through the real collector in one evaluation group."""

import argparse
import time
import uuid
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2

from api.run_local import local_database_url
from collector.collector import poll_service
from collector.registry import load_registry
from .request_target import Workload

REGISTRY = Path(__file__).resolve().parents[1] / "registry" / "request-lab.yaml"
FAULTS = {"fault-lab-request-a": "code error", "fault-lab-request-b": "network delay"}
SOURCE = "threshold_metric_request_violations"


def diversity_faults(shift):
    from .diversity_target import FAULTS as scenarios
    names = [f"{app}-lab-{i}" for app in ("inventory", "shipping") for i in range(1, 5)]
    return dict(zip(names, scenarios[shift:] + scenarios[:shift], strict=True))


def collect(db, workloads, seconds):
    end = time.monotonic() + seconds
    previous = time.time()
    while True:
        before = time.monotonic()
        now = time.time()
        if not 0 <= now - previous <= 15:
            raise RuntimeError("Collection interrupted. Start a new run with the computer awake.")
        previous = now
        for service, target in workloads:
            if not target.worker.is_alive() or not target.listener.is_alive():
                raise RuntimeError(f"Traffic stopped for {service.name}")
            upstream = getattr(target, "upstream", None)
            if upstream is not None and not upstream.is_alive():
                raise RuntimeError(f"Dependency stopped for {service.name}")
            poll_service(db, service, {})
        if not 0 <= time.time() - previous <= 15:
            raise RuntimeError("Poll exceeded the lab timing limit. Start a new run.")
        if time.monotonic() >= end:
            return
        time.sleep(max(0, min(end, before + workloads[0][0].scrape_interval_seconds) - time.monotonic()))


def main(argv=None, *, on_start=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--quote", action="store_true", help="Run the independent quote service experiment")
    mode.add_argument("--search", action="store_true", help="Run the held-out search service and healthy control")
    mode.add_argument("--export-lab", action="store_true", help="Validate frozen policies on CSV exports")
    mode.add_argument("--diversity", action="store_true", help="Run eight bounded inventory and shipping faults")
    parser.add_argument("--rotate", type=int, choices=range(8), default=0,
                        help="Rotate the diversity assignments across the eight endpoints")
    parser.add_argument("--traffic-seed", type=int, default=812, help="Diversity workload traffic seed")
    parser.add_argument("--baseline", action="store_true",
                        help="Collect enough pre-incident traffic for the baseline experiment")
    parser.add_argument("--swap", action="store_true", help="Exchange the faults between the two workloads")
    parser.add_argument("--variable-load", action="store_true",
                        help="Cycle through three traffic levels every 45 seconds, independent of injection")
    args = parser.parse_args(argv)
    if not args.diversity and (args.rotate or args.traffic_seed != 812):
        parser.error("--rotate and --traffic-seed require --diversity")
    faults = dict(FAULTS)
    registry, factory, ports = REGISTRY, Workload, (9116, 9117)
    scenario = "controlled_request_v2"
    if args.export_lab:
        from .export_target import ExportWorkload
        registry, factory, ports = REGISTRY.with_name("export-lab.yaml"), ExportWorkload, ExportWorkload.ports
        faults = {f"export-lab-{i}": fault for i, fault in enumerate(factory.cases, 1)}
        scenario = "controlled_export_v1"
        args.baseline = True
    if args.search:
        from .search_target import CASES, PORTS, SearchWorkload
        registry, factory, ports = REGISTRY.with_name("search-lab.yaml"), SearchWorkload, PORTS
        faults = {f"search-lab-{i}": fault for i, fault in enumerate(CASES, 1)}
        scenario = "controlled_search_v1"
        args.baseline = True
    if args.diversity:
        from .diversity_target import DiversityWorkload
        registry, factory, ports = REGISTRY.with_name("diversity-lab.yaml"), DiversityWorkload, range(9131, 9139)
        faults = diversity_faults(args.rotate)
        scenario = "controlled_diversity_v1"
        args.baseline = True
    if args.quote:
        from .quote_target import QuoteWorkload
        registry, factory, ports = REGISTRY.with_name("quote-lab.yaml"), QuoteWorkload, (9126, 9127)
        faults = {"quote-lab-a": "processing delay", "quote-lab-b": "dependency delay"}
        scenario = "controlled_quote_v1"
        args.baseline = True
    if args.swap:
        faults = dict(zip(faults, reversed(list(faults.values()))))
    services = load_registry(registry)
    if {s.name for s in services} != set(faults):
        raise ValueError("Unexpected request-lab services")
    run_id = str(uuid.uuid4())
    with closing(psycopg2.connect(local_database_url())) as db, db.cursor() as cur, ExitStack() as stack:
        cur.execute("SELECT pg_try_advisory_lock(hashtext('aiops-request-lab'))")
        if not cur.fetchone()[0]:
            raise RuntimeError("A request-lab run is already active")
        db.commit()
        if args.export_lab:
            from .export_manifest import freeze
            freeze(run_id)
        if on_start is not None:
            on_start(run_id)
        workloads = []
        for service in services:
            port = urlsplit(service.base_url).port
            if service.base_url != f"http://127.0.0.1:{port}" or port not in ports:
                raise ValueError("This workload is restricted to the loopback lab")
            options = {"seed": args.traffic_seed} if args.diversity else {}
            target = stack.enter_context(factory(port, faults[service.name], variable_load=args.variable_load, **options))
            workloads.append((service, target))

        warmup = 270 if args.baseline else 60
        profile = "variable" if args.variable_load else "steady"
        if args.diversity:
            profile += f" seed={args.traffic_seed} rotate={args.rotate} swap={args.swap}"
        print(f"run_id={run_id} collecting {warmup}s of {profile} baseline traffic", flush=True)
        collect(db, workloads, warmup)
        # Startup stalls can leave a nonzero cumulative counter forever.
        # A flat counter can still overlap an earlier incident's recovery.
        # Keep the whole reference and guard interval free of incidents and outages.
        required = 240 if args.baseline else 55
        deadline = time.monotonic() + 300
        while True:
            with db:
                cur.execute("""SELECT s.name FROM services s JOIN metrics m ON s.id=m.service_id
                               WHERE s.name = ANY(%s) AND s.status='healthy' AND NOT EXISTS (
                                 SELECT 1 FROM incidents i WHERE i.service_id=s.id AND
                                 (i.status!='resolved' OR i.resolved_at IS NULL OR
                                  i.resolved_at > NOW() - (%s * interval '1 second')))
                               AND NOT EXISTS (
                                 SELECT 1 FROM metrics u WHERE u.service_id=s.id AND u.name='up'
                                 AND u.value=0 AND u.collected_at >= NOW() - (%s * interval '1 second'))
                               AND m.name='request_violations_total'
                               AND m.collected_at >= NOW() - (%s * interval '1 second')
                               GROUP BY s.name HAVING MIN(m.value)=MAX(m.value)
                                 AND MAX(m.collected_at) > NOW()-interval '8 seconds'
                                 AND MIN(m.collected_at) <= NOW() - (%s * interval '1 second')
                                 AND COUNT(*) >= %s""",
                            (list(faults), required, required, required + 7, required, required // 5))
                if {row[0] for row in cur.fetchall()} == set(faults):
                    break
            if time.monotonic() >= deadline:
                raise RuntimeError("No stable baseline. Check the workload and recent lab incidents.")
            collect(db, workloads, 10)
        with db:
            cur.execute("SELECT clock_timestamp()")
            start = cur.fetchone()[0]
        print("Injecting faults for 150 seconds", flush=True)
        for _, target in workloads:
            target.active.set()
        try:
            collect(db, workloads, 150)
        finally:
            for _, target in workloads:
                target.active.clear()
            db.rollback()
            with db:
                cur.execute("SELECT clock_timestamp()")
                end = cur.fetchone()[0]
                for service, target in workloads:
                    cur.execute("""INSERT INTO fault_labels
                        (run_id, scenario, service_id, fault_type, start_time, end_time, incident_id, notes)
                        SELECT %s, 'controlled_request_incomplete', s.id, %s, %s, %s,
                           (SELECT i.id FROM incidents i WHERE i.service_id=s.id AND i.source=%s
                            AND i.detected_at BETWEEN %s AND %s ORDER BY i.detected_at LIMIT 1),
                           %s
                        FROM services s WHERE s.name=%s RETURNING id, incident_id""",
                        (run_id, target.fault, start, end, SOURCE, start, end,
                         f"Loopback HTTP workload, {profile} traffic. Scenario {scenario}.",
                         service.name))
                    print(service.name, "label_id, incident_id", cur.fetchone(), flush=True)
        print("Faults removed. Collecting recovery and completing five-minute windows.", flush=True)
        collect(db, workloads, 170)
        # Keep interrupted injections for audit without admitting them to evaluation.
        with db:
            if args.diversity and any(t.injections < 2 for _, t in workloads):
                raise RuntimeError("An injected fault did not occur at least twice")
            if (args.search or args.export_lab) and any(t.injections < 2 for _, t in workloads if t.fault != "healthy control"):
                raise RuntimeError("Incomplete application experiment")
            cur.execute("""UPDATE fault_labels SET scenario=%s
                           WHERE run_id=%s AND scenario='controlled_request_incomplete'""",
                        (scenario, str(run_id)))
            if cur.rowcount != len(workloads):
                raise RuntimeError("Expected one completed label per workload")
        module = "evaluate_quote_lab" if args.quote else "evaluate_request_lab"
        if args.diversity:
            module = "evaluate_diversity_lab"
        if args.search:
            module = "evaluate_search_lab"
        if args.export_lab:
            module = "evaluate_export_lab"
        print(f"Evaluate with python -m ml.{module} {run_id}", flush=True)
    return run_id


if __name__ == "__main__":
    main()
