"""Made-up companies and people. One of them, Nour, works for both companies with different permissions."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import argon2
import psycopg

COMPANIES = {"cedar": "Cedar Supplies", "palm": "Palm Trading"}
PEOPLE = {
    "layla": ("Layla", {"cedar": "owner"}),
    "omar": ("Omar", {"cedar": "manager"}),
    "sara": ("Sara", {"cedar": "staff"}),
    "nour": ("Nour", {"cedar": "manager", "palm": "staff"}),
    "hadi": ("Hadi", {"palm": "owner"}),
    "rami": ("Rami", {"palm": "manager"}),
    "dina": ("Dina", {"palm": "staff"}),
}
# Both companies have an order 101, 102 and 103. A number on the screen says nothing about whose order it is.
ORDERS = {
    "draft": ("Corner bakery", 12_000, "Call before delivery"),
    "sent": ("Harbour hotel", 48_000, "Leave at the back door"),
    "closed": ("City school", 9_500, "Paid on delivery"),
}


@dataclass
class DemoData:
    """Identifiers and passwords of one run. New ones every time, so nothing here is worth stealing."""

    companies: dict[str, UUID] = field(default_factory=lambda: {key: uuid4() for key in COMPANIES})
    people: dict[str, UUID] = field(default_factory=lambda: {key: uuid4() for key in PEOPLE})
    orders: dict[str, UUID] = field(default_factory=lambda: {f"{c}.{state}": uuid4() for c in COMPANIES for state in ORDERS})
    passwords: dict[str, str] = field(default_factory=lambda: {key: secrets.token_urlsafe(12) for key in PEOPLE})
    # The note of each order, with a number that only this order has. If it turns up in an answer to somebody else, the answer leaked.
    marks: dict[str, str] = field(
        default_factory=lambda: {f"{c}.{state}": f"{note}, ref {secrets.token_hex(4)}" for c in COMPANIES for state, (_, _, note) in ORDERS.items()}
    )

    def email(self, person: str) -> str:
        return f"{person}@example.com"

    def add_people(self, admin: str) -> None:
        hasher = argon2.PasswordHasher()
        with psycopg.connect(admin) as connection:
            for key, name in COMPANIES.items():
                connection.execute("INSERT INTO app.companies (id, name) VALUES (%s, %s)", [self.companies[key], name])
            for person, (name, _) in PEOPLE.items():
                connection.execute(
                    "INSERT INTO app.users (id, email, name, password_hash) VALUES (%s, %s, %s, %s)",
                    [self.people[person], self.email(person), name, hasher.hash(self.passwords[person])],
                )

    def reset(self, admin: str) -> None:
        """Puts memberships and orders back. Sessions stay: people remain signed in."""
        with psycopg.connect(admin) as connection:
            # As the administrator and without triggers: this is the starting point and not something a person did.
            connection.execute("SET LOCAL session_replication_role = replica")
            connection.execute("TRUNCATE app.events, app.refunds, app.membership_grants, app.memberships, app.orders RESTART IDENTITY CASCADE")
            connection.execute("UPDATE app.companies SET last_number = 100 + %s", [len(ORDERS)])
            for person, (_, roles) in PEOPLE.items():
                for company, role in roles.items():
                    connection.execute(
                        "INSERT INTO app.memberships (company_id, user_id, role) VALUES (%s, %s, %s)",
                        [self.companies[company], self.people[person], role],
                    )
            for company, creator in (("cedar", "layla"), ("palm", "hadi")):
                for number, (state, (customer, cents, _)) in enumerate(ORDERS.items(), start=101):
                    key = f"{company}.{state}"
                    connection.execute(
                        "INSERT INTO app.orders (id, company_id, number, customer, note, amount_cents, status, created_by)"
                        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        [self.orders[key], self.companies[company], number, customer, self.marks[key], cents, state, self.people[creator]],
                    )
