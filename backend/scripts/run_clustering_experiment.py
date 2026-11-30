"""Offline preparation, baseline replay and evaluation of clustering candidates."""
from pathlib import Path
import argparse
import json
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config_loader import load_config
from plugins.db_kb.clustering_lab import prepare_case, run_experiment
from plugins.db_kb.clustering_lab.contracts import read_json, load_case, separate, write_json
from plugins.db_kb.clustering_lab.features import prepare_features
from plugins.db_kb.clustering_lab.matrix import build_matrix, render_matrix
from plugins.db_kb.clustering_lab.review_cards import create_review_pack, summarize_responses
from plugins.db_kb.shard_clustering.registry import DEFAULT_ALGORITHM_ID, get_registered_strategies, get_strategy


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="Use the existing config loader; only clustering_experiments defaults are read")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--bundle", required=True)
    prepare.add_argument("--baseline", help="Existing corpus_plan.json; defaults to the frozen bundle's plan")
    prepare.add_argument("--output", required=True)
    feature_cmd = commands.add_parser("features")
    feature_cmd.add_argument("--case", required=True)
    feature_cmd.add_argument("--output", required=True, help="New feature-set JSON file")
    feature_cmd.add_argument('--schema-alignment', help='User-confirmed schema migration/equivalence JSON')
    inventory_cmd = commands.add_parser('schema-inventory', help='List schema names and unconfirmed overlap candidates')
    inventory_cmd.add_argument('--case', required=True)
    inventory_cmd.add_argument('--schema-alignment')
    matrix_cmd = commands.add_parser("matrix")
    matrix_cmd.add_argument("--case", required=True)
    matrix_cmd.add_argument("--features", required=True)
    matrix_cmd.add_argument("--output", required=True, help="New matrix directory")
    card_cmd = commands.add_parser("cards")
    card_cmd.add_argument("--case", required=True)
    card_cmd.add_argument("--selections", required=True)
    card_cmd.add_argument("--output", required=True)
    review_cmd = commands.add_parser("review-status")
    review_cmd.add_argument("--case", required=True)
    review_cmd.add_argument("--pack", required=True)
    review_cmd.add_argument("--responses", required=True)
    candidate_cmd = commands.add_parser('run', aliases=['run-v1'],
                                        help='Run a registered candidate; no model or semantic acceptance')
    candidate_cmd.add_argument('--case', required=True)
    candidate_cmd.add_argument('--features', required=True)
    candidate_cmd.add_argument('--output', required=True)
    candidate_cmd.add_argument('--channels', nargs='+', choices=['S', 'D', 'T', 'P'], default=['S', 'D', 'T', 'P'])
    candidate_cmd.add_argument('--parameters', help='JSON override of explicit v1 defaults')
    candidate_cmd.add_argument('--algorithm', choices=sorted(get_registered_strategies()), default=DEFAULT_ALGORITHM_ID)
    candidate_cmd.add_argument('--allow-unassigned', action='store_true', help='Allow partial experimental coverage only')
    candidate_cmd.add_argument('--experiment-metadata', help='JSON with the three task-pack version identifiers')
    describe_cmd = commands.add_parser('describe', help='Membership/size observations only; no quality scoring')
    for option in ('case', 'result', 'output'):
        describe_cmd.add_argument('--' + option, required=True)
    describe_cmd.add_argument('--processing-plan')
    describe_cmd.add_argument('--review-pack')
    for command in ("replay", "evaluate"):
        sub = commands.add_parser(command)
        sub.add_argument("--case", required=True)
        sub.add_argument("--output", required=True)
        sub.add_argument("--seed", type=int)
        sub.add_argument("--judgments", help="Pre-authored, case-bound together/separate pairs")
        sub.add_argument('--experiment-metadata', help='JSON with fact_enrichment_version, phase2_eval_version, experiment_round_id')
        if command == "evaluate":
            sub.add_argument('--allow-unassigned', action='store_true', help='Allow partial experimental coverage only')
            sub.add_argument("--result", required=True, help="JSON envelope with case_id and result")
            sub.add_argument("--algorithm-id", required=True)
            sub.add_argument("--algorithm-version", required=True)
            sub.add_argument("--parameters", help="JSON containing non-secret algorithm parameters")
    args = parser.parse_args(argv)
    defaults = load_config(args.config).get("knowledge", {}).get("clustering_experiments", {})
    if args.command == 'schema-inventory':
        from plugins.db_kb.schema_alignment import schema_inventory
        print(json.dumps(schema_inventory(load_case(args.case), read_json(args.schema_alignment) if args.schema_alignment else None), ensure_ascii=False))
        return
    if args.command == 'describe':
        from plugins.db_kb.clustering_lab.observations import describe_partition, render_observations
        case = load_case(args.case)
        envelope = read_json(args.result)
        if envelope.get('case_id') != case['case_id']:
            raise ValueError('Result belongs to another case')
        report = describe_partition(case, envelope['result'],
                                    processing_plan=read_json(args.processing_plan) if args.processing_plan else None,
                                    review_pack=read_json(args.review_pack) if args.review_pack else None)
        output = separate(args.output, args.case, args.result, *([args.processing_plan] if args.processing_plan else []),
                          *([args.review_pack] if args.review_pack else []))
        output.mkdir(parents=True, exist_ok=False)
        write_json(output / 'observations.json', report)
        (output / 'observations.md').write_text(render_observations(report), encoding='utf-8')
        print(json.dumps({'clusters': report['candidate']['clusters'], 'quality_scored': False}))
        return
    if args.command in ('run', 'run-v1'):
        from plugins.db_kb.clustering_lab.features import project_features

        feature_set = read_json(args.features)
        descriptor = get_strategy(args.algorithm)
        parameters = descriptor.resolve_parameters(read_json(args.parameters) if args.parameters else None)
        projection = project_features(feature_set, args.channels)
        trial = {'trial_id': descriptor.algorithm_id, 'channels': args.channels, 'fusion': parameters.get('fusion', 'direct'),
                 'projection_id': projection['projection_id'], 'embedding': 'disabled',
                 'scope': 'exploratory_membership_and_routing_not_quality_acceptance'}
        report = run_experiment(args.case, args.output, strategy=descriptor.strategy,
                                algorithm_id=descriptor.algorithm_id, algorithm_version=descriptor.algorithm_version,
                                parameters=parameters, feature_set=feature_set, trial=trial,
                                allow_unassigned=args.allow_unassigned,
                                experiment_metadata=read_json(args.experiment_metadata) if args.experiment_metadata else None)
        print(json.dumps({'clusters': report['cluster_count'], 'size': report['size'], 'quality_scored': False}))
        return
    if args.command == "features":
        features = prepare_features(args.case, args.output,
                                    schema_alignment=read_json(args.schema_alignment) if args.schema_alignment else None)
        print(json.dumps({"feature_set_id": features["feature_set_id"], "rows": len(features["rows"])}))
        return
    if args.command == "matrix":
        output = separate(args.output, args.case, args.features)
        matrix = build_matrix(load_case(args.case), read_json(args.features))
        output.mkdir(parents=True, exist_ok=False)
        write_json(output / "matrix.json", matrix)
        (output / "matrix.md").write_text(render_matrix(matrix), encoding="utf-8")
        print(json.dumps({"matrix_id": matrix["matrix_id"], "status": matrix["status"]}))
        return
    if args.command == "cards":
        separate(args.output, args.selections)
        pack = create_review_pack(args.case, read_json(args.selections), args.output)
        print(json.dumps({"pack_id": pack["pack_id"], "cards": len(pack["cards"])}))
        return
    if args.command == "review-status":
        print(json.dumps(summarize_responses(read_json(args.pack), read_json(args.responses), load_case(args.case))))
        return
    if args.command == "prepare":
        case = prepare_case(args.bundle, args.output, baseline_path=args.baseline)
        print(json.dumps({"case_id": case["case_id"], "targets": len(case["target_node_ids"]),
                          "documents": len(case["documents"]), "baseline_clusters": len(case["baseline"]["clusters"])}))
        return
    options = {"seed": args.seed if args.seed is not None else defaults.get("seed", 0),
               "judgments": read_json(args.judgments) if args.judgments else None,
               "experiment_metadata": read_json(args.experiment_metadata) if args.experiment_metadata else None}
    if args.command == "evaluate":
        supplied = read_json(args.result)

        def import_result(case, **kwargs):
            if supplied.get("case_id") != case["case_id"]:
                raise ValueError("Supplied clustering result belongs to another case")
            return supplied["result"]

        options.update(strategy=import_result, algorithm_id=args.algorithm_id,
                       algorithm_version=args.algorithm_version,
                       allow_unassigned=args.allow_unassigned,
                       parameters=read_json(args.parameters) if args.parameters else {})
    report = run_experiment(args.case, args.output, **options)
    print(json.dumps({"case_id": report["case_id"], "clusters": report["cluster_count"],
                      "business_judgments": report["business_judgments"]["status"]}))


if __name__ == "__main__":
    main()
