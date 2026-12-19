#!/usr/bin/env python3
"""Compare resident execution profiles from a streamed, normalized observation log."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
from statistics import median, quantiles
import gzip

MIN_TICKS = 4
MIN_PEERS = 8
MIN_SUPPORT = 2
MIN_DISTANCE = 0.25
MAD_MULTIPLIER = 3.5
SEVERE_DISTANCE = 0.55
SEVERE_SEASONS = 2
NO_RETAINED = {"no-retained-step": 1}
COMPARISON_METHOD = "resident-matched-season-v2"


def distance(left, right):
    """Hellinger distance between non-empty count distributions."""
    ls, rs = sum(left.values()), sum(right.values())
    if not ls or not rs:
        return None
    affinity = sum(math.sqrt((v / ls) * (right.get(k, 0) / rs))
                   for k, v in left.items())
    return math.sqrt(max(0.0, 1.0 - affinity))


def distribution(profile):
    total = sum(profile.values())
    return Counter({key: value / total for key, value in profile.items()})


def mean_profile(pooled):
    return dict(distribution(pooled).most_common()) if pooled else {}


def mate_diagnostics(rows):
    usage = Counter()
    carriers = Counter()
    other_effects = Counter()
    observed = 0
    dependencies_observed = 0
    for row in rows:
        if "mate_usage" in row:
            observed += 1
            usage.update(row["mate_usage"])
            carriers.update(key for key, count in row["mate_usage"].items() if count)
            other_effects.update(row.get("mate_other_effects", {}))
            dependencies_observed += "mate_other_effects" in row
    return {"residents_with_diagnostics": observed, "instruction_counts": dict(usage),
            "residents_with_dependency_diagnostics": dependencies_observed,
            "resident_counts": dict(carriers), "retained_for_other_effects": dict(other_effects)}


def summarize(rows, *, complete_season_ticks=None):
    """Match each profile to its named-group peers and retain every resident."""
    groups = defaultdict(list)
    global_confirmed = Counter()
    for row in rows:
        global_confirmed.update(
            key for key in row["profile"]
            if key.startswith(("action-committed|", "action-renewed|"))
        )
    for row in rows:
        if row["group"] is not None:
            groups[row["group"]].append(row)
    group_reports = {}
    for group, members in sorted(groups.items()):
        eligible = [row for row in members if row["ticks"] >= MIN_TICKS and not row.get("slice_skipped")]
        pooled = Counter()
        key_support = Counter()
        for row in eligible:
            pooled.update(distribution(row["profile"] or NO_RETAINED))
        for row in members:
            key_support.update(row["profile"].keys())
        for row in members:
            row["rare_features"] = sorted(
                key for key in row["profile"] if key_support[key] <= MIN_SUPPORT
            )
            row["rare_confirmed_actions"] = [
                key for key in row["rare_features"]
                if key.startswith(("action-committed|", "action-renewed|"))
            ]
            row["distance"] = None
            if row.get("slice_skipped"):
                row["assessment"] = "slice_budget_exceeded"
            elif row["ticks"] < MIN_TICKS:
                row["assessment"] = "insufficient_observation"
            elif len(eligible) <= MIN_PEERS:
                row["assessment"] = "insufficient_peers"
            else:
                own = distribution(row["profile"] or NO_RETAINED)
                reference = {key: max(0.0, value - own.get(key, 0))
                             for key, value in pooled.items()}
                row["distance"] = distance(own, reference)
        scores = [row["distance"] for row in members if row["distance"] is not None]
        center = median(scores) if scores else None
        mad = median(abs(score - center) for score in scores) if scores else None
        threshold = max(MIN_DISTANCE, center + MAD_MULTIPLIER * 1.4826 * mad) if scores else None
        for row in members:
            if row["distance"] is not None:
                row["assessment"] = (
                    "unusual_profile" if row["distance"] > threshold else "usual_range"
                )
        group_reports[group] = {
            "residents": len(members), "profiles": len(eligible),
            "observed_ticks": sum(row["ticks"] for row in members),
            "distance_median": center, "distance_mad": mad, "threshold": threshold,
            "distance_quartiles": quantiles(scores, n=4, method="inclusive") if scores else None,
            "assessment": dict(Counter(row["assessment"] for row in members)),
            "mean_profile": mean_profile(pooled),
            "feature_carriers": dict(key_support.most_common()),
            "mate_diagnostics": mate_diagnostics(members),
        }
        seasons = defaultdict(list)
        for row in members:
            for season, observation in row.get("seasons", {}).items():
                seasons[season].append(observation)
        group_reports[group]["seasons"] = {}
        for season, observations in sorted(seasons.items()):
            season_profile = Counter()
            profiles = [item["profile"] or NO_RETAINED for item in observations
                        if item["ticks"] >= MIN_TICKS]
            for profile in profiles:
                season_profile.update(distribution(profile))
            group_reports[group]["seasons"][season] = {
                "residents_observed": len(observations), "profiles": len(profiles),
                "observed_ticks": sum(item["ticks"] for item in observations),
                "mean_profile": mean_profile(season_profile),
            }
        if complete_season_ticks is not None:
            score_complete_seasons(members, group_reports[group], complete_season_ticks)
        typical = Counter()
        representative = Counter()
        for row in members:
            filters = severe_reasons(row)
            row["representative_exclusions"] = filters
            if row["assessment"] == "usual_range":
                typical.update(distribution(row["profile"] or NO_RETAINED))
            if row["ticks"] >= MIN_TICKS and not row.get("slice_skipped") and not filters:
                representative.update(distribution(row["profile"] or NO_RETAINED))
        group_reports[group]["usual_range_profile"] = mean_profile(typical)
        group_reports[group]["usual_range_residents"] = sum(
            row["assessment"] == "usual_range" for row in members
        )
        group_reports[group]["representative_profile"] = mean_profile(representative)
        group_reports[group]["severe_exclusions"] = sum(bool(row["representative_exclusions"])
                                                          for row in members)
    for row in rows:
        row["quality_flags"] = []
        if row.get("slice_skipped"):
            row["quality_flags"].append("slice_budget_exceeded")
        if not row["ticks"]:
            row["quality_flags"].append("no_vm_execution_observed")
        elif row.get("penalty_ticks", 0) / row["ticks"] >= 0.5:
            row["quality_flags"].append("instruction_limit_on_half_or_more_ticks")
        if row["group"] is None:
            row.update(assessment="unnamed_group", distance=None, rare_features=[],
                       rare_confirmed_actions=[])
            if row.get("slice_skipped"):
                row["assessment"] = "slice_budget_exceeded"
            row["representative_exclusions"] = severe_reasons(row)
        row["globally_rare_confirmed_actions"] = sorted(
            key for key in row["profile"] if 0 < global_confirmed[key] <= MIN_SUPPORT
        )
    cross_group = []
    for index, (left, one) in enumerate(group_reports.items()):
        for right, two in list(group_reports.items())[index + 1:]:
            season_profile = "mean_matched_profile" if complete_season_ticks else "mean_profile"
            seasonal = {
                season: distance(one["seasons"][season][season_profile],
                                 two["seasons"][season][season_profile])
                for season in sorted(one["seasons"].keys() & two["seasons"].keys())
                if all(season_profile in group["seasons"][season] and
                       group["seasons"][season]["profiles"] >= MIN_PEERS for group in (one, two))
            }
            cross_group.append({
                "left": left, "right": right,
                "distance": distance(one["mean_profile"], two["mean_profile"]),
                "usual_range_distance": distance(one["usual_range_profile"],
                                                 two["usual_range_profile"]),
                "representative_distance": distance(one["representative_profile"],
                                                     two["representative_profile"]),
                "same_season_distances": seasonal,
            })
    return {"comparison_method": COMPARISON_METHOD,
            "parameters": {"minimum_ticks": MIN_TICKS, "minimum_peers": MIN_PEERS,
                           "rare_carriers_at_most": MIN_SUPPORT,
                           "distance_floor": MIN_DISTANCE, "mad_multiplier": MAD_MULTIPLIER,
                           "severe_distance": SEVERE_DISTANCE, "severe_seasons": SEVERE_SEASONS,
                           "complete_season_ticks": complete_season_ticks},
            "groups": group_reports, "cross_group": cross_group,
            "mate_diagnostics": mate_diagnostics(rows),
            "global_confirmed_action_carriers": dict(global_confirmed.most_common()),
            "assessment": dict(Counter(row["assessment"] for row in rows)),
            "representative_exclusions": dict(Counter(reason for row in rows
                                                        for reason in row["representative_exclusions"])),
            "severe_residents": sum(bool(row["representative_exclusions"]) for row in rows),
            "residents": rows}


def severe_reasons(row):
    """Gate only severe repeated deviations and sustained VM pathology for a second view."""
    reasons = []
    strong_seasons = sum(value["distance"] > max(SEVERE_DISTANCE, value["threshold"])
                         for value in row.get("season_scores", {}).values())
    if strong_seasons >= SEVERE_SEASONS:
        reasons.append("strong_deviation_in_multiple_complete_seasons")
    if row["ticks"] >= MIN_TICKS and row.get("penalty_ticks", 0) / row["ticks"] >= 0.5:
        reasons.append("instruction_limit_on_half_or_more_ticks")
    return reasons


def score_complete_seasons(members, group_report, required_ticks):
    """Compare only contemporaneous fully observed exposure for anomaly flags."""
    eligible = defaultdict(list)
    for row in members:
        row["distance"] = None
        row["season_scores"] = {}
        if row.get("slice_skipped"):
            row["assessment"] = "slice_budget_exceeded"
            continue
        row["assessment"] = "insufficient_observation"
        for season, window in row.get("seasons", {}).items():
            if window["ticks"] == required_ticks:
                eligible[season].append((row, distribution(window["profile"] or NO_RETAINED)))
                row["assessment"] = "insufficient_peers"
    for season, observations in eligible.items():
        stats = group_report["seasons"][season]
        stats["complete_profiles"] = len(observations)
        if len(observations) <= MIN_PEERS:
            continue
        reference = Counter()
        for _, profile in observations:
            reference.update(profile)
        stats["mean_matched_profile"] = mean_profile(reference)
        distances = [
            distance(profile, {key: max(0.0, count - profile.get(key, 0))
                               for key, count in reference.items()})
            for _, profile in observations
        ]
        center = median(distances)
        mad = median(abs(score - center) for score in distances)
        threshold = max(MIN_DISTANCE, center + MAD_MULTIPLIER * 1.4826 * mad)
        stats.update(distance_median=center, distance_mad=mad, threshold=threshold,
                     distance_quartiles=quantiles(distances, n=4, method="inclusive"))
        for (row, _), score in zip(observations, distances):
            row["season_scores"][season] = {"distance": score, "threshold": threshold}
    for row in members:
        scores = row["season_scores"]
        if scores:
            row["distance"] = max(values["distance"] for values in scores.values())
            row["assessment"] = (
                "unusual_profile" if any(values["distance"] > values["threshold"]
                                         for values in scores.values()) else "usual_range"
            )
    group_report["assessment"] = dict(Counter(row["assessment"] for row in members))


def read_rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def drill(comparison, examples, plant_id):
    row = next((row for row in comparison["residents"] if row["id"] == plant_id), None)
    if row is None:
        raise ValueError(f"Unknown resident ID {plant_id}")
    with gzip.open(examples, "rt", encoding="utf-8") as raw:
        ticks = (json.loads(line) for line in raw)
        matching = [tick for tick in ticks if tick["id"] == plant_id]
    return {"resident": row, "raw_examples": matching}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profiles", type=Path, help="Resident NDJSON, optionally gzip")
    parser.add_argument("output", type=Path)
    parser.add_argument("--resident", type=int, help="Read comparison JSON and inspect this ID")
    parser.add_argument("--examples", type=Path, help="Raw example gzip for --resident")
    parser.add_argument("--assessment", choices=(
        "usual_range", "unusual_profile", "insufficient_observation",
        "insufficient_peers", "unnamed_group", "slice_budget_exceeded",
    ), help="Export the corresponding subset while preserving its full-population denominator")
    parser.add_argument("--complete-season-ticks", type=int,
                        help="Require this many observed VM ticks in a season for anomaly flags")
    args = parser.parse_args()
    if args.resident is not None:
        if args.examples is None:
            parser.error("--resident requires --examples")
        report = json.loads(args.profiles.read_text(encoding="utf-8"))
        result = drill(report, args.examples, args.resident)
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return
    rows = read_rows(args.profiles)
    if len({row["id"] for row in rows}) != len(rows):
        parser.error("resident IDs must be unique")
    if args.complete_season_ticks is not None and args.complete_season_ticks < MIN_TICKS:
        parser.error(f"--complete-season-ticks must be at least {MIN_TICKS}")
    result = summarize(rows, complete_season_ticks=args.complete_season_ticks)
    if args.assessment:
        result["filter"] = args.assessment
        result["residents"] = [row for row in rows if row["assessment"] == args.assessment]
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
