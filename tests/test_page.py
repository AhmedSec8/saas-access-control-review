"""The page of the orders desk in a real browser: what only shows when two people work at the same time."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from access_review.browser import launch
from access_review.lab import LabError, OrdersDesk

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def chromium() -> Iterator[Any]:
    with sync_api.sync_playwright() as playwright:
        try:
            browser = launch(playwright.chromium)
        except LabError:
            pytest.skip("no browser on this computer")
        yield browser
        browser.close()


@pytest.fixture
def window(chromium: Any, lab: OrdersDesk) -> Iterator[Any]:
    contexts = []

    def one(name: str, path: str = "") -> Any:
        context = chromium.new_context(locale="en-GB", viewport={"width": 1200, "height": 800})
        contexts.append(context)
        page = context.new_page()
        page.set_default_timeout(10_000)
        page.goto(lab.base_url)
        page.click(f"[data-test=sign-in-as][data-email='{lab.data.email(name)}']")
        page.wait_for_selector("[data-test=company-name]")
        if path:
            page.goto(f"{lab.base_url}/#/{path}")
        return page

    yield one
    for context in contexts:
        context.close()


def said(page: Any) -> str:
    page.wait_for_selector("[data-test=message]:not([data-code=''])")
    return str(page.get_attribute("[data-test=message]", "data-code"))


def test_an_older_list_of_members_does_not_bring_a_role_back(window: Any, sign_in: Any, lab: OrdersDesk, store: psycopg.Connection) -> None:
    owner = sign_in("layla")
    owner.ask("PUT", owner.member("omar"), version=1, role="owner", active=True)
    members = f"{lab.data.companies['cedar']}/members"
    layla, omar = window("layla", members), window("omar", members)
    nour = f"[data-test=member][data-id='{lab.data.people['nour']}']"

    # Omar has begun to change Nour, on a page that still shows her as a manager.
    omar.locator(f"{nour} [data-test=member-active]").uncheck()
    layla.locator(f"{nour} [data-test=role]").select_option("staff")
    layla.locator(f"{nour} [data-test=member-save]").click()
    assert said(layla) == "saved"
    omar.locator(f"{nour} [data-test=member-save]").click()
    assert said(omar) == "changed_by_someone_else"

    # Now he sees what is stored, and his unsaved change is gone, so that a second click cannot do it after all.
    assert omar.locator(f"{nour} [data-test=role]").input_value() == "staff"
    assert omar.locator(f"{nour} [data-test=member-active]").is_checked()
    query = "SELECT role, active, version FROM app.memberships WHERE company_id = %s AND user_id = %s"
    assert store.execute(query, [lab.data.companies["cedar"], lab.data.people["nour"]]).fetchone() == ("staff", True, 2)


@pytest.mark.parametrize(("language", "direction", "roles"), [("ar", "rtl", "مدير في Cedar Supplies، موظف في Palm Trading"), ("en", "ltr", None)])
def test_the_entrance_speaks_both_languages(chromium: Any, lab: OrdersDesk, language: str, direction: str, roles: str | None) -> None:
    page = chromium.new_page()
    page.goto(lab.base_url)
    page.click(f"[data-test=lang-{language}]")
    assert page.get_attribute("html", "dir") == direction
    text = page.locator(f"[data-email='{lab.data.email('nour')}']").inner_text()
    assert (roles or "Manager at Cedar Supplies, Staff at Palm Trading") in text
    page.close()


def test_nothing_that_somebody_typed_becomes_markup(window: Any, sign_in: Any, lab: OrdersDesk) -> None:
    text = "<img src=x onerror=document.title='run'>"
    omar = sign_in("omar")
    omar.ask("PATCH", omar.order("cedar.draft"), version=1, customer=text, note=text)
    page = window("sara")
    page.locator("[data-test=order]", has_text=text).wait_for()
    assert page.title() != "run"


def test_a_refund_whose_answer_got_lost_is_not_paid_again(window: Any, lab: OrdersDesk, store: psycopg.Connection) -> None:
    """Also if the next attempt is refused for something else, such as a reason that is too long, or an ended session."""
    page = window("nour", f"{lab.data.companies['cedar']}/orders/{lab.data.orders['cedar.sent']}")
    refunds = "**/refunds"

    def lose_the_answer(route: Any) -> None:
        route.fetch()
        route.abort()

    page.route(refunds, lose_the_answer)
    page.fill("[data-test=refund-amount]", "10")
    page.fill("[data-test=refund-reason]", "Damaged")
    page.click("[data-test=refund]")
    assert said(page) == "network"
    page.unroute(refunds)

    page.fill("[data-test=refund-reason]", "x" * 201)
    page.click("[data-test=refund]")
    assert said(page) == "invalid_input"
    assert "Nothing was refunded" not in page.inner_text("[data-test=message]")
    assert page.locator("[data-test=refund-item]").count() == 1  # what has been recorded is in view

    lab.do("expire_session nour")
    page.fill("[data-test=refund-reason]", "Damaged")
    page.click("[data-test=refund]")
    assert said(page) == "not_signed_in"
    page.click(f"[data-test=sign-in-as][data-email='{lab.data.email('nour')}']")
    page.wait_for_selector("[data-test=company-name]")
    page.goto(f"{lab.base_url}/#/{lab.data.companies['cedar']}/orders/{lab.data.orders['cedar.sent']}")

    page.fill("[data-test=refund-amount]", "10")
    page.fill("[data-test=refund-reason]", "Damaged")
    page.click("[data-test=refund]")
    assert said(page) == "saved"
    assert store.execute("SELECT count(*), sum(amount_cents) FROM app.refunds").fetchone() == (1, 1000)


def test_the_amount_of_a_sent_order_cannot_be_typed_over(window: Any, lab: OrdersDesk) -> None:
    root = f"{lab.data.companies['cedar']}/orders"
    page = window("nour", f"{root}/{lab.data.orders['cedar.sent']}")
    assert page.locator("[data-test=amount]").get_attribute("readonly") is not None
    assert page.locator("[data-test=note]").get_attribute("readonly") is None
    page.goto(f"{lab.base_url}/#/{root}/{lab.data.orders['cedar.draft']}")
    page.wait_for_selector("[data-test=send]")
    assert page.locator("[data-test=amount]").get_attribute("readonly") is None
