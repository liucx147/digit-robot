"""Score AT-15 from independently annotated input and device-output samples."""

import argparse
import json
import math
from pathlib import Path


def score_capture(sample_rate: int, rounds: list[dict]) -> dict:
    if type(sample_rate) is not int or sample_rate <= 0:
        raise ValueError("sample_rate must be a positive integer")
    seen = set()
    latencies = []
    for item in rounds:
        utterance_id = item.get("utterance_id")
        if not isinstance(utterance_id, str) or not utterance_id or utterance_id in seen:
            raise ValueError("Each expected reply needs a unique utterance_id")
        seen.add(utterance_id)
        start, end = item.get("last_input_sample"), item.get("first_output_sample")
        if type(start) is int and type(end) is int and 0 <= start <= end:
            latencies.append(1000 * (end - start) / sample_rate)
        else:
            latencies.append(math.inf)
    latencies.sort()

    def percentile(percent: int):
        if not latencies:
            return None
        value = latencies[(percent * len(latencies) + 99) // 100 - 1]
        return value if math.isfinite(value) else None

    p95 = percentile(95)
    return {
        "rounds": len(latencies),
        "failed": sum(not math.isfinite(value) for value in latencies),
        "over_1000_ms": sum(value > 1000 for value in latencies),
        "p50_ms": percentile(50),
        "p95_ms": p95,
        "p99_ms": percentile(99),
        "passed": len(latencies) >= 200 and p95 is not None and p95 <= 1000,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path, help="JSON with sample_rate and expected rounds")
    args = parser.parse_args()
    capture = json.loads(args.capture.read_text(encoding="utf-8"))
    results = score_capture(capture["sample_rate"], capture["rounds"])
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if results["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
