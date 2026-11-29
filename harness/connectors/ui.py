"""Browser connector: the same four methods, driven through a real browser.

This is the connector that justifies the abstraction. It fills HTML forms in
Chromium and scrapes list pages, and the runtime cannot tell the difference --
the identical task suite produces the identical final ERP state through either
path, which is what `tests/test_parity.py` asserts.

The interesting problem is idempotency. A browser cannot set a header, so there
is nowhere to put an `Idempotency-Key`. The answer here is the answer real ERP
work uses: put it in a reference field on the document. SAP has document
reference fields, NetSuite has `externalId`, and both are queryable. So:

* ``apply`` types the idempotency key into the form's reference field, and the
  ERP dedupes on it exactly as it does for the REST path
* before filling anything, ``apply`` asks whether that reference has already
  been used -- because the honest UI answer to "did my last click land?" is to
  go and look, not to assume

That second step is not decoration. Through a UI you routinely cannot tell
whether a submit succeeded (the browser died, the page timed out), so a connector
that cannot answer "have I already done this?" makes resume unsafe no matter how
careful the runtime is.

The form contract is discovered from ``/describe``, not hardcoded, so adding a
field to a screen does not mean editing this file.
"""

from __future__ import annotations

from typing import Any

import httpx

from .base import OperationError, TransientError

SUBMIT_TIMEOUT_MS = 15_000


