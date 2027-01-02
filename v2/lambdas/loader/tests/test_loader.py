import io
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Self, TypedDict

if TYPE_CHECKING:
    from lambdas.loader import handler as handler
else:
    import pricing_loader_handler as handler
import pytest
from defusedxml import EntitiesForbidden
from parse_csv import I95Row, parse_trip_pricing_csv
from parse_xml import I66Row, parse_trip_pricing_xml


class S3Object(TypedDict):
    Body: io.BytesIO
    ContentLength: int


def test_module_imports_without_psycopg() -> None:
    loader = Path(__file__).resolve().parents[1]
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, handler; assert 'psycopg' not in sys.modules",
        ],
        cwd=loader,
        check=True,
    )


def test_eventbridge_object_is_normalized() -> None:
    event = {
        "source": "aws.s3",
        "detail-type": "Object Created",
        "detail": {
            "bucket": {"name": "raw-bucket"},
            "object": {
                "key": "raw/feed=i95/date=2026-08-16/1200Z.csv",
                "size": 42,
            },
        },
    }
    assert list(handler._event_objects(event)) == [
        (
            "raw-bucket",
            "raw/feed=i95/date=2026-08-16/1200Z.csv",
            42,
        )
    ]


def test_direct_s3_object_remains_replayable() -> None:
    event = {
        "Records": [
            {
                "s3": {
                    "bucket": {"name": "raw-bucket"},
                    "object": {
                        "key": "raw%2Ffeed%3Di66%2Fdate%3D2026-08-16%2F1200Z.xml",
                        "size": 42,
                    },
                }
            }
        ]
    }
    assert next(iter(handler._event_objects(event)))[1].endswith("1200Z.xml")


def test_handler_reads_and_loads_eventbridge_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "raw/feed=i66/date=2026-08-16/1200Z.xml"
    payload = (
        b'<root><opt IntervalDateTime="2026-08-16T11:55:00Z" '
        b'IntervalEndDateTime="2026-08-16T12:00:00Z" '
        b'CalculatedDateTime="2026-08-16T11:54:00Z" CorridorID="66" '
        b'CorridorName="I-66" StartZoneID="1" StartZoneName="A" '
        b'EndZoneID="2" EndZoneName="B" ZoneTollRate="3.50" /></root>'
    )

    class S3:
        def get_object(self, **kwargs: object) -> S3Object:
            assert kwargs == {"Bucket": "raw-bucket", "Key": key}
            return {"Body": io.BytesIO(payload), "ContentLength": len(payload)}

    loaded: list[tuple[str, list[I95Row] | list[I66Row], str]] = []
    monkeypatch.setenv("RAW_BUCKET", "raw-bucket")

    def _strict_callback_1(service: str) -> object:
        return S3()

    monkeypatch.setattr(handler.boto3, "client", _strict_callback_1)

    def record_load(
        feed: str, rows: list[I95Row] | list[I66Row], *, s3_key: str
    ) -> None:
        loaded.append((feed, rows, s3_key))

    monkeypatch.setattr(handler, "_load", record_load)
    handler.handler(
        {
            "source": "aws.s3",
            "detail-type": "Object Created",
            "detail": {
                "bucket": {"name": "raw-bucket"},
                "object": {"key": key, "size": len(payload)},
            },
        },
        None,
    )
    assert loaded[0][0] == "i66"
    assert loaded[0][2] == key
    assert len(loaded[0][1]) == 1


I95_HEADER = (
    "ZONETOLLRATE,ODPAIRNAME,ODPAIRID,STARTZONENAME,STARTZONEID,INTERVALENDDATETI,"
    "CURRENTDATETIME,ENDZONENAME,ENDZONEID,CORRIDORN,CORRIDORID,CALULCATEDDATETIM,"
    "LINKSTATUS"
)
I66_ROW = (
    '<opt IntervalDateTime="2026-08-16T11:55:00Z" '
    'IntervalEndDateTime="2026-08-16T12:00:00Z" '
    'CalculatedDateTime="2026-08-16T11:54:00Z" CorridorID="66" CorridorName="I-66" '
    'StartZoneID="{start}" StartZoneName="A" EndZoneID="2" EndZoneName="B" '
    'ZoneTollRate="{toll}" />'
)


