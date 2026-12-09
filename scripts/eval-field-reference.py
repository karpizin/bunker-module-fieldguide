"""Verify the user-visible citation for each field-reference question."""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

from fieldguide.inference import Ollama
from fieldguide.library import LibrarySearch, file_sha256


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--probes", type=Path, action="append", required=True)
    parser.add_argument("--question-bank", type=Path, help="also measure visibility, not correctness")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--chat-model", required=True)
    parser.add_argument("--chat-digest", required=True)
    args = parser.parse_args()
    local = Ollama(args.ollama_url)
    local.check_model(args.chat_model, args.chat_digest)
    guide = LibrarySearch.load(args.database, args.sha256, local, args.chat_model, allow_internal=True)
    cases = [case for path in args.probes for case in json.loads(path.read_bytes())]
    rows = []
    for query, suffix, *exclusions in cases + [["контрольнаяабракадабра", None], ["Как перепрошить офисный принтер?", None]]:
        trace = []
        result = guide.search(query, "RU-MOS", candidate_trace=trace)
        expected = f"{guide.metadata['library_id']}:{suffix}" if suffix else None
        visible = [item["citation_id"] for key in ("items", "related_items") for item in result.get(key, [])]
        rejected = [citation for citation in visible if any(citation.endswith(suffix) for suffix in exclusions)]
        rows.append({"query": query, "expected": expected, "candidates": trace, "visible": visible,
                     "answer_status": result["answer_status"], "forbidden_visible": rejected,
                     "ok": (expected in visible if expected else not visible) and not rejected and "answer" not in result})
    bank = []
    totals: dict[str, dict[str, int]] = defaultdict(lambda: {"questions": 0, "visible": 0})
    if args.question_bank:
        for group in re.split(r"^## ", args.question_bank.read_text(encoding="utf-8"), flags=re.MULTILINE)[1:]:
            topic = group.splitlines()[0]
            for query in re.findall(r"^\d+\. (.+\?)$", group, re.MULTILINE):
                result = guide.search(query, "RU-MOS")
                visible = [item["citation_id"] for key in ("items", "related_items") for item in result.get(key, [])]
                totals[topic]["questions"] += 1
                totals[topic]["visible"] += bool(visible)
                bank.append({"topic": topic, "query": query, "visible": visible})
    local.check_model(args.chat_model, args.chat_digest)
    report = {"database_sha256": args.sha256, "probes_sha256": {str(path): file_sha256(path) for path in args.probes},
              "chat_digest": args.chat_digest,
              "library": guide.metadata, "shown_references": sum(row["ok"] for row in rows if row["expected"]),
              "reference_cases": len(cases), "negative_controls": sum(row["ok"] for row in rows if not row["expected"]),
              "results": rows, "bank_visibility_only": dict(totals), "bank_results": bank}
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k not in ("results", "bank_results", "library")},
                     ensure_ascii=False))
    if not all(row["ok"] for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
