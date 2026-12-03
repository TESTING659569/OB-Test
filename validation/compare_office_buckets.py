#!/usr/bin/env python3
"""Compare office Excel data in two Cloudflare R2 buckets for shared dates."""

from __future__ import annotations

import os
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from io import BytesIO
from typing import Any

import boto3
import openpyxl
from botocore.config import Config

DEFAULT_PREFIX = "boshamlan-data/offices"
WORKBOOK_KEY = re.compile(
    r"^(?P<prefix>.+/)?year=(?P<year>\d{4})/month=(?P<month>\d{2})/"
    r"day=(?P<day>\d{2})/excel files/(?P<filename>[^/]+\.xlsx)$",
    re.IGNORECASE,
)


def build_r2_client(suffix: str = ""):
    """Create an R2 client from CF_R2_* environment variables."""
    names = {
        "endpoint": f"CF_R2_ENDPOINT_URL{suffix}",
        "access_key": f"CF_R2_ACCESS_KEY_ID{suffix}",
        "secret_key": f"CF_R2_SECRET_ACCESS_KEY{suffix}",
    }
    missing = [env_name for env_name in names.values() if not os.environ.get(env_name)]
    if missing:
        raise ValueError(f"Missing required R2 environment variables: {', '.join(missing)}")

    return boto3.client(
        "s3",
        endpoint_url=os.environ[names["endpoint"]],
        aws_access_key_id=os.environ[names["access_key"]],
        aws_secret_access_key=os.environ[names["secret_key"]],
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
        ),
    )


def _date_from_key(key: str) -> tuple[str, str] | None:
    match = WORKBOOK_KEY.match(key)
    if not match:
        return None
    try:
        day = date(
            int(match.group("year")),
            int(match.group("month")),
            int(match.group("day")),
        )
    except ValueError:
        return None
    return day.isoformat(), match.group("filename")


def list_office_workbooks(client: Any, bucket: str, prefix: str) -> dict[str, dict[str, str]]:
    """Return {ISO date: {filename: object key}} for office Excel files."""
    normalized_prefix = prefix.strip("/")
    if normalized_prefix:
        normalized_prefix += "/"

    by_date: dict[str, dict[str, str]] = defaultdict(dict)
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=normalized_prefix):
        for obj in page.get("Contents", []):
            key = obj.get("Key", "")
            parsed = _date_from_key(key)
            if parsed:
                day, filename = parsed
                by_date[day][filename] = key
    return dict(by_date)


