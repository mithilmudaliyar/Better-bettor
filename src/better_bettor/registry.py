"""Sport / league / market registry (Section 5).

Loaded from config, never hardcoded, so adding a sport is a config edit plus one
connector rather than a change to core logic.

Two rules are enforced here rather than left to callers:

  - Asking for a league a provider does not cover raises, instead of returning
    a plausible-looking default. Silently ingesting the wrong league is exactly
    the kind of quiet corruption Section 2 forbids.
  - A market must declare whether CLV is measurable for it (Section 18), so the
    promotion gate can substitute a stricter bar where it is not — rather than
    treating "CLV unavailable" as "CLV passed".
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parents[2] / "config" / "registry.yaml"


class UnknownLeague(KeyError):
    """Raised for a league the registry does not define."""


class ProviderNotConfigured(KeyError):
    """Raised when a provider has no key for an otherwise-known league."""


@dataclass(frozen=True)
class MarketSpec:
    key: str
    display_name: str
    clv_measurable: bool
    in_play: bool


@dataclass(frozen=True)
class League:
    key: str
    sport: str
    display_name: str
    provider_keys: dict[str, str]
    markets: tuple[MarketSpec, ...]

    def provider_key(self, provider: str) -> str:
        try:
            return self.provider_keys[provider]
        except KeyError as exc:
            raise ProviderNotConfigured(
                f"provider {provider!r} has no league key for {self.key!r}; "
                "add one to config/registry.yaml rather than guessing"
            ) from exc

    def market(self, market_key: str) -> MarketSpec:
        for spec in self.markets:
            if spec.key == market_key:
                return spec
        raise KeyError(f"market {market_key!r} is not registered for league {self.key!r}")


@dataclass(frozen=True)
class Registry:
    leagues: dict[str, League]
    odds_providers: tuple[str, ...]
    stats_providers: tuple[str, ...]
    news_providers: tuple[str, ...]

    def league(self, key: str) -> League:
        try:
            return self.leagues[key]
        except KeyError as exc:
            known = ", ".join(sorted(self.leagues)) or "(none)"
            raise UnknownLeague(f"unknown league {key!r}; registered: {known}") from exc

    def leagues_for_sport(self, sport: str) -> tuple[League, ...]:
        return tuple(lg for lg in self.leagues.values() if lg.sport == sport)

    def leagues_for_provider(self, provider: str) -> tuple[League, ...]:
        return tuple(lg for lg in self.leagues.values() if provider in lg.provider_keys)


def load_registry(path: Path | str | None = None) -> Registry:
    raw = yaml.safe_load(Path(path or DEFAULT_REGISTRY_PATH).read_text(encoding="utf-8"))

    leagues: dict[str, League] = {}
    for sport_key, sport in (raw.get("sports") or {}).items():
        for league_key, league in (sport.get("leagues") or {}).items():
            if league_key in leagues:
                raise ValueError(f"duplicate league key {league_key!r} in registry")
            leagues[league_key] = League(
                key=league_key,
                sport=sport_key,
                display_name=league.get("display_name", league_key),
                provider_keys={k: str(v) for k, v in (league.get("provider_keys") or {}).items()},
                markets=tuple(_market(m, league_key) for m in league.get("markets") or []),
            )

    return Registry(
        leagues=leagues,
        odds_providers=tuple(raw.get("odds_providers") or ()),
        stats_providers=tuple(raw.get("stats_providers") or ()),
        news_providers=tuple(raw.get("news_providers") or ()),
    )


def _market(raw: dict, league_key: str) -> MarketSpec:
    key = raw.get("key")
    if not key:
        raise ValueError(f"a market in league {league_key!r} is missing its key")
    if "clv_measurable" not in raw:
        # Section 18 depends on this being a deliberate declaration. Defaulting
        # it either way would quietly decide how the promotion gate treats the
        # market, so an omission is an error instead.
        raise ValueError(
            f"market {key!r} in league {league_key!r} must declare clv_measurable "
            "(Section 18): a market with no closing line needs a stricter bar, "
            "not a silently waived one"
        )
    return MarketSpec(
        key=key,
        display_name=raw.get("display_name", key),
        clv_measurable=bool(raw["clv_measurable"]),
        in_play=bool(raw.get("in_play", False)),
    )