class UiConnector:
    name = "ui"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8099",
        *,
        headless: bool = True,
        slow_mo_ms: int = 0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._headless = headless
        self._slow_mo_ms = slow_mo_ms
        self._playwright = None
        self._browser = None
        self._page = None
        # Reads go over HTTP. Scraping a list page to grade a task would mean
        # grading against the UI's formatting rather than the ERP's state, and
        # the value under test is the state. read_via_ui() exists for the cases
        # where the screen itself is the thing being checked.
        self._http = httpx.Client(base_url=self.base_url, timeout=10.0)
        self._forms: dict[str, Any] = {}
        self._ref_field = "external_ref"

    # ------------------------------------------------------------- lifecycle

    def _ensure_browser(self) -> Any:
        if self._page is not None:
            return self._page
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - dependency is optional
            raise TransientError(
                "the UI connector needs playwright: "
                "python -m pip install playwright && python -m playwright install chromium"
            ) from exc

        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(
            headless=self._headless, slow_mo=self._slow_mo_ms
        )
        self._page = self._browser.new_page()
        self._page.set_default_timeout(SUBMIT_TIMEOUT_MS)
        return self._page

    def close(self) -> None:
        for closer in (
            getattr(self._browser, "close", None),
            getattr(self._playwright, "stop", None),
        ):
            if closer is not None:
                try:
                    closer()
                except Exception:  # noqa: BLE001 - teardown must not mask failures
                    pass
        self._browser = self._playwright = self._page = None
        self._http.close()

    def __enter__(self) -> UiConnector:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------- discovery

    def describe(self) -> dict[str, Any]:
        described = self._get("/describe")
        self._forms = described.get("ui_forms", {})
        self._ref_field = described.get("ui_reference_field", self._ref_field)
        return described

    def _form_spec(self, op: str) -> dict[str, Any]:
        if not self._forms:
            self.describe()
        spec = self._forms.get(op)
        if spec is None:
            raise OperationError(f"the UI has no form for {op!r}")
        return spec

    # ----------------------------------------------------------------- reads

    def read(self, table: str, entity_id: str | None = None) -> Any:
        if entity_id is None:
            return self._get(f"/entities/{table}")["rows"]
        return self._get(f"/entities/{table}/{entity_id}")

    def audit(self) -> list[dict[str, Any]]:
        return self._get("/audit")["entries"]

    def read_via_ui(self, table: str) -> list[dict[str, str]]:
        """Scrape a list screen. Values come back as the strings it displays."""
        page = self._ensure_browser()
        page.goto(f"{self.base_url}/ui/{table}", wait_until="domcontentloaded")
        if page.locator("#empty").count():
            return []
        rows = []
        for row in page.locator(f"#rows-{table} tr").all()[1:]:  # skip the header
            cells = row.locator("td").all()
            rows.append(
                {
                    (td.get_attribute("data-field") or ""): (td.inner_text() or "").strip()
                    for td in cells
                }
            )
        return rows

    def reset(self) -> None:
        self._http.post("/_reset").raise_for_status()

    # ---------------------------------------------------------------- writes

    def apply(self, op: str, args: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        spec = self._form_spec(op)
        page = self._ensure_browser()

        # Has this reference already been used? Through a UI this is the only
        # honest way to answer "did my last submit land?".
        existing = self._find_by_reference(idempotency_key)
        if existing is not None:
            return {"result": existing, "replayed": True, "status": 200}

        page.goto(f"{self.base_url}/ui/forms/{op}", wait_until="domcontentloaded")
        self._fill(page, spec, args)
        page.fill(f"input[name='{self._ref_field}']", idempotency_key)

        with page.expect_navigation(wait_until="domcontentloaded"):
            page.click(f"#submit-{op}")

        # The form re-renders with an error paragraph instead of redirecting
        # when the ERP rejects the change, so a failure is visible on-screen.
        error = page.locator("p.err")
        for index in range(error.count()):
            text = (error.nth(index).inner_text() or "").strip()
            if text and "cannot be undone" not in text:
                raise OperationError(f"{op} rejected on screen: {text}")

        written = self._find_by_reference(idempotency_key)
        if written is None:
            raise TransientError(
                f"{op} submitted but no record carries reference {idempotency_key!r}"
            )
        return {"result": written, "replayed": False, "status": 200}

    def _fill(self, page: Any, spec: dict[str, Any], args: dict[str, Any]) -> None:
        for field in spec["fields"]:
            name, kind = field["name"], field["kind"]

            if kind == "grid":
                for index, line in enumerate(args.get(name, [])):
                    if index >= field["rows"]:
                        raise OperationError(
                            f"the {name} grid holds {field['rows']} rows, "
                            f"and this task needs {len(args[name])}"
                        )
                    for column in field["columns"]:
                        page.fill(
                            f"input[name='{name}_{column}_{index}']",
                            str(line[column]),
                        )
                continue

            if name not in args:
                continue  # a field left blank is a field left alone
            value = args[name]

            if kind == "bool":
                box = page.locator(f"input[name='{name}']")
                if bool(value) != box.is_checked():
                    box.click()
                continue

            if kind == "select":
                # Booleans reach a tri-state select as the strings it offers.
                if isinstance(value, bool):
                    value = "true" if value else "false"
                page.select_option(f"select[name='{name}']", str(value))
                continue

            page.fill(f"input[name='{name}']", self._as_text(value))

    @staticmethod
    def _as_text(value: Any) -> str:
        """Render a number the way a person types it: 1000, not 1000.0."""
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)

    def _find_by_reference(self, reference: str) -> dict[str, Any] | None:
        """Ask the ERP whether this reference was already applied.

        Against a real system this is a query on the document reference field.
        Here the ERP exposes its replay cache, which is the same question asked
        in one call instead of one per table.
        """
        response = self._http.get(f"/references/{reference}")
        if response.status_code == 404:
            return None
        if response.status_code >= 500:
            raise TransientError(f"reference lookup failed: HTTP {response.status_code}")
        return response.json()

    # -------------------------------------------------------------- plumbing

    def _get(self, path: str) -> Any:
        try:
            response = self._http.get(path)
        except httpx.HTTPError as exc:
            raise TransientError(f"GET {path}: {exc}") from exc
        if response.status_code >= 500:
            raise TransientError(f"GET {path}: HTTP {response.status_code}")
        if response.status_code >= 400:
            raise OperationError(f"GET {path}: HTTP {response.status_code}")
        return response.json()