def _normalize_cell(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _worksheet_rows(worksheet: Any) -> list[tuple[Any, ...]]:
    rows = [list(row) for row in worksheet.iter_rows(values_only=True)]
    if not rows:
        return []

    ignored_columns = {
        index
        for index, value in enumerate(rows[0])
        if isinstance(value, str) and value.strip().casefold() == "relative date"
    }
    normalized = []
    for row in rows:
        values = [
            _normalize_cell(value)
            for index, value in enumerate(row)
            if index not in ignored_columns
        ]
        while values and values[-1] is None:
            values.pop()
        normalized.append(tuple(values))
    while normalized and not normalized[-1]:
        normalized.pop()
    return normalized


def workbook_differences(first: bytes, second: bytes, detail_limit: int = 50) -> dict[str, Any]:
    """Return differing workbook cells, ignoring derived Relative Date values."""
    workbook_a = openpyxl.load_workbook(BytesIO(first), read_only=True, data_only=True)
    workbook_b = openpyxl.load_workbook(BytesIO(second), read_only=True, data_only=True)
    try:
        sheets_a = workbook_a.sheetnames
        sheets_b = workbook_b.sheetnames
        differences = len(set(sheets_a).symmetric_difference(sheets_b))
        details = []
        for sheet_name in sorted(set(sheets_a).symmetric_difference(sheets_b)):
            if len(details) < detail_limit:
                details.append(
                    {
                        "sheet": sheet_name,
                        "row": "-",
                        "field": "sheet",
                        "bucket_a": "present" if sheet_name in sheets_a else "missing",
                        "bucket_b": "present" if sheet_name in sheets_b else "missing",
                    }
                )

        for sheet_name in sorted(set(sheets_a).intersection(sheets_b)):
            rows_a = _worksheet_rows(workbook_a[sheet_name])
            rows_b = _worksheet_rows(workbook_b[sheet_name])
            row_count = max(len(rows_a), len(rows_b))
            for row_index in range(row_count):
                values_a = rows_a[row_index] if row_index < len(rows_a) else ()
                values_b = rows_b[row_index] if row_index < len(rows_b) else ()
                column_count = max(len(values_a), len(values_b))
                for column_index in range(column_count):
                    value_a = values_a[column_index] if column_index < len(values_a) else None
                    value_b = values_b[column_index] if column_index < len(values_b) else None
                    if value_a != value_b:
                        differences += 1
                        if len(details) < detail_limit:
                            headers = rows_a[0] if rows_a else (rows_b[0] if rows_b else ())
                            field = (
                                str(headers[column_index])
                                if column_index < len(headers) and headers[column_index] is not None
                                else f"column {column_index + 1}"
                            )
                            details.append(
                                {
                                    "sheet": sheet_name,
                                    "row": row_index + 1,
                                    "field": field,
                                    "bucket_a": value_a,
                                    "bucket_b": value_b,
                                }
                            )
        return {
            "difference_count": differences,
            "details": details,
            "details_truncated": max(0, differences - len(details)),
        }
    finally:
        workbook_a.close()
        workbook_b.close()


def workbook_difference_count(first: bytes, second: bytes) -> int:
    """Count differing workbook sheets/cells, ignoring derived Relative Date values."""
    return workbook_differences(first, second, detail_limit=0)["difference_count"]


def _display_value(value: Any, limit: int = 180) -> str:
    if value is None:
        return "<blank>"
    text = str(_normalize_cell(value)).replace("\r", " ").replace("\n", " ")
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _markdown_value(value: Any) -> str:
    return _display_value(value).replace("|", "\\|").replace("`", "'")


def _download(client: Any, bucket: str, key: str) -> bytes:
    response = client.get_object(Bucket=bucket, Key=key)
    return response["Body"].read()


def compare_buckets(
    client_a: Any,
    bucket_a: str,
    client_b: Any,
    bucket_b: str,
    prefix: str = DEFAULT_PREFIX,
) -> dict[str, Any]:
    """Compare workbook names and cell data only for dates present in both buckets."""
    files_a = list_office_workbooks(client_a, bucket_a, prefix)
    files_b = list_office_workbooks(client_b, bucket_b, prefix)
    dates_a, dates_b = set(files_a), set(files_b)
    shared_dates = sorted(dates_a.intersection(dates_b))
    results = []

    for day in shared_dates:
        names_a, names_b = set(files_a[day]), set(files_b[day])
        missing_a = sorted(names_b - names_a)
        missing_b = sorted(names_a - names_b)
        changed = []
        for filename in sorted(names_a.intersection(names_b)):
            data_a = _download(client_a, bucket_a, files_a[day][filename])
            data_b = _download(client_b, bucket_b, files_b[day][filename])
            workbook_diff = workbook_differences(data_a, data_b)
            if workbook_diff["difference_count"]:
                changed.append({"filename": filename, **workbook_diff})
        results.append(
            {
                "date": day,
                "matched_files": len(names_a.intersection(names_b)),
                "missing_from_bucket_a": missing_a,
                "missing_from_bucket_b": missing_b,
                "changed_files": changed,
            }
        )

    return {
        "bucket_a": bucket_a,
        "bucket_b": bucket_b,
        "dates_only_in_bucket_a": sorted(dates_a - dates_b),
        "dates_only_in_bucket_b": sorted(dates_b - dates_a),
        "shared_dates": shared_dates,
        "results": results,
    }


def _write_github_summary(report: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    lines = [
        "## Boshamlan office bucket comparison",
        "",
        f"- Bucket 1: `{report['bucket_a']}`",
        f"- Bucket 2: `{report['bucket_b']}`",
        f"- Shared data dates compared: {len(report['shared_dates'])}",
        f"- Dates only in bucket 1 (skipped): {len(report['dates_only_in_bucket_a'])}",
        f"- Dates only in bucket 2 (skipped): {len(report['dates_only_in_bucket_b'])}",
        "",
    ]
    if report["dates_only_in_bucket_a"]:
        lines.append(
            f"- Bucket 1-only dates: {', '.join(report['dates_only_in_bucket_a'])}"
        )
    if report["dates_only_in_bucket_b"]:
        lines.append(
            f"- Bucket 2-only dates: {', '.join(report['dates_only_in_bucket_b'])}"
        )
    if report["dates_only_in_bucket_a"] or report["dates_only_in_bucket_b"]:
        lines.append("")

    if report["results"]:
        lines.extend(
            [
                "| Date | Matching files | Missing in bucket 1 | Missing in bucket 2 | Changed files |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for result in report["results"]:
            lines.append(
                f"| {result['date']} | {result['matched_files']} "
                f"| {len(result['missing_from_bucket_a'])} "
                f"| {len(result['missing_from_bucket_b'])} "
                f"| {len(result['changed_files'])} |"
            )
            for item in result["changed_files"]:
                lines.extend(
                    [
                        "",
                        f"**{result['date']} — `{item['filename']}` "
                        f"({item['difference_count']} differences):**",
                        "",
                        "| Sheet | Row | Field | Bucket 1 value | Bucket 2 value |",
                        "|---|---:|---|---|---|",
                    ]
                )
                for detail in item["details"]:
                    lines.append(
                        f"| {_markdown_value(detail['sheet'])} | {detail['row']} "
                        f"| {_markdown_value(detail['field'])} "
                        f"| `{_markdown_value(detail['bucket_a'])}` "
                        f"| `{_markdown_value(detail['bucket_b'])}` |"
                    )
                if item["details_truncated"]:
                    lines.append(
                        f"\n_Showing first {len(item['details'])} differences; "
                        f"{item['details_truncated']} more omitted._"
                    )
    else:
        lines.append("No dates with office Excel data were present in both buckets; nothing was compared.")

    with open(summary_path, "a", encoding="utf-8") as summary:
        summary.write("\n".join(lines) + "\n")


def main() -> int:
    prefix = os.environ.get("OFFICE_R2_PREFIX", DEFAULT_PREFIX)
    bucket_a = os.environ.get("CF_R2_BUCKET_NAME")
    bucket_b = os.environ.get("CF_R2_BUCKET_NAME2")
    if not bucket_a or not bucket_b:
        print("ERROR: CF_R2_BUCKET_NAME and CF_R2_BUCKET_NAME2 are required.", file=sys.stderr)
        return 2

    report = compare_buckets(
        build_r2_client(),
        bucket_a,
        build_r2_client("2"),
        bucket_b,
        prefix,
    )

    print(f"Office data prefix: {prefix}")
    print(f"Dates compared: {len(report['shared_dates'])}")
    print(f"Dates only in bucket 1 (skipped): {len(report['dates_only_in_bucket_a'])}")
    print(f"Dates only in bucket 2 (skipped): {len(report['dates_only_in_bucket_b'])}")
    if report["dates_only_in_bucket_a"]:
        print(f"  Bucket 1-only dates: {', '.join(report['dates_only_in_bucket_a'])}")
    if report["dates_only_in_bucket_b"]:
        print(f"  Bucket 2-only dates: {', '.join(report['dates_only_in_bucket_b'])}")

    has_differences = False
    for result in report["results"]:
        missing_a = result["missing_from_bucket_a"]
        missing_b = result["missing_from_bucket_b"]
        changed = result["changed_files"]
        print(
            f"{result['date']}: {result['matched_files']} matching filenames, "
            f"{len(missing_a)} missing in bucket 1, {len(missing_b)} missing in bucket 2, "
            f"{len(changed)} changed workbooks"
        )
        if missing_a:
            print(f"  Missing from bucket 1: {', '.join(missing_a)}")
        if missing_b:
            print(f"  Missing from bucket 2: {', '.join(missing_b)}")
        for item in changed:
            print(f"  Changed: {item['filename']} ({item['difference_count']} differing cells/sheets)")
            for detail in item["details"]:
                print(
                    f"    {detail['sheet']} row {detail['row']} / {detail['field']}: "
                    f"bucket 1={_display_value(detail['bucket_a'])!r}; "
                    f"bucket 2={_display_value(detail['bucket_b'])!r}"
                )
            if item["details_truncated"]:
                print(
                    f"    ... {item['details_truncated']} additional differences omitted "
                    f"(showing up to 50)"
                )
        has_differences = has_differences or bool(missing_a or missing_b or changed)

    _write_github_summary(report)
    if not report["shared_dates"]:
        print("No shared data dates; no comparisons were needed.")
        return 0
    if has_differences:
        print("Differences found; failing validation with exit code 1.")
    else:
        print("All compared office workbooks match.")
    return 1 if has_differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
