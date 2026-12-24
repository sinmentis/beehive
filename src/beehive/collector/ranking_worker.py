"""Process claimed rule jobs using the ordinary ranking prompts and models, never collection."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone

from beehive.ai.model_selection import DEFAULT_MODEL
from beehive.ai.ranker import rank_channel, rank_monitor_channel
from beehive.ai.response_parser import RankedItem, ResponseParseError
from beehive.channels.definitions import get_definition, require_channel_kind
from beehive.collector.ranking_candidates import (
    RANKING_ATTEMPTS,
    RANKING_CHUNK_SIZE,
    build_ranking_candidates,
    control_candidate,
    load_ranking_votes,
)
from beehive.db.channels import get_channel
from beehive.db.ranking_requests import (
    RankingClaim,
    complete_ranking_batch,
    fail_ranking_request,
    get_ranking_request,
    prepare_ranking_batch,
    ranking_claim_is_live,
    requeue_ranking_request,
)
from beehive.domain.channels import RankingMode
from beehive.localization import Localizer

# Bound worker occupancy, not the request's snapshot: subsequent claims resume the remaining rows.
APPLY_BATCHES_PER_CLAIM = 1


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _batch_results(ranked: list[RankedItem], items: list[dict]) -> list[dict]:
    expected = {str(item["id"]) for item in items}
    if len(ranked) != len(expected) or {item.item_key for item in ranked} != expected:
        raise ResponseParseError("Ranking must return exactly one result per candidate")
    if any(not 0 <= item.score <= 100 for item in ranked):
        raise ResponseParseError("Ranking scores must be between 0 and 100")
    return [
        {"item_id": int(item.item_key), "score": item.score,
         "summary": item.summary, "rationale": item.rationale}
        for item in ranked
    ]


async def process_claimed_ranking_request(
    conn: sqlite3.Connection,
    claim: RankingClaim,
    *,
    localizer: Localizer,
    model: str = DEFAULT_MODEL,
    clock: Callable[[], datetime] = _utc_now,
    max_batches: int | None = None,
) -> None:
    """Process a claim, yielding unfinished applies after max_batches when supplied by the worker."""
    if max_batches is not None and max_batches < 1:
        raise ValueError("max_batches must be positive")
    request = get_ranking_request(conn, claim.request_id)
    channel = get_channel(conn, claim.channel_id)
    if request is None or channel is None:
        return
    editorial = (
        get_definition(require_channel_kind(channel["kind"])).ranking_mode is RankingMode.EDITORIAL
    )
    votes = load_ranking_votes(conn, claim.channel_id, editorial=editorial)

    async def rank_candidates(candidates: list) -> list[RankedItem]:
        if editorial:
            return await rank_channel(
                profile=request["requested_profile"], votes=votes, candidates=candidates,
                language=localizer.language, model=model,
            )
        return await rank_monitor_channel(
            profile=request["requested_profile"], candidates=candidates,
            language=localizer.language, model=model,
        )

    async def rank(items: list[dict]) -> list[dict]:
        candidates = build_ranking_candidates(items, editorial=editorial)
        return _batch_results(await rank_candidates(candidates), items)

    async def require_working_model(error: Exception) -> None:
        try:
            await rank_candidates([control_candidate(editorial=editorial)])
        except Exception:
            raise error from None

    async def rank_batch(batch: list[dict]) -> tuple[list[dict], list[int]] | None:
        """The batch's results and the ids of the items the AI could not rank, or None once the
        claim is lost. Failures are told apart as in ordinary collection (run_cycle.py::
        _rank_backlog): when the model is not answering at all the error is raised, otherwise the
        batch is ranked one by one and only the items that fail alone are left out."""
        error: Exception | None = None
        for _attempt in range(RANKING_ATTEMPTS):
            if not ranking_claim_is_live(conn, claim):
                return None
            try:
                return await rank(batch), []
            except Exception as exc:
                error = exc
        assert error is not None
        await require_working_model(error)
        results: list[dict] = []
        unrankable_ids: list[int] = []
        for item in batch:
            if not ranking_claim_is_live(conn, claim):
                return None
            try:
                results += await rank([item])
            except Exception as exc:
                await require_working_model(exc)
                print(f"[ranking] could not rank item {item['id']} alone: {exc}", flush=True)
                unrankable_ids.append(item["id"])
        if not results:
            progress = get_ranking_request(conn, claim.request_id)
            handled = progress["processed_count"] + progress["skipped_count"] if progress else 0
            is_last = handled + len(batch) >= request["total_count"]
            if progress and not progress["processed_count"] and (len(batch) > 1 or is_last):
                # Nothing could be ranked so far: "completed" would hide that, and asking on, item
                # by item, would cost a call or two for each.
                raise error
        return results, unrankable_ids

    batches = 0
    try:
        while True:
            if request["mode"] == "apply" and max_batches is not None and batches >= max_batches:
                requeue_ranking_request(conn, claim, clock(), failed=False)
                return
            batch = prepare_ranking_batch(conn, claim, clock(), limit=RANKING_CHUNK_SIZE)
            if batch is None:
                return
            batches += 1
            if not batch:
                continue
            outcome = await rank_batch(batch)
            if outcome is None:
                return
            results, unrankable_ids = outcome
            if not complete_ranking_batch(
                conn, claim, results, clock(), unrankable_ids=unrankable_ids,
            ):
                return
    except Exception as exc:
        fail_ranking_request(
            conn, claim, clock(), error_code="ranking_failed",
            error=f"{type(exc).__name__}: {exc}"[:1000],
        )
        raise
