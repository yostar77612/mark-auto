"""What a strategy and its versions are called on the performance page: the curves, the filter and the table ask here.

A version keeps the name it was given. When two strategies carry the same name, both get their code behind it.
"""

from desktop_app.strings.catalog import ui_text
from quantlab.trading.application.shadow_contracts import SHADOW_STRATEGIES

_FULL = 16  # codes up to this length are always shown in full (covers every strategy-N)
_CODE = 8  # starting prefix when a longer code is shortened, extended until unique against every known strategy


def _version(version: str) -> str:
    return 'v' + (version if version.isdigit() else version.rsplit('.', 1)[-1])


class StrategyNames:
    def __init__(self, strategies=(), known=()):
        """``known``: strategies of the table, which may have no name any more."""
        self._names = {(row.strategy_id, str(row.version)): name for row in strategies if (name := ' '.join(row.name.split()))}
        self._latest = {row.strategy_id: str(row.version) for row in sorted(strategies, key=lambda row: row.version)}
        # The shadow record has no names, so a strategy may well be called like one of its codes.
        self._known = frozenset({*SHADOW_STRATEGIES, *known, *self._latest})
        self._sharing: dict[str, set[str]] = {code: {code} for code in self._known}
        for (strategy_id, _), name in self._names.items():
            self._sharing.setdefault(name, set()).add(strategy_id)

    def __eq__(self, other) -> bool:
        return isinstance(other, StrategyNames) and (self._names, self._latest, self._known, self._sharing) == (
            other._names,
            other._latest,
            other._known,
            other._sharing,
        )

    def _label(self, strategy_id: str, version: str) -> str:
        name = self._names.get((strategy_id, version), strategy_id)
        sharing = self._sharing.get(name, {strategy_id}) | {strategy_id}
        return name if len(sharing) == 1 else ui_text('ux2.performance.name_with_code').format(name, self._code(strategy_id))

    def _code(self, strategy_id: str) -> str:
        if len(strategy_id) <= _FULL:
            return strategy_id
        length = _CODE
        while length < len(strategy_id) and any(other != strategy_id and other.startswith(strategy_id[:length]) for other in self._known):
            length += 1
        return strategy_id[:length]

    def title(self, strategy_id: str, version: str) -> str:
        return f'{self._label(strategy_id, version)} {_version(version)}'

    def strategy(self, strategy_id: str) -> str:
        """All versions together go by the name of the newest."""
        return self._label(strategy_id, self._latest.get(strategy_id, ''))
