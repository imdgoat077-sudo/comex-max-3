#!/usr/bin/env python3
"""Measure agent-loop turn timing from a Comex agent log.

Reports, for the log given by --log (default: agent_debug.log):
  * how many agent turns the log contains (lines matching "Agent step"),
  * the median / p90 / mean wall-clock gap between consecutive turn lines,
  * how many tool calls happened, by tool name (when the log records them).

Standard library only: no network, no third-party imports. A missing or empty log is
not an error: the script says so and exits 0, so it is safe to run in a before/after
comparison where either side may have no log at all.

Usage:
    python3 scripts/measure_turns.py
    python3 scripts/measure_turns.py --log agent_debug.log
    python3 scripts/measure_turns.py --log agent_debug.log --json
"""

import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys

DEFAULT_LOG = "agent_debug.log"

# "2026-10-11 18:58:08,661", "2026-10-11T18:58:08.661Z", optionally wrapped in brackets.
TIMESTAMP_RE = re.compile(
    r"^\[?\s*(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[.,](\d{1,6}))?"
)

TURN_RE = re.compile(r"Agent step\b")

# Tool-call shapes written by the agent service and by the tool dispatch layer.
TOOL_PATTERNS = (
    re.compile(r"\b([a-z][a-z0-9_]{2,})\s*(?:→|->)\s*ComexToolService\b"),
    re.compile(r"\b(?:Tool call|ToolCall|tool_call)\s*[:=]\s*['\"]?([A-Za-z_][\w.-]{1,60})"),
    re.compile(r"\bExecuting tool\s+['\"]?([A-Za-z_][\w.-]{1,60})"),
    re.compile(r"\btool_name\s*[:=]\s*['\"]?([A-Za-z_][\w.-]{1,60})"),
    re.compile(r"\[TOOL\]\s*['\"]?([A-Za-z_][\w.-]{1,60})"),
)


def parse_timestamp(line):
    """Return the line's leading timestamp as a datetime, or None if it has none."""
    match = TIMESTAMP_RE.match(line)
    if not match:
        return None
    date_part, time_part, fraction = match.groups()
    fraction = (fraction or "0").ljust(6, "0")[:6]
    try:
        return dt.datetime.strptime(
            f"{date_part} {time_part} {fraction}", "%Y-%m-%d %H:%M:%S %f"
        )
    except ValueError:
        return None


def tool_name(line):
    """Return the tool name a line reports, or None."""
    for pattern in TOOL_PATTERNS:
        match = pattern.search(line)
        if match:
            return match.group(1)
    return None


def percentile(ordered_values, percent):
    """Nearest-rank percentile of an already sorted list (used for p90)."""
    if not ordered_values:
        return None
    count = len(ordered_values)
    rank = (percent * count + 99) // 100  # ceil(percent/100 * count), integer only
    return ordered_values[min(max(rank, 1), count) - 1]


def read_log(path):
    """Count turns, collect turn timestamps and tool calls. Missing/empty files yield zeros."""
    result = {
        "turns": 0,
        "turn_timestamps": [],
        "tool_calls": {},
        "unreadable": None,
    }
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if TURN_RE.search(line):
                    result["turns"] += 1
                    stamp = parse_timestamp(line)
                    if stamp is not None:
                        result["turn_timestamps"].append(stamp)
                name = tool_name(line)
                if name is not None:
                    result["tool_calls"][name] = result["tool_calls"].get(name, 0) + 1
    except FileNotFoundError:
        result["unreadable"] = "not found"
    except IsADirectoryError:
        result["unreadable"] = "is a directory"
    except PermissionError:
        result["unreadable"] = "permission denied"
    except OSError as exc:
        result["unreadable"] = f"could not be read ({exc.strerror or exc})"
    return result


def gaps_between(stamps):
    """Wall-clock seconds between consecutive timestamps."""
    return [
        (later - earlier).total_seconds()
        for earlier, later in zip(stamps, stamps[1:])
        if later >= earlier
    ]


def summarize(path):
    data = read_log(path)
    stamps = data["turn_timestamps"]
    gaps = sorted(gaps_between(stamps))
    tools = data["tool_calls"]
    report = {
        "log": path,
        "error": data["unreadable"],
        "turns": data["turns"],
        "turns_with_timestamp": len(stamps),
        "gaps": {
            "count": len(gaps),
            "median_seconds": None,
            "p90_seconds": None,
            "mean_seconds": None,
        },
        "tool_calls": {
            "total": sum(tools.values()),
            "by_name": dict(sorted(tools.items(), key=lambda item: (-item[1], item[0]))),
        },
        "notes": [],
    }
    if gaps:
        report["gaps"]["median_seconds"] = round(statistics.median(gaps), 3)
        report["gaps"]["p90_seconds"] = round(percentile(gaps, 90), 3)
        report["gaps"]["mean_seconds"] = round(sum(gaps) / len(gaps), 3)
        report["notes"].append(
            "gaps are between consecutive 'Agent step' lines; interleaved workers or "
            "duplicate log handlers make them shorter than per-turn latency"
        )
    if data["unreadable"]:
        report["notes"].append(f"the log could not be used: {data['unreadable']}")
    if data["turns"] > len(stamps):
        report["notes"].append(
            f"{data['turns'] - len(stamps)} turn line(s) had no parseable timestamp and were "
            "counted as turns but skipped for gaps"
        )
    return report


def print_human(report):
    print("Comex agent turn measurement")
    print(f"  log:     {os.path.abspath(report['log'])}")

    if report["error"]:
        print(f"  status:  {report['error']}")
        print("  result:  no measurements (the log is missing, empty or unreadable)")
        return

    print(f"  turns:   {report['turns']} ('Agent step' lines)")
    if report["turns"] == 0:
        print("  result:  no agent turns found in this log")
    else:
        gaps = report["gaps"]
        if gaps["count"] == 0:
            print("  gaps:    not enough timestamped turns (need at least 2)")
        else:
            print(f"  gaps:    {gaps['count']} interval(s), in seconds")
            print(f"             median {gaps['median_seconds']:.3f}")
            print(f"             p90    {gaps['p90_seconds']:.3f}")
            print(f"             mean   {gaps['mean_seconds']:.3f}")

    calls = report["tool_calls"]
    if calls["total"] == 0:
        print("  tools:   none recorded in this log")
    else:
        print(f"  tools:   {calls['total']} call(s)")
        width = max(len(name) for name in calls["by_name"])
        for name, count in calls["by_name"].items():
            print(f"             {name.ljust(width)}  {count}")

    for note in report["notes"]:
        print(f"  note:    {note}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Measure agent turns and tool calls from a Comex agent log."
    )
    parser.add_argument(
        "--log",
        default=DEFAULT_LOG,
        help=f"log file to read (default: {DEFAULT_LOG})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print machine-readable JSON instead of a report",
    )
    args = parser.parse_args(argv)

    report = summarize(args.log)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print_human(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
