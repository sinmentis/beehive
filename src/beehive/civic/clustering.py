"""Turning normalized source documents into Candidate-shaped clusters, deterministically.

Several sources report the same development on the same morning -- a Beehive release, the
Parliament record behind it and two mastheads writing it up -- and each arrives as its own
`CivicDocument`. Publishing four statements about one event would be wrong, so the documents are
grouped first and each group becomes exactly one Candidate.

Similar words are not enough for that. "Crimes Amendment Bill passes first reading" and "...
passes third reading" share nearly all of theirs, and merging them would lose one for good,
because every document of a cluster is consumed with it. So documents whose titles contradict
each other, or that belong to different parties, never share a cluster
(`_different_developments`). A title that only says more or less than another is no contradiction:
publication-time novelty checks recognize few kinds of event, so most stories split here would be
published twice.

Three properties are what make this safe to run twice:

* **Order independence.** The input is canonically ordered before any grouping happens, so the
  same set of documents produces the same clusters however the connectors happened to return
  them. `beehive.title_similarity.group_by_title_similarity` is greedy and first-seen ordered by
  design (the Research Module depends on that), so leaving the caller's order in place would make
  the clustering depend on connector scheduling -- a resumed Run could then cluster differently
  and create a second Candidate for a development it had already recorded.
* **Stable cluster identity.** A cluster's key is its lowest `dedupe_key`, which is a source's own
  stable identifier namespaced by source -- never a hash of mutable text. An edited headline
  therefore does not re-key the cluster, and the key is the same whichever document the connectors
  delivered first.
* **A bounded, explicit overflow.** Plan 7.4 caps a Run at 25 clusters. Beyond that the extra
  clusters are *reported*, not dropped quietly: `CivicClusteringResult.deferred_clusters` carries
  them so the caller records a real deferral rather than a Run that silently published less than
  it found.

Pure: no clock, no database, no network. Documents are never mutated or retained.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterable, Sequence

from beehive.civic.documents import CivicDocument
from beehive.civic.generation import numeric_tokens
from beehive.title_similarity import (DEFAULT_SIMILARITY_THRESHOLD, group_by_title_similarity,
                                      tokenize_title)

# Plan 7.4: candidate clusters per run.
MAX_CLUSTERS_PER_RUN = 25

def _one_meaning(*words: str) -> dict[str, frozenset[str]]:
    return {word: frozenset({word}) for word in words}


def _regions(**cities_by_region: tuple[str, ...]) -> dict[str, frozenset[str]]:
    """A city means itself. A region also means each of its cities, so "Otago" and "Dunedin" can
    be one story while "Queenstown" and "Dunedin" cannot."""
    return {
        **_one_meaning(*(city for cities in cities_by_region.values() for city in cities)),
        **{region: frozenset({region, *cities}) for region, cities in cities_by_region.items()},
    }


_FOR, _AGAINST = frozenset({"for"}), frozenset({"against"})

# Title words that tell two otherwise identical headlines apart, each mapped to what it says.
# Two titles differ on a group only when both use it and share no meaning, so a headline that
# simply leaves the word out still joins its story. "May" is left out because it is also a verb;
# any other month beside it is enough. The numbers in "first reading" and "third reading" are
# compared as numbers; "final" is here because it means the third one.
_TELLING_WORDS: tuple[dict[str, frozenset[str]], ...] = (
    {word: frozenset({stage}) for stage, words in {
        "introduce": ("introduced", "introduces"),
        "pass": ("passed", "passes"),
        "withdraw": ("withdrawn", "withdraws"),
        "repeal": ("repeal", "repealed", "repeals"),
    }.items() for word in words},
    {"first": frozenset({"1"}), "second": frozenset({"2"}),
     "third": frozenset({"3"}), "final": frozenset({"3"})},
    {"support": _FOR, "supports": _FOR, "supported": _FOR, "backs": _FOR, "backed": _FOR,
     "oppose": _AGAINST, "opposes": _AGAINST, "opposed": _AGAINST, "rejects": _AGAINST,
     "rejected": _AGAINST},
    _one_meaning(
        "january", "february", "march", "april", "june", "july", "august", "september",
        "october", "november", "december"),
    _regions(
        northland=("whangarei",), auckland=(), waikato=("hamilton",),
        gisborne=(), taranaki=(), manawatu=(), wellington=(), nelson=(), marlborough=(),
        canterbury=("christchurch", "timaru"), otago=("dunedin", "queenstown"),
        southland=("invercargill",))
    | _one_meaning("tauranga", "rotorua", "napier", "hastings", "whanganui"),
)

# The party's name is not a number, and beside "first reading" it would hide one.
_NZ_FIRST = re.compile(r"\b(?:NZ|New Zealand) First\b", re.IGNORECASE)
_BILL_NUMBER = re.compile(r"\bNo\.? ?(\d+)\b", re.IGNORECASE)


@dataclass(frozen=True)
class CivicDocumentCluster:
    """One development, as reported by one or more source documents.

    `documents` are in canonical order, so `title` and `effective_at` never depend on which
    connector answered first."""

    cluster_key: str
    documents: tuple[CivicDocument, ...]

    def __post_init__(self) -> None:
        if not self.documents:
            raise ValueError("a Civic document cluster needs at least one document")
        if not self.cluster_key.strip():
            raise ValueError("a Civic document cluster needs a cluster_key")

    @property
    def title(self) -> str:
        """The strongest-tier, earliest document's title: an official record's own wording is
        preferred over a masthead's headline for the same development."""
        return self._lead.title

    @property
    def publisher(self) -> str:
        return self._lead.publisher

    @property
    def effective_at(self) -> datetime:
        """The earliest moment any source placed this development."""
        return min(document.effective_at for document in self.documents)

    @property
    def item_keys(self) -> tuple[str, ...]:
        return tuple(document.dedupe_key for document in self.documents)

    @property
    def canonical_urls(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for document in self.documents:
            seen.setdefault(document.canonical_url, None)
        return tuple(seen)

    @property
    def _lead(self) -> CivicDocument:
        return min(
            self.documents,
            key=lambda document: (
                document.tier.rank, document.effective_at, document.dedupe_key))


@dataclass(frozen=True)
class CivicClusteringResult:
    """The clusters this Run may work on, and the ones its cap held back."""

    clusters: tuple[CivicDocumentCluster, ...]
    deferred_clusters: tuple[CivicDocumentCluster, ...] = ()
    skipped_item_keys: tuple[str, ...] = ()

    @property
    def is_truncated(self) -> bool:
        return bool(self.deferred_clusters)

    @property
    def document_count(self) -> int:
        return sum(len(cluster.documents) for cluster in self.clusters)


def _canonical_order(documents: Iterable[CivicDocument]) -> tuple[CivicDocument, ...]:
    """(effective_at, dedupe_key). dedupe_key is unique per Watch, so this is a total order and
    two runs over the same set always see the documents in the same sequence."""
    ordered = sorted(documents, key=lambda document: (document.effective_at,
                                                      document.dedupe_key))
    seen: set[str] = set()
    for document in ordered:
        if document.dedupe_key in seen:
            raise ValueError(f"duplicate Civic document: {document.dedupe_key}")
        seen.add(document.dedupe_key)
    return tuple(ordered)


def _stated_numbers(title: str) -> tuple[set[float], set[float]]:
    """The years and the other numbers in a title. They are kept apart because "Election 2026:"
    in front of one headline says nothing about the "three GP visits" in another. The range is
    narrow so that "2,000 homes" is not taken for a year."""
    numbers = {float(token) for token in numeric_tokens(title, include_english_words=True)}
    years = {number for number in numbers if number.is_integer() and 2010 <= number <= 2060}
    return years, numbers - years


def _different_developments(
    left: CivicDocument,
    right: CivicDocument,
    party_of: Callable[[CivicDocument], str | None],
) -> bool:
    """Whether two similar titles still report two things: they belong to two parties, name two
    bills ("(No 2)"), contradict each other's numbers and ordinals ("first reading", "3.25%"), or
    use opposite words from `_TELLING_WORDS`.

    Numbers contradict only when each title states one that the other does not. Outlets add and
    drop figures freely, so one title that merely says more is still the same story."""
    if len({party_of(left), party_of(right)} - {None}) > 1:
        return True
    left_title, right_title = (
        _NZ_FIRST.sub(" ", document.title) for document in (left, right))
    if set(_BILL_NUMBER.findall(left_title)) != set(_BILL_NUMBER.findall(right_title)):
        return True
    if any(
            said_left - said_right and said_right - said_left
            for said_left, said_right in zip(
                _stated_numbers(left_title), _stated_numbers(right_title))):
        return True
    left_words, right_words = tokenize_title(left_title), tokenize_title(right_title)
    for meanings in _TELLING_WORDS:
        said_left, said_right = (
            frozenset().union(*(meanings[word] for word in words if word in meanings))
            for words in (left_words, right_words))
        if said_left and said_right and said_left.isdisjoint(said_right):
            return True
    return False


def _split_developments(
    documents: Sequence[CivicDocument],
    party_of: Callable[[CivicDocument], str | None],
) -> list[list[CivicDocument]]:
    """One similar-title group, divided so that no part holds two different developments."""
    parts: list[list[CivicDocument]] = []
    for document in documents:
        for part in parts:
            if not any(_different_developments(document, member, party_of) for member in part):
                part.append(document)
                break
        else:
            parts.append([document])
    return parts


def cluster_civic_documents(
    documents: Iterable[CivicDocument],
    *,
    consumed_item_keys: Iterable[str] = (),
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    max_clusters: int = MAX_CLUSTERS_PER_RUN,
    party_of: Callable[[CivicDocument], str | None] = lambda document: None,
) -> CivicClusteringResult:
    """Group documents into one cluster per development, newest development first.

    `consumed_item_keys` are items a previous Run already turned into a Candidate; they are
    removed before grouping rather than after, so a story whose first article was published
    yesterday clusters on today's coverage alone instead of silently re-opening yesterday's
    Candidate. `party_of` names the one party a document belongs to, or None; documents of two
    parties are never one development. Raises ValueError on a duplicate document rather than deduplicating it quietly:
    the same item arriving twice in one Run means a connector is repeating itself, which is a
    fault, not an input to absorb."""
    if max_clusters < 1:
        raise ValueError("max_clusters must be at least 1")
    consumed = frozenset(consumed_item_keys)
    ordered = _canonical_order(documents)
    skipped = tuple(
        document.dedupe_key for document in ordered if document.dedupe_key in consumed)
    remaining = tuple(
        document for document in ordered if document.dedupe_key not in consumed)

    by_key = {document.dedupe_key: document for document in remaining}

    def similar(group: Iterable[CivicDocument]) -> list[list[str]]:
        return group_by_title_similarity(
            ((document.dedupe_key, document.title) for document in group),
            similarity_threshold=similarity_threshold,
            min_group_size=1)

    # A part is grouped again on its own: its members may have been similar only through a
    # document that has just been split off.
    groups = [
        keys
        for group in similar(remaining)
        for part in _split_developments([by_key[key] for key in group], party_of)
        for keys in similar(part)]

    clusters = tuple(
        CivicDocumentCluster(
            cluster_key=min(keys),
            documents=tuple(
                sorted(
                    (by_key[key] for key in keys),
                    key=lambda document: (document.effective_at, document.dedupe_key))))
        for keys in groups)
    ranked = _rank(clusters)
    return CivicClusteringResult(
        clusters=ranked[:max_clusters],
        deferred_clusters=ranked[max_clusters:],
        skipped_item_keys=skipped)


def _rank(clusters: Sequence[CivicDocumentCluster]) -> tuple[CivicDocumentCluster, ...]:
    """Most recent development first, then strongest source, then cluster key.

    The cap has to cut somewhere, and cutting the oldest material is the only order under which
    the Candidates a Run drops are the ones a later Run is most likely to have another chance
    at."""
    return tuple(
        sorted(
            clusters,
            key=lambda cluster: (
                -cluster.effective_at.timestamp(),
                min(document.tier.rank for document in cluster.documents),
                cluster.cluster_key)))


__all__ = [
    "MAX_CLUSTERS_PER_RUN",
    "CivicClusteringResult",
    "CivicDocumentCluster",
    "cluster_civic_documents",
]
