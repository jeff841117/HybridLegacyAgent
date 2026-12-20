"""Playwright worker for the 2014 web backoffice.

One browser + one logged-in context is reused across orders. Every attempt runs under a
hard ``Deadline``; every exception leaves a screenshot + DOM snapshot behind.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import quote, urlparse

from playwright.sync_api import Browser, BrowserContext, Error as PlaywrightError, Locator, Page, Playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .config import AgentConfig
from .errors import NonRetryableError, OperationTimeout, RetryableError, SyncError
from .models import OrderIn
from .observability import ArtifactStore, JsonLogger
from .resilience import Deadline

ERP_NO_PATTERN = re.compile(r"SO-\d{6}")

_SUBMIT_REGISTERED_JS = """() => {
  const p = document.querySelector('#divProcessing');
  const m = document.querySelector('#lblMsg');
  return (!!p && getComputedStyle(p).display !== 'none') || (!!m && /msg-(ok|err)/.test(m.className));
}"""


class Sel:
    """Every selector the agent relies on, in one place: when the legacy UI drifts, fix it here."""

    LOGIN_USER = 'input[name="txtUser"]'
    LOGIN_PWD = 'input[name="txtPwd"]'
    LOGIN_BTN = 'input[name="btnLogin"]'
    LOGIN_ERR = "#lblLoginMsg"
    GRID_COUNT = "#lblCount"
    GRID_ROWS = "#gvOrders tr.gvRow"
    FORM = "#frmOrder"
    ORDER_TYPE = 'select[name="ddlOrderType"]'
    SUBMIT = "#btnSubmit"
    PROCESSING = "#divProcessing"
    MSG_OK = "#lblMsg.msg-ok"
    MSG_ERR = "#lblMsg.msg-err"
    NOTICE = "#divNotice"
    NOTICE_OK = "#btnNoticeOk"


@dataclass(frozen=True)
class BrowserOutcome:
    erp_order_no: str
    found_existing: bool  # True = pre-flight found it, nothing was submitted in this attempt
    remote: Optional[dict] = None  # the ERP row seen by the pre-flight, for payload comparison


def _row_to_order(cells: list[str]) -> dict:
    """Map a #gvOrders row (ERP單號, 外部單號, 客戶, 料號, 數量, 單價, 類, 來源, 建立時間) to API-style keys."""
    return {
        "erp_order_no": cells[0],
        "external_id": cells[1],
        "customer_code": cells[2],
        "sku": cells[3],
        "quantity": cells[4],
        "unit_price": cells[5],
        "order_type": "wholesale" if cells[6] == "W" else "retail",
    }


