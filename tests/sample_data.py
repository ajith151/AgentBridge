"""Records shared by the tests."""

from datetime import UTC, datetime

T0 = datetime(2026, 10, 1, tzinfo=UTC)
T1 = datetime(2026, 10, 2, tzinfo=UTC)
T2 = datetime(2026, 10, 3, tzinfo=UTC)


def crm_records() -> dict[str, list[dict]]:
    return {
        "company": [
            {
                "id": "c1",
                "name": "ABC Technologies",
                "industry": "Technology",
                "country": "India",
                "updated_at": T0,
            },
            {
                "id": "c2",
                "name": "Northwind Foods",
                "industry": "Retail",
                "country": "India",
                "updated_at": T0,
            },
            {
                "id": "c3",
                "name": "Globex",
                "industry": "Technology",
                "country": "USA",
                "access_tags": ["sales-us"],
                "updated_at": T0,
            },
        ],
        "contact": [
            {
                "id": "p1",
                "first_name": "Asha",
                "last_name": "Rao",
                "email": "asha@abc.example",
                "notes": "Interested in the enterprise subscription",
                "relationships": [{"kind": "works_at", "entity_type": "company", "id": "c1"}],
                "updated_at": T0,
            },
        ],
        "deal": [
            {
                "id": "d1",
                "name": "ABC enterprise plan",
                "amount": "120000",
                "currency": "USD",
                "status": "open",
                "updated_at": T0,
            },
        ],
    }
