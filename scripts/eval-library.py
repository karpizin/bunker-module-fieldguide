"""Measure lexical retrieval, hybrid retrieval and exact-source answers independently."""

from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path

from fieldguide.inference import InferenceError, Ollama
from fieldguide.library import LibrarySearch, file_sha256


class LexicalOnly:
    def slot(self):
        raise InferenceError("lexical control")


def measured(search, query, region):
    candidates = []
    start = time.perf_counter()
    result = search.search(query, region, candidate_trace=candidates)
    return result, candidates, round((time.perf_counter() - start) * 1000, 2)


def summarize(rows):
    def p95(key):
        values = sorted(row[key] for row in rows if key in row)
        return values[math.ceil(len(values) * 0.95) - 1] if values else None

    positive = [row for row in rows if row["expected"]]
    answered = [row for row in rows if row["answer_expected"] == "source"]
    negative = [row for row in rows if row["answer_expected"] == "none"]
    return {
        "retrieval_cases": len(positive),
        "lexical_hits_top5": sum(bool(set(row["expected"]) & set(row["lexical"])) for row in positive),
        "hybrid_hits_top5": sum(bool(set(row["expected"]) & set(row["hybrid"])) for row in positive),
        "hybrid_active": sum(row["search_mode"] == "hybrid" for row in rows),
        "answer_cases": len(answered), "answer_with_correct_sources": sum(row["answer_ok"] for row in answered),
        "abstention_cases": len(negative), "correct_abstentions": sum(row["answer_ok"] for row in negative),
        "lexical_p95_ms": p95("lexical_ms"), "hybrid_p95_ms": p95("hybrid_ms"), "answer_p95_ms": p95("answer_ms"),
    }


def evaluate(questions, lexical, hybrid, chat):
    if len({row["id"] for row in questions}) != len(questions) or not questions:
        raise ValueError("empty or duplicate benchmark test ID")
    rows = []
    for question in questions:
        if set(question) != {"id", "query", "region", "expected", "answer"} or question["answer"] not in (
            "skip", "source", "none",
        ):
            raise ValueError("invalid benchmark case")
        args = (question["query"], question["region"])
        _, words, lexical_ms = measured(lexical, *args)
        result, vectors, hybrid_ms = measured(hybrid, *args)
        row = {"id": question["id"], "expected": question["expected"], "lexical": words, "hybrid": vectors,
               "search_mode": result["search_mode"], "lexical_ms": lexical_ms, "hybrid_ms": hybrid_ms,
               "answer_expected": question["answer"]}
        if question["answer"] != "skip":
            answer, _, elapsed = measured(chat, *args)
            citations = {item["citation_id"]: item["body_markdown"] for item in answer["items"]}
            passages = answer.get("answer", {}).get("passages", [])
            cited = {passage["citation_id"] for passage in passages}
            exact = all(passage["citation_id"] in citations and passage["text"] in citations[passage["citation_id"]]
                        for passage in passages)
            row.update(answer_ms=elapsed, answer_status=answer["answer_status"], cited=sorted(cited),
                       answer_ok=(bool(cited) and exact and cited <= set(question["expected"]) if question["answer"] == "source"
                                  else not passages and answer["answer_status"] == "insufficient_evidence"))
        rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--questions", required=True, type=Path)
    parser.add_argument("--chat-model", required=True)
    parser.add_argument("--chat-digest", required=True)
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--allow-internal", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    source = args.database, args.sha256
    admission = {"allow_internal": args.allow_internal}
    local = Ollama(args.ollama_url)
    local.check_model(args.chat_model, args.chat_digest)
    lexical = LibrarySearch.load(*source, LexicalOnly(), None, **admission)
    hybrid = LibrarySearch.load(*source, local, None, **admission)
    chat = LibrarySearch.load(*source, local, args.chat_model, **admission)
    rows = evaluate(json.loads(args.questions.read_bytes()), lexical, hybrid, chat)
    local.check_model(args.chat_model, args.chat_digest)
    receipt = {"database_sha256": args.sha256, "questions_sha256": file_sha256(args.questions),
               "library": hybrid.metadata, "chat_model": args.chat_model, "chat_digest": args.chat_digest,
               "summary": summarize(rows), "cases": rows}
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps(receipt["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
