#!/usr/bin/env python3
"""Export visible native Codex records with privacy redactions."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re


VISIBLE_TYPES = {
    "message", "function_call", "function_call_output",
    "custom_tool_call", "custom_tool_call_output",
}
TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})")
LOCAL_PATH = re.compile(r"/Users/[^/\s\\\"']+")


def redact(value, private_values):
    if isinstance(value, str):
        value = LOCAL_PATH.sub("<HOME>", value)
        for private in private_values:
            value = value.replace(private, "<PRIVATE_VALUE>")
        return TOKEN.sub("<REDACTED_TOKEN>", value)
    if isinstance(value, list):
        return [redact(item, private_values) for item in value]
    if isinstance(value, dict):
        return {key: redact(item, private_values) for key, item in value.items()}
    return value


def export(source: Path, output: Path, private_values=()):
    snapshot = source.read_bytes()
    records = []
    incomplete = 0
    excluded = {}
    for line in snapshot.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            incomplete += 1
            continue
        payload = event.get("payload", {})
        kind = payload.get("type")
        reason = None
        if event.get("type") != "response_item":
            reason = "runtime_event"
        elif kind not in VISIBLE_TYPES:
            reason = "internal_record"
        elif kind == "message" and (
            payload.get("role") not in ("user", "assistant")
            or payload.get("channel") == "analysis"
        ):
            reason = "internal_message"
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        records.append(redact(event, private_values))
    output.mkdir(parents=True, exist_ok=True)
    target = output / "01-codex-session.redacted.jsonl"
    target.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8")
    messages = ["# AI 对话原文（便于阅读的消息视图）\n",
                "用户与助手消息按原始顺序排列；工具调用及完整返回另见同目录 JSONL。\n"]
    for event in records:
        payload = event["payload"]
        if payload["type"] != "message":
            continue
        text = "\n".join(
            item.get("text", "") for item in payload.get("content", [])
            if isinstance(item, dict) and item.get("type") in ("input_text", "output_text", "text"))
        messages.append(f'\n## {payload["role"]} · {event.get("timestamp", "")}\n\n{text}\n')
    (output / "02-conversation.md").write_text("".join(messages), encoding="utf-8")
    manifest = {
        "format": "Filtered native Codex JSONL records; not a reconstructed summary",
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_file": source.name,
        "source_snapshot_bytes": len(snapshot),
        "included_records": len(records),
        "excluded_records": excluded,
        "incomplete_lines_at_snapshot": incomplete,
        "first_record_at": records[0].get("timestamp") if records else None,
        "last_record_at": records[-1].get("timestamp") if records else None,
        "privacy_redactions": [
            "local home paths", "token-like credentials",
            "configured private names and provider endpoints"],
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for line in target.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        p = record["payload"]
        assert p["type"] in VISIBLE_TYPES
        assert p.get("role") not in ("system", "developer")
        assert p.get("channel") != "analysis"
    print(json.dumps({
        "included_records": len(records),
        "bytes": target.stat().st_size,
        "incomplete_lines": incomplete,
        "last_record_at": manifest["last_record_at"]}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--redact-text", action="append", default=[])
    arguments = parser.parse_args()
    export(arguments.source, arguments.output, arguments.redact_text)
