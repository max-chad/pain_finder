import asyncio
import logging
import math
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from db import Database

logger = logging.getLogger(__name__)


class BudgetCapReachedError(RuntimeError):
    pass


class UsageAccountingError(Exception):
    """Raised when a guarded provider call cannot be priced or recorded."""


@dataclass
class BudgetStatus:
    daily_cap_usd: float
    spent_today_usd: float
    llm_paused: bool
    pause_reason: str | None
    resume_override_until: str | None


class _BudgetAdmissionLease:
    def __init__(self, lock: asyncio.Lock):
        self._lock = lock
        self._released = False

    async def __aenter__(self) -> "_BudgetAdmissionLease":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if not self._released:
            self._released = True
            self._lock.release()


class BudgetGuard:
    def __init__(self, db: Database, daily_cap_usd: float):
        self.db = db
        self.daily_cap_usd = max(0.0, daily_cap_usd)
        self._on_pause_callback: Callable[[str], Awaitable[None]] | None = None
        self._admission_lock = asyncio.Lock()
        self._pause_not_persisted = False

    def set_on_pause_callback(self, callback: Callable[[str], Awaitable[None]] | None) -> None:
        self._on_pause_callback = callback

    @staticmethod
    def _resume_override_active(raw_value: object, now: datetime) -> bool:
        if not raw_value:
            return False
        try:
            resume_until = datetime.fromisoformat(str(raw_value))
        except ValueError:
            logger.warning("Invalid resume_override_until value: %s", raw_value)
            return False
        if resume_until.tzinfo is None:
            resume_until = resume_until.replace(tzinfo=UTC)
        return now < resume_until

    async def _pause(self, reason: str) -> None:
        await self.db.pause_llm(reason=reason, pause_day=datetime.now(UTC).date())
        if self._on_pause_callback is not None:
            try:
                await self._on_pause_callback(reason)
            except Exception:
                logger.error("Could not notify the operator of a budget pause")

    async def get_status(self) -> BudgetStatus:
        flags = await self.db.get_runtime_flags()
        spent_today = await self.db.get_daily_spend_usd()
        paused = await self.db.is_llm_paused()
        return BudgetStatus(
            daily_cap_usd=self.daily_cap_usd,
            spent_today_usd=spent_today,
            llm_paused=paused or self._pause_not_persisted,
            pause_reason="usage_record_failed" if self._pause_not_persisted else flags.get("pause_reason"),
            resume_override_until=None if self._pause_not_persisted else flags.get("resume_override_until"),
        )

    async def ensure_can_spend(self, operation: str) -> None:
        if self._pause_not_persisted:
            raise UsageAccountingError("Usage could not be saved. Reconcile the ledger before resuming.")
        now = datetime.now(UTC)
        flags = await self.db.get_runtime_flags()
        if self._resume_override_active(flags.get("resume_override_until"), now):
            return

        if await self.db.is_llm_paused(now):
            raise BudgetCapReachedError("LLM operations are paused by runtime flag.")

        spent_today = await self.db.get_daily_spend_usd(now.date())
        if spent_today >= self.daily_cap_usd:
            reason = f"budget_cap_reached:{spent_today:.4f}/{self.daily_cap_usd:.4f}"
            await self._pause(reason)
            raise BudgetCapReachedError(
                f"Daily budget cap reached (${spent_today:.4f}/${self.daily_cap_usd:.4f}) during {operation}."
            )

    async def admit(self, operation: str) -> _BudgetAdmissionLease:
        await self._admission_lock.acquire()
        try:
            await self.ensure_can_spend(operation)
        except BaseException:
            self._admission_lock.release()
            raise
        return _BudgetAdmissionLease(self._admission_lock)

    async def record_usage(
        self,
        *,
        model: str,
        operation: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float | None,
        post_id: str | None = None,
        prompt_hash: str | None = None,
        fallback_reason: str | None = None,
        schema_version: str | None = None,
        provider: str | None = None,
        request_path: str | None = None,
        candidate_stage: str | None = None,
    ) -> None:
        try:
            if cost_usd is None:
                raise UsageAccountingError("The daily ledger requires a known or estimated cost.")
            await self.db.record_llm_usage(
                model=model,
                operation=operation,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                post_id=post_id,
                prompt_hash=prompt_hash,
                fallback_reason=fallback_reason,
                schema_version=schema_version,
                provider=provider,
                request_path=_ledger_endpoint(request_path),
                candidate_stage=candidate_stage,
            )
        except Exception:
            # A failed ledger and a failed pause can have the same cause (e.g. a full disk).
            try:
                await self._pause("usage_record_failed")
            except Exception:
                self._pause_not_persisted = True
                logger.error("Could not save pause. Further requests are blocked in this process.")
            raise

        status = await self.get_status()
        now = datetime.now(UTC)
        if (
            status.spent_today_usd >= self.daily_cap_usd
            and not status.llm_paused
            and not self._resume_override_active(status.resume_override_until, now)
        ):
            reason = f"budget_cap_reached:{status.spent_today_usd:.4f}/{self.daily_cap_usd:.4f}"
            await self._pause(reason)

    async def resume_until_next_utc_day(self) -> datetime:
        now = datetime.now(UTC)
        next_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        await self.db.set_resume_override_until(next_day)
        self._pause_not_persisted = False
        return next_day