class PlaywrightWorker:
    def __init__(self, config: AgentConfig, artifacts: ArtifactStore, logger: JsonLogger):
        self.config = config
        self.artifacts = artifacts
        self.log = logger
        self.base_url = config.erp_base_url.rstrip("/")
        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._current_order: str = "-"
        self.modals_dismissed = 0
        self.launches = 0

    # -- lifecycle ---------------------------------------------------------------
    def start(self) -> "PlaywrightWorker":
        if self._pw is None:
            self._pw = sync_playwright().start()
        if self._browser is None or not self._browser.is_connected():
            channel = self.config.browser_channel
            try:
                self._browser = self._pw.chromium.launch(
                    headless=self.config.headless, slow_mo=self.config.slow_mo_ms, channel=channel
                )
            except PlaywrightError as exc:
                hint = "" if channel else (
                    "; the bundled Chromium could not start - try an installed browser with "
                    "--browser-channel chrome (or msedge), or HLA_BROWSER_CHANNEL"
                )
                raise RetryableError(
                    f"browser launch failed ({channel or 'bundled chromium'}, headless={self.config.headless}): "
                    f"{_first_line(exc)}{hint}",
                    code="browser_launch_failed",
                ) from exc
            self._context = None
            self.launches += 1
            self.log.event("browser_launched", headless=self.config.headless, slow_mo_ms=self.config.slow_mo_ms,
                           channel=channel or "bundled", version=self._browser.version)
        if self._context is None:
            viewport = {"width": 1280, "height": 900}
            video = (
                {"record_video_dir": self.config.record_video_dir, "record_video_size": viewport}
                if self.config.record_video_dir
                else {}
            )
            self._context = self._browser.new_context(viewport=viewport, locale="zh-TW", **video)
            self._context.set_default_timeout(self.config.browser_step_timeout_s * 1000)
            self._page = None
        if self._page is None or self._page.is_closed():
            self._page = self._context.new_page()
            # The announcement modal can pop up at any moment and cover the submit button.
            # Playwright runs this handler whenever the modal blocks an action.
            self._page.add_locator_handler(self._page.locator(Sel.NOTICE), self._dismiss_notice)
        return self

    def close(self) -> None:
        for closer in (
            lambda: self._context and self._context.close(),
            lambda: self._browser and self._browser.close(),
            lambda: self._pw and self._pw.stop(),
        ):
            try:
                closer()
            except Exception:  # noqa: BLE001 - best-effort teardown
                pass
        self._pw = self._browser = self._context = self._page = None

    def __enter__(self) -> "PlaywrightWorker":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    def _dismiss_notice(self, notice: Locator) -> None:
        notice.locator(Sel.NOTICE_OK).click()
        self.modals_dismissed += 1
        self.log.event("modal_dismissed", order_id=self._current_order)

    # -- public operations ---------------------------------------------------------
    def find_order(self, external_id: str, deadline: Deadline) -> Optional[dict]:
        """Pre-flight via the order list (exact match). Returns the ERP row or None."""
        page = self.start()._page
        assert page is not None
        url = f"{self.base_url}/legacy/orders?txtQuery={quote(external_id, safe='')}&rdoMode=exact"
        self._goto(page, url, deadline)
        page.locator(Sel.GRID_COUNT).wait_for(state="attached", timeout=deadline.timeout_ms(self.config.browser_step_timeout_s))
        rows = page.locator(Sel.GRID_ROWS).evaluate_all(
            "rows => rows.map(r => Array.from(r.cells, c => c.textContent.trim()))"
        )
        # The search is server-side, but never trust it: compare the cell text exactly.
        matches = [_row_to_order(cells) for cells in rows if len(cells) >= 7 and cells[1] == external_id]
        if len(matches) > 1:
            self.log.event("erp_duplicate_detected", level="WARN", order_id=external_id,
                           erp_order_nos=[m["erp_order_no"] for m in matches])
        # The grid lists newest first; the oldest row is the original.
        return min(matches, key=lambda m: m["erp_order_no"]) if matches else None

    def sync_order(
        self, order: OrderIn, *, deadline: Deadline, on_submit: Callable[[], None]
    ) -> BrowserOutcome:
        """pre-flight -> open form -> fill & verify -> click submit once -> wait for confirmation."""
        key = order.external_order_id
        self._current_order = key
        submitted = False
        phase = "preflight"  # -> form -> submit -> confirm; decides what counts as a structural failure
        try:
            existing = self.find_order(key, deadline)
            if existing:
                return BrowserOutcome(existing["erp_order_no"], found_existing=True, remote=existing)

            phase = "form"
            page = self._page
            assert page is not None
            self._goto(page, f"{self.base_url}/legacy/orders/new", deadline)
            page.locator(Sel.FORM).wait_for(state="visible", timeout=self._step(deadline))
            self._fill_and_verify(page, order, deadline)

            phase = "submit"
            on_submit()  # from here on, a failure is ambiguous: the ERP may have committed
            submitted = True
            self._click_submit(page, deadline)
            phase = "confirm"
            return BrowserOutcome(self._await_confirmation(page, deadline), found_existing=False)
        except SyncError as exc:
            exc.ambiguous = exc.ambiguous or (submitted and isinstance(exc, RetryableError))
            exc.phase = phase
            exc.artifacts.extend(self.capture_failure(key, exc))
            raise
        except PlaywrightTimeoutError as exc:
            err = OperationTimeout(f"browser step timed out ({phase}): {_first_line(exc)}", code="browser_timeout",
                                   ambiguous=submitted, structural=_is_structural(phase, deadline))
            err.phase = phase
            err.artifacts.extend(self.capture_failure(key, err))
            raise err from exc
        except PlaywrightError as exc:
            err = RetryableError(f"browser error ({phase}): {_first_line(exc)}", code="browser_error",
                                 ambiguous=submitted, structural=_is_structural(phase, deadline))
            err.phase = phase
            err.artifacts.extend(self.capture_failure(key, err))
            raise err from exc
        finally:
            self._current_order = "-"

    # -- steps ------------------------------------------------------------------------
    def _step(self, deadline: Deadline, cap_s: Optional[float] = None) -> float:
        return deadline.timeout_ms(cap_s or self.config.browser_step_timeout_s)

    def _goto(self, page: Page, url: str, deadline: Deadline) -> None:
        page.goto(url, wait_until="domcontentloaded", timeout=self._step(deadline))
        if urlparse(page.url).path.startswith("/legacy/login"):
            self._login(page, deadline)
            if page.url != url:
                page.goto(url, wait_until="domcontentloaded", timeout=self._step(deadline))
            if urlparse(page.url).path.startswith("/legacy/login"):
                raise NonRetryableError("still on the login page after logging in", code="legacy_login_failed")

    def _login(self, page: Page, deadline: Deadline) -> None:
        self.log.event("legacy_login", order_id=self._current_order)
        page.locator(Sel.LOGIN_USER).fill(self.config.legacy_user, timeout=self._step(deadline))
        page.locator(Sel.LOGIN_PWD).fill(self.config.legacy_password, timeout=self._step(deadline))
        with page.expect_navigation(wait_until="domcontentloaded", timeout=self._step(deadline)):
            page.locator(Sel.LOGIN_BTN).click(timeout=self._step(deadline))
        if page.locator(Sel.LOGIN_ERR).count() > 0:
            raise NonRetryableError(
                f"legacy login rejected: {page.locator(Sel.LOGIN_ERR).inner_text()}", code="legacy_login_failed"
            )

    def _fill_and_verify(self, page: Page, order: OrderIn, deadline: Deadline) -> None:
        values = order.to_web_form()
        for name, value in values.items():
            if name == "ddlOrderType":
                page.locator(Sel.ORDER_TYPE).select_option(value=value, timeout=self._step(deadline))
            else:
                page.locator(f'input[name="{name}"]').fill(value, timeout=self._step(deadline))
        # Legacy inputs have maxlength limits that silently truncate. Read every value back:
        # submitting "C0000" instead of "C00001" would be a wrong order, not a retryable glitch.
        for name, value in values.items():
            tag = "select" if name == "ddlOrderType" else "input"
            actual = page.locator(f'{tag}[name="{name}"]').input_value(timeout=self._step(deadline))
            if actual != value:
                raise NonRetryableError(
                    f"form field {name} holds {actual!r} instead of {value!r} (legacy UI truncated it)",
                    code="form_value_mismatch",
                )

    def _click_submit(self, page: Page, deadline: Deadline) -> None:
        """Click exactly once, then prove the click registered (the page shows its processing
        mask synchronously in the click handler). If a modal swallowed the click, nothing was
        sent, so clicking again is safe.

        The modal is left to the locator handler on purpose. Dismissing it here as well races
        the handler: the handler closes it first, then our own click waits for the now-hidden
        "我知道了" button until the step times out (seen as a 12s flake in the E2E run)."""
        for click_no in range(1, 4):
            page.locator(Sel.SUBMIT).click(timeout=self._step(deadline))
            try:
                # True from the moment submitOrder() runs: the processing mask is shown
                # synchronously, and is only hidden in the same callback that sets the result class.
                page.wait_for_function(_SUBMIT_REGISTERED_JS, timeout=self._step(deadline, 2.0))
                return
            except PlaywrightTimeoutError:
                self.log.event("submit_click_lost", level="WARN", order_id=self._current_order, click_no=click_no)
        # The button is there but clicking it does nothing: the page no longer behaves as we expect.
        raise RetryableError("submit click never registered", code="submit_not_registered", structural=True)

    def _await_confirmation(self, page: Page, deadline: Deadline) -> str:
        result = page.locator(f"{Sel.MSG_OK}, {Sel.MSG_ERR}").first
        result.wait_for(state="visible", timeout=self._step(deadline, self.config.confirm_timeout_s))
        text = result.inner_text()
        if "msg-err" in (result.get_attribute("class") or ""):
            raise NonRetryableError(f"legacy form rejected the order: {text}", code="web_validation_error")
        match = ERP_NO_PATTERN.search(text)
        if not match:
            raise RetryableError(f"confirmation without an ERP number: {text!r}", code="confirmation_unparsable", ambiguous=True)
        return match.group(0)

    # -- evidence ---------------------------------------------------------------------
    def capture_failure(self, order_id: str, error: BaseException) -> list[str]:
        """Screenshot first (it has a timeout), then the DOM. Never raises."""
        page = self._page
        if page is None or page.is_closed():
            self.log.event("artifact_capture_failed", level="WARN", order_id=order_id, reason="no open page")
            return []
        base = self.artifacts.base_path(self.log.run_id, order_id)
        saved: list[str] = []
        png, html_path = base.with_suffix(".png"), base.with_suffix(".html")
        try:
            page.screenshot(path=str(png), full_page=True, timeout=self.config.artifact_timeout_s * 1000)
            saved.append(str(png))
        except Exception as exc:  # noqa: BLE001 - evidence capture must not mask the real error
            self.log.event("artifact_capture_failed", level="WARN", order_id=order_id, kind="png", reason=_first_line(exc))
        try:
            header = (
                f"<!-- hla-artifact run_id={self.log.run_id} order_id={html.escape(order_id)} "
                f"url={html.escape(page.url)} error={html.escape(_first_line(error))} -->\n"
            )
            html_path.write_text(header + page.content(), encoding="utf-8")
            saved.append(str(html_path))
        except Exception as exc:  # noqa: BLE001
            self.log.event("artifact_capture_failed", level="WARN", order_id=order_id, kind="html", reason=_first_line(exc))
        if saved:
            self.log.event("artifact_captured", order_id=order_id, paths=saved, error_code=getattr(error, "code", None))
        return saved


# A step whose timeout was cut short by the attempt's deadline says nothing about the page.
_DEADLINE_SLACK_S = 0.5


def _is_structural(phase: str, deadline: Deadline) -> bool:
    """Structural = the page did not look or behave as expected before the order was sent:
    an element never appeared, a click found nothing, the page did not load. Not structural:
    waiting for the result after a registered submit (the backend froze, not the page), and a
    step that only failed because the attempt's time budget ran out."""
    return phase != "confirm" and deadline.remaining() > _DEADLINE_SLACK_S


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return text.splitlines()[0][:300] if text else type(exc).__name__
