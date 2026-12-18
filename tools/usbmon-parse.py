#!/usr/bin/env python3
"""Summarise a single device's isochronous usbmon text capture, plain or gzipped."""
from bisect import bisect_left
from collections import Counter, defaultdict
import gzip
from statistics import median
import sys

WRAP_US = 4096 * 1_000_000


def endpoint():
    return dict(submitted=0, status=Counter(), error_count=0, times=[], latency=[],
                packets=0, shown=Counter(), retained=0, estimated=0, per_second=Counter(),
                starts=[], sizes=[], last_error=None, failed=[], good=[])


def parse(lines):
    endpoints = defaultdict(endpoint)
    submissions = {}
    first = previous = None
    offset = malformed = 0
    for line in lines:
        fields = line.split(maxsplit=12)
        try:
            tag, raw, kind, address, meta, count = fields[:6]
            transfer, bus, device, ep = address.split(":")
            if transfer not in ("Zi", "Zo") or kind not in ("C", "S"):
                continue
            raw, count = int(raw), int(count)
            status = [int(v) for v in meta.split(":")]
            descriptors = []
            if kind == "C" and status[0] == 0:
                for i in range(min(count, 5)):
                    code, _, length = map(int, fields[6 + i].split(":"))
                    descriptors.append((code, length))
        except (IndexError, ValueError):
            malformed += 1
            continue
        if previous is not None and raw < previous - WRAP_US // 2:
            offset += WRAP_US
        previous = raw
        ts = raw + offset
        if first is None:
            first = ts
        e = endpoints[bus, device, transfer, ep]
        if kind == "S":
            e["submitted"] += 1
            submissions[tag] = ts
            continue
        e["times"].append(ts)
        e["status"][status[0]] += 1
        e["error_count"] += status[3] if len(status) > 3 else 0
        if tag in submissions:
            e["latency"].append(ts - submissions.pop(tag))
        if not descriptors:  # Cancelled transfers can have -18 in every slot.
            continue
        e["packets"] += count
        e["shown"].update(code for code, _ in descriptors)
        e["retained"] += sum(code != 0 and length != 0 for code, length in descriptors)
        errors = sum(code != 0 for code, _ in descriptors)
        if descriptors[-1][0]:
            errors += count - len(descriptors)
        e["estimated"] += errors
        e["per_second"][(ts - first) // 1_000_000] += errors
        if errors:
            e["failed"].append(ts)
            if e["last_error"] is None or ts - e["last_error"] > 1500:
                e["starts"].append(ts)
                e["sizes"].append(0)
            e["sizes"][-1] += errors
            e["last_error"] = ts
        else:
            e["good"].append(ts)
    return endpoints, first, malformed


def near(times, starts):
    """Count completions within ±1 ms of a playback burst's first bad completion."""
    return sum((i := bisect_left(starts, t - 1000)) < len(starts) and starts[i] <= t + 1000
               for t in times)


def timing(name, values):
    if values:
        values = sorted(values)
        print(f"  {name} (us) median={median(values):g} p99={values[int(len(values)*0.99)]} max={values[-1]}")


def main(path):
    with (gzip.open if path.endswith(".gz") else open)(path, "rt", errors="replace") as src:
        endpoints, first, malformed = parse(src)
    if malformed:
        print(f"{malformed} malformed lines ignored")
    end = max((t for e in endpoints.values() for t in e["times"]), default=None)
    if end is None:
        print("No isochronous completions captured. Is audio playing?")
        return
    duration = max(1, (end - first) / 1e6)
    for (bus, dev, transfer, ep), e in sorted(endpoints.items()):
        print(f"\n{transfer}:{bus}:{dev}:{ep} " + ("playback" if transfer == "Zo" else "feedback/capture"))
        print(f"  URBs submitted={e['submitted']} completed={len(e['times'])} statuses={dict(e['status'])}")
        print(f"  URB error_count sum={e['error_count']} (separate from packet statuses)")
        print(f"  visible descriptors={sum(e['shown'].values())} statuses={dict(e['shown'])} "
              f"errors_with_nonzero_length={e['retained']}")
        packets, skipped = e["packets"], e["estimated"]
        if packets:
            print(f"  packets={packets} estimated_errors={skipped} ({100*skipped/packets:.2f}%) "
                  f"bursts={len(e['starts'])} ({len(e['starts'])/duration:.2f}/s)")
            if skipped:
                print(f"  estimated median packets per burst={median(e['sizes']):g}")
                print("  estimated errors per second:", *(e["per_second"][s] for s in range(int(duration)+1)))
        timing("completion gaps", [b-a for a, b in zip(e["times"], e["times"][1:])])
        timing("submit-to-completion latency", e["latency"])
        playback = endpoints.get((bus, dev, "Zo", ep))
        if transfer == "Zi" and playback and playback["starts"]:
            starts = sorted(playback["starts"])
            print("  IN completions within 1 ms of a playback burst start:",
                  *(f"{k}={near(e[k], starts)}/{len(e[k])}" for k in ("failed", "good")))


if __name__ == "__main__":
    main(sys.argv[1])