def i95_file(toll: str = "2.50", pair: str = "1", at: str = "16/08/26 12:00:00") -> str:
    return (
        f"{I95_HEADER}\n------------,----------,--------\n\n"
        f"{toll},A TO B,{pair},A,10,{at},{at},B,20,I-95,95,{at},OPEN\n , \n"
    )


def stored(
    monkeypatch: pytest.MonkeyPatch, key: str, text: str
) -> list[I95Row] | list[I66Row]:
    payload = text.encode()

    class S3:
        def get_object(self, **kwargs: object) -> S3Object:
            return {"Body": io.BytesIO(payload), "ContentLength": len(payload)}

    loaded: list[list[I95Row] | list[I66Row]] = []
    monkeypatch.setenv("RAW_BUCKET", "raw-bucket")

    def client(service: str) -> object:
        return S3()

    def record_load(
        feed: str, rows: list[I95Row] | list[I66Row], *, s3_key: str
    ) -> None:
        loaded.append(rows)

    monkeypatch.setattr(handler.boto3, "client", client)
    monkeypatch.setattr(handler, "_load", record_load)
    handler.handler(
        {
            "source": "aws.s3",
            "detail-type": "Object Created",
            "detail": {
                "bucket": {"name": "raw-bucket"},
                "object": {"key": key, "size": len(payload)},
            },
        },
        None,
    )
    (rows,) = loaded
    return rows


I95_KEY = "raw/feed=i95/date=2026-08-16/1600Z.csv"
I66_KEY = "raw/feed=i66/date=2026-08-16/1200Z.xml"


