"""The withdrawal of a permission as two people see it, each in a browser window of their own."""

from __future__ import annotations

import base64
import os
from typing import TYPE_CHECKING, Any

from .lab import LabError, OrdersDesk
from .record import Case, Shot

if TYPE_CHECKING:
    from .runner import Runner

# A browser that is there already is as good as one that has to be downloaded first.
CHOICES: tuple[dict[str, Any], ...] = ({"channel": "chrome"}, {"channel": "msedge"}, {})


def check_installed() -> None:
    """Before the review starts, not after it."""
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        raise LabError(
            "--browser needs one more package: pip install playwright\n"
            "With uvx it goes into the same line: uvx --with playwright --from ... access-review run --browser"
        ) from None


def launch(chromium: Any) -> Any:
    path = os.environ.get("ACCESS_REVIEW_BROWSER")
    for choice in ({"executable_path": path},) if path else CHOICES:
        try:
            return chromium.launch(**choice)
        except Exception:  # noqa: S112 - the next one may be there
            continue
    raise LabError("No Chrome or Edge was found. Install one, run: playwright install chromium, or name yours in the variable ACCESS_REVIEW_BROWSER")


def withdraw_in_two_windows(lab: OrdersDesk, runner: Runner) -> tuple[Case, list[Shot]]:
    from playwright.sync_api import Error, sync_playwright

    case = Case(id="screen", kind="screen")
    shots: list[Shot] = []
    with sync_playwright() as playwright:
        browser = launch(playwright.chromium)
        try:
            _play(lab, runner, browser, case.screen, shots)
        except Error as problem:
            # What was not seen is missing from the case, and the judge will say so.
            case.observed = str(problem).splitlines()[0]
        finally:
            browser.close()
    return case, shots


def _play(lab: OrdersDesk, runner: Runner, browser: Any, seen: dict[str, str], shots: list[Shot]) -> None:
    cedar, palm = (str(lab.data.companies[name]) for name in ("cedar", "palm"))
    nour = _window(lab, browser, "nour")
    layla = _window(lab, browser, "layla")
    before = runner.picture()

    nour.goto(f"{lab.base_url}/#/{cedar}/orders/{lab.data.orders['cedar.sent']}")
    nour.locator("[data-test=note]").fill("Deliver on Sunday")
    seen["opened"] = _button(nour)
    _photograph(nour, "opened", shots)

    layla.goto(f"{lab.base_url}/#/{cedar}/members")
    row = layla.locator(f"[data-test=member][data-id='{lab.data.people['nour']}']")
    row.locator("[data-test=role]").select_option("staff")
    row.locator("[data-test=member-save]").click()
    seen["withdrawn"] = _message(layla)

    seen["not_reloaded"] = _button(nour)
    nour.locator("[data-test=save]").click()
    seen["pressed"] = _message(nour)
    _photograph(nour, "pressed", shots)
    after = runner.picture()
    if before is not None and after is not None:
        seen["stored"] = "unchanged" if before["orders"] == after["orders"] else "changed"
    seen["offered"] = _button(nour)

    nour.goto(f"{lab.base_url}/#/{palm}/orders/{lab.data.orders['palm.draft']}")
    nour.locator(f"[data-test=company][data-id='{palm}'][aria-pressed=true]").wait_for()
    nour.locator("[data-test=note]").fill("Two boxes, not three")
    nour.locator("[data-test=save]").click()
    seen["other_company"] = _message(nour)
    _photograph(nour, "other_company", shots)


def _window(lab: OrdersDesk, browser: Any, name: str) -> Any:
    context = browser.new_context(viewport={"width": 760, "height": 800}, device_scale_factor=1.5, color_scheme="light", locale="en-GB")
    page = context.new_page()
    page.set_default_timeout(15_000)
    page.goto(lab.base_url)
    page.locator(f"[data-test=sign-in-as][data-email='{lab.data.email(name)}']").click()
    page.locator("[data-test=company-name]").wait_for()
    return page


def _button(page: Any) -> str:
    return "save button" if page.locator("[data-test=save]").count() else "gone"


def _message(page: Any) -> str:
    message = page.locator("[data-test=message]:not([data-code=''])")
    message.wait_for()
    page.wait_for_load_state("networkidle")
    return str(message.get_attribute("data-code"))


def _photograph(page: Any, step: str, shots: list[Shot]) -> None:
    """The page follows a change of language without asking the server again, so both pictures show the same moment."""
    for language in ("ar", "en"):
        page.locator(f"[data-test=lang-{language}]").click()
        page.evaluate("document.activeElement?.blur(); scrollTo(0, 0)")
        page.evaluate("document.fonts.ready")
        shots.append(Shot(step=step, language=language, png=base64.b64encode(page.screenshot()).decode()))