async def admit_budget(guard: BudgetGuard | None, operation: str) -> Any:
    if guard is None:
        return nullcontext()
    try:
        if hasattr(type(guard), "admit"):
            return await guard.admit(operation)
        await guard.ensure_can_spend(operation)
        return nullcontext()
    except (BudgetCapReachedError, UsageAccountingError):
        raise
    except Exception as exc:
        raise UsageAccountingError(f"Unable to check the budget before {operation}.") from exc


def _ledger_endpoint(value: str | None) -> str | None:
    """Keep usage attribution without saving URL credentials or query values."""
    if not value:
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()


def model_rates(
    guard: BudgetGuard | None,
    pricing_map: dict[str, dict[str, float]] | None,
    *,
    model: str,
    provider: str,
    alias: str | None = None,
    embedding: bool = False,
) -> tuple[float, float] | None:
    if guard is None:
        return None
    entry = (pricing_map or {}).get(model)
    if entry is None and alias:
        entry = (pricing_map or {}).get(alias)
    if entry is None and provider == "openrouter" and model.endswith(":free"):
        return 0.0, 0.0
    required = ("prompt_per_1k",) if embedding else ("prompt_per_1k", "completion_per_1k")
    if not isinstance(entry, dict) or any(
        not isinstance(entry.get(key), (int, float))
        or isinstance(entry[key], bool)
        or not math.isfinite(entry[key])
        or entry[key] < 0
        for key in required
    ):
        raise UsageAccountingError(f"Configure {', '.join(required)} for {model} in LLM_MODEL_PRICING_JSON before making a request.")
    return entry["prompt_per_1k"], 0.0 if embedding else entry["completion_per_1k"]


def usage_token_count(value: Any) -> int:
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return 0
    try:
        count = int(value)
    except (OverflowError, TypeError, ValueError):
        return 0
    return count if 0 < count <= 2**63 - 1 else 0


async def record_provider_usage(
    guard: BudgetGuard,
    *,
    model: str,
    operation: str,
    rates: tuple[float, float] | None,
    prompt_tokens: Any,
    completion_tokens: Any,
    prompt_text: str,
    completion_text: str,
    fallback_reason: str | None = None,
    **lineage: Any,
) -> None:
    prompt_count = usage_token_count(prompt_tokens)
    completion_count = usage_token_count(completion_tokens)
    cost_usd = None
    if rates is not None:
        prompt_rate, completion_rate = rates
        if (prompt_rate and not prompt_count) or (completion_rate and not completion_count):
            # Approximate only missing paid counts. Keep any reported counts and mark the ledger.
            if prompt_rate and not prompt_count:
                prompt_count = max(1, (len(prompt_text) + 3) // 4)
            if completion_rate and not completion_count:
                completion_count = max(1, (len(completion_text) + 3) // 4)
            fallback_reason = f"{fallback_reason},estimated_usage" if fallback_reason else "estimated_usage"
            logger.warning("estimated_usage model=%s operation=%s post_id=%s", model, operation, lineage.get("post_id"))
        cost = (prompt_count * prompt_rate + completion_count * completion_rate) / 1000.0
        cost_usd = round(cost, 12) or cost

    try:
        await guard.record_usage(
            model=model,
            operation=operation,
            prompt_tokens=prompt_count,
            completion_tokens=completion_count,
            cost_usd=cost_usd,
            fallback_reason=fallback_reason,
            **lineage,
        )
    except Exception as exc:
        message = f"llm_usage_record_failed model={model} operation={operation} post_id={lineage.get('post_id')}"
        logger.warning(message)
        raise UsageAccountingError(message) from exc