def test_a_real_shaped_i95_file_loads_its_one_data_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (row,) = stored(monkeypatch, I95_KEY, i95_file())
    assert isinstance(row, I95Row)
    assert row.interval_end_at == datetime(2026, 8, 16, 16, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("key", "text", "error"),
    [
        (I95_KEY, i95_file(toll="500.01"), "ZONETOLLRATE outside allowed range"),
        (I95_KEY, i95_file(toll="-0.01"), "ZONETOLLRATE outside allowed range"),
        (I95_KEY, i95_file(toll="NaN"), "ZONETOLLRATE outside allowed range"),
        (I95_KEY, i95_file(pair="0"), "ODPAIRID outside allowed range"),
        (I95_KEY, i95_file(pair="1000001"), "ODPAIRID outside allowed range"),
        (I95_KEY, f"{I95_HEADER}\n---,---\n", "no data rows"),
        (
            I66_KEY,
            f"<root>{I66_ROW.format(start='1', toll='500.01')}</root>",
            "ZoneTollRate outside allowed range",
        ),
        (
            I66_KEY,
            f"<root>{I66_ROW.format(start='0', toll='3.50')}</root>",
            "StartZoneID outside allowed range",
        ),
    ],
)
def test_a_file_with_a_value_out_of_bounds_loads_nothing(
    monkeypatch: pytest.MonkeyPatch, key: str, text: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        stored(monkeypatch, key, text)


def test_an_xml_file_that_defines_an_entity_loads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = (
        '<!DOCTYPE root [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
        f"<root>{I66_ROW.format(start='1', toll='3.50')}&b;</root>"
    )
    with pytest.raises(EntitiesForbidden):
        stored(monkeypatch, I66_KEY, text)


def test_an_i95_file_holding_two_intervals_loads_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    second = i95_file(at="16/08/26 12:05:00").split("\n", 1)[1]
    rows = stored(monkeypatch, I95_KEY, i95_file() + second)
    assert [row.interval_end_at.minute for row in rows] == [0, 5]


@pytest.mark.parametrize(("polled", "hour"), [("0510Z", 5), ("0610Z", 6)])
def test_the_repeated_autumn_hour_loads_as_the_hour_it_was_polled(
    monkeypatch: pytest.MonkeyPatch, polled: str, hour: int
) -> None:
    (row,) = stored(
        monkeypatch,
        f"raw/feed=i95/date=2026-11-01/{polled}.csv",
        i95_file(at="01/11/26 01:10:00"),
    )
    assert isinstance(row, I95Row)
    assert row.interval_end_at == datetime(2026, 11, 1, hour, 10, tzinfo=UTC)
    assert row.calculated_at == row.interval_end_at


def test_empty_event_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def _strict_callback_2(service: str) -> object:
        return object()

    monkeypatch.setattr(handler.boto3, "client", _strict_callback_2)
    with pytest.raises(ValueError, match="no supported S3 objects"):
        handler.handler({}, None)


def test_i95_parser_contract() -> None:
    csv_text = """ZONETOLLRATE,ODPAIRNAME,ODPAIRID,STARTZONENAME,STARTZONEID,INTERVALENDDATETI,CURRENTDATETIME,ENDZONENAME,ENDZONEID,CORRIDORN,CORRIDORID,CALULCATEDDATETIM,LINKSTATUS
2.50,A TO B,1,A,10,16/08/26 12:00:00,16/08/26 11:59:00,B,20,I-95,95,16/08/26 11:58:00,OPEN
"""
    rows = parse_trip_pricing_csv(csv_text, datetime(2026, 8, 16, 16, 0, tzinfo=UTC))
    assert len(rows) == 1
    assert str(rows[0].zone_toll_rate_usd) == "2.50"


def test_i66_parser_contract() -> None:
    xml = '<root><opt IntervalDateTime="2026-08-16T11:55:00Z" IntervalEndDateTime="2026-08-16T12:00:00Z" CalculatedDateTime="2026-08-16T11:54:00Z" CorridorID="66" CorridorName="I-66" StartZoneID="1" StartZoneName="A" EndZoneID="2" EndZoneName="B" ZoneTollRate="3.50" /></root>'
    rows = parse_trip_pricing_xml(xml)
    assert len(rows) == 1
    assert str(rows[0].zone_toll_rate_usd) == "3.50"


def test_load_batches_rows_and_keeps_success_markers_on_noop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Cursor:
        def __init__(self) -> None:
            self.rowcount = 0
            self.calls: list[tuple[str, list[dict[str, object]]]] = []

        def __enter__(self) -> "Self":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def executemany(self, sql: str, params: list[dict[str, object]]) -> None:
            self.calls.append((sql, params))

    class Connection:
        cursor_instance = Cursor()

        def transaction(self) -> "Self":
            return self

        def cursor(self) -> Cursor:
            return self.cursor_instance

        def __enter__(self) -> "Self":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def close(self) -> None:
            return None

    xml = '<root><opt IntervalDateTime="2026-08-16T11:55:00Z" IntervalEndDateTime="2026-08-16T12:00:00Z" CalculatedDateTime="2026-08-16T11:54:00Z" CorridorID="66" CorridorName="I-66" StartZoneID="1" StartZoneName="A" EndZoneID="2" EndZoneName="B" ZoneTollRate="3.50" /></root>'
    rows = parse_trip_pricing_xml(xml)

    def _strict_callback_3(**_kwargs: object) -> object:
        return Connection()

    monkeypatch.setattr(handler, "_connect", _strict_callback_3)
    for name in ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER"):
        monkeypatch.setenv(name, "5432" if name == "DB_PORT" else "test")

    with caplog.at_level("INFO"):
        handler._load("i66", rows, s3_key="raw/feed=i66/date=2026-08-17/1200Z.xml")

    assert len(Connection.cursor_instance.calls) == 1
    assert "V2_LOAD_ROWS i66 0" in caplog.text
    assert "V2_LOAD_OK i66" in caplog.text
    assert "V2_LOAD_OBJECT_OK i66" in caplog.text
