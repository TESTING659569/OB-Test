"""Focused tests for same-day office workbook comparison."""

import unittest
from io import BytesIO

from openpyxl import Workbook

from validation.compare_office_buckets import (
    _date_from_key,
    compare_buckets,
    workbook_difference_count,
    workbook_differences,
)


def workbook_bytes(views: str, relative_date: str) -> bytes:
    workbook = Workbook()
    info = workbook.active
    info.title = "info"
    info.append(["Name", "URL"])
    info.append(["Office", "https://example.test/office"])

    main = workbook.create_sheet("main")
    main.append(["Name", "Views", "Relative Date"])
    main.append(["Listing", views, relative_date])

    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


class FakePaginator:
    def __init__(self, client):
        self.client = client

    def paginate(self, Bucket, Prefix):
        yield {"Contents": [{"Key": key} for key in self.client.objects[Bucket]]}


class FakeR2Client:
    def __init__(self, objects):
        self.objects = objects

    def get_paginator(self, operation):
        self.assert_listing_operation(operation)
        return FakePaginator(self)

    @staticmethod
    def assert_listing_operation(operation):
        if operation != "list_objects_v2":
            raise AssertionError(f"Unexpected operation: {operation}")

    def get_object(self, Bucket, Key):
        return {"Body": BytesIO(self.objects[Bucket][Key])}


class CompareOfficeBucketsTests(unittest.TestCase):
    def test_extracts_valid_office_date_partition(self):
        self.assertEqual(
            _date_from_key(
                "boshamlan-data/offices/year=2026/month=02/day=03/"
                "excel files/office.xlsx"
            ),
            ("2026-02-03", "office.xlsx"),
        )

    def test_ignores_dates_not_in_calendar_and_non_workbook_keys(self):
        self.assertIsNone(
            _date_from_key(
                "boshamlan-data/offices/year=2026/month=02/day=30/"
                "excel files/office.xlsx"
            )
        )
        self.assertIsNone(
            _date_from_key(
                "boshamlan-data/offices/year=2026/month=02/day=03/"
                "images/office/photo.jpg"
            )
        )

    def test_ignores_derived_relative_date_but_compares_office_data(self):
        first = workbook_bytes("10", "today")
        same_data = workbook_bytes("10", "yesterday")
        changed_data = workbook_bytes("11", "today")

        self.assertEqual(workbook_difference_count(first, same_data), 0)
        self.assertGreater(workbook_difference_count(first, changed_data), 0)

    def test_returns_field_and_values_for_workbook_differences(self):
        diff = workbook_differences(
            workbook_bytes("10", "today"),
            workbook_bytes("11", "yesterday"),
        )

        self.assertEqual(diff["difference_count"], 1)
        self.assertEqual(
            diff["details"],
            [
                {
                    "sheet": "main",
                    "row": 2,
                    "field": "Views",
                    "bucket_a": "10",
                    "bucket_b": "11",
                }
            ],
        )

    def test_compares_only_dates_present_in_both_buckets(self):
        prefix = "boshamlan-data/offices"
        shared = f"{prefix}/year=2026/month=02/day=03/excel files/office.xlsx"
        only_a = f"{prefix}/year=2026/month=02/day=04/excel files/office.xlsx"
        only_b = f"{prefix}/year=2026/month=02/day=05/excel files/office.xlsx"
        data = workbook_bytes("10", "today")
        client_a = FakeR2Client({"bucket-a": {shared: data, only_a: data}})
        client_b = FakeR2Client({"bucket-b": {shared: data, only_b: data}})

        report = compare_buckets(client_a, "bucket-a", client_b, "bucket-b")

        self.assertEqual(report["shared_dates"], ["2026-02-03"])
        self.assertEqual(report["dates_only_in_bucket_a"], ["2026-02-04"])
        self.assertEqual(report["dates_only_in_bucket_b"], ["2026-02-05"])
        self.assertEqual(report["results"][0]["changed_files"], [])


if __name__ == "__main__":
    unittest.main()
