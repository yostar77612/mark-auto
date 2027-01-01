"""Reference-only connection preferences; old optional forms never gate startup."""

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import logging
from threading import RLock
from time import sleep

from quantlab.research_core.adapters.settings_store import SettingsStore
from quantlab.shared.runtime_errors import RuntimeSafetyError
from quantlab.trading.application.sinopac_contracts import SinopacConnectionSettings
from quantlab.trading.domain.models import Environment, Market
from quantlab.trading.domain.validation import DomainError, identity
from quantlab.trading.adapters.shioaji.account_discovery import account_digest, keyed_account_digest
from .sinopac_aliases import workspace_alias_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MirroredFeePreferences:
    """Verified active fee rates and schedule-existence marker mirrored in settings.json."""

    discount: Decimal
    minimum_fee: Decimal
    tmf_fee_per_contract: Decimal
    mxf_fee_per_contract: Decimal
    schedule_existed: bool = True


class EngineSettingsFile(SettingsStore):
    """A settings file the trading round reads. Another program may hold it for a moment, or it may be damaged.

    Both are a typed refusal here. Any other exception would be taken for a fault of the trading round itself, which
    stops every exit until a restart.
    """

    def __init__(self, path):
        super().__init__(path)
        self._faults = {}

    def load(self):
        try:
            value = self._settled()
        except (OSError, RuntimeSafetyError, RecursionError) as error:
            raise self._refused('read', error) from None
        self._faults.pop('read', None)
        return value

    def save(self, settings):
        try:
            super().save(settings)
        except (OSError, RuntimeSafetyError) as error:
            raise self._refused('written', error) from None
        self._faults.pop('written', None)

    def _settled(self):
        """Antivirus or a backup lets go within milliseconds, and an exit may wait for this file.

        The waits are over after a tenth of a second and are not repeated while the fault lasts: the caller holds locks.
        """
        for pause in () if 'read' in self._faults else (0.01, 0.03, 0.06):
            try:
                return super().load()
            except PermissionError:
                sleep(pause)
        return super().load()

    def _refused(self, action, error):
        kind = type(error).__name__
        if self._faults.get(action) != kind:  # the loops ask twice a second
            logger.error('%s cannot be %s: %s', self.path.name, action, kind)
        self._faults[action] = kind
        return DomainError('settings_unavailable', self.path.name)


class SinopacSettingsStore:
    def __init__(self, root):
        self.root = root
        self.store = EngineSettingsFile(root / 'settings.json')
        self.lock = RLock()
        self._known = {}

    @property
    def alias_key(self):
        with self.lock:
            _, key = self._body()
            return key

    def _body(self):
        body = self.store.load()
        key = workspace_alias_key(self.root)
        key_id = sha256(b'MarkAuto/account-alias-key/v2\0' + key).hexdigest()
        self._parse_settings(body)  # Validate before a migration can rewrite preferences.
        previous = body.get('sinopac_alias_key_v2')
        legacy = body.get('sinopac_accounts_v1')
        if previous == key_id and legacy is None:
            return body, key
        if previous is None and 'sinopac_accounts_v2' not in body:
            rows = self._validate_accounts([] if legacy is None else legacy, 'identity_sha256')
            aliases, migrated = {}, []
            for row in rows:
                digest = keyed_account_digest(row['identity_sha256'], key)
                alias = 'sinopac-' + digest[:24]
                aliases[row['alias']] = alias
                migrated.append(
                    {
                        'alias': alias,
                        'label': row['label'].split('-***', 1)[0] + '-***' if '-***' in row['label'] else '***',
                        'market': row['market'],
                        'identity_hmac': digest,
                    }
                )
        else:
            # Lost/replaced key cannot identify prior accounts: never guess from
            # display labels, suffixes or a new key. Require explicit reselection.
            aliases, migrated = {}, []
        if (self.root / 'manual-trading-v2.sqlite').exists():
            body['sinopac_alias_reconciliation_v2'] = True
            aliases = {}
        raw = body.get('sinopac_connection_v1')
        if isinstance(raw, dict) and isinstance(raw.get('selected'), list):
            raw['selected'] = [aliases[value] for value in raw['selected'] if isinstance(value, str) and value in aliases]
        body.pop('sinopac_accounts_v1', None)
        body['sinopac_accounts_v2'] = migrated
        body['sinopac_alias_key_v2'] = key_id
        self.store.save(body)
        return body, key

    def load(self):
        with self.lock:
            body, _ = self._body()
            return self._parse_settings(body)

    @staticmethod
    def _parse_settings(body):
        raw = body.get('sinopac_connection_v1')
        if raw is None:
            # Legacy market preferences are optional hints, never credentials
            # or an instruction to connect during startup.
            legacy = body.get('market_data_v1', {})
            try:
                settings = SinopacConnectionSettings(Environment(legacy['environment']), legacy['secret_ref'])
            except (KeyError, ValueError, TypeError, DomainError):
                settings = SinopacConnectionSettings()
            return settings, ()
        if not isinstance(raw, dict) or set(raw) != {'environment', 'key_ref', 'certificate_path', 'certificate_secret_ref', 'fee_discount', 'selected'}:
            raise DomainError('validation_failed', 'connection preference schema')
        try:
            settings = SinopacConnectionSettings(
                Environment(raw['environment']), raw['key_ref'], raw['certificate_path'], raw['certificate_secret_ref'], Decimal(raw['fee_discount'])
            )
            selected = raw['selected']
            if type(selected) is not list or len(selected) > 100 or len(set(selected)) != len(selected):
                raise ValueError('selection')
            for alias in selected:
                identity(alias)
        except (ValueError, TypeError, ArithmeticError):
            raise DomainError('validation_failed', 'connection preference types') from None
        return settings, tuple(selected)

    @staticmethod
    def _parse_fee_mirror(body) -> MirroredFeePreferences | None:
        raw = body.get('sinopac_fee_mirror_v1')
        if (
            not isinstance(raw, dict)
            or set(raw) != {'discount', 'minimum_fee', 'tmf_fee_per_contract', 'mxf_fee_per_contract', 'schedule_existed'}
            or type(raw['schedule_existed']) is not bool
        ):
            return None
        try:
            discount = Decimal(raw['discount'])
            minimum_fee = Decimal(raw['minimum_fee'])
            tmf_fee = Decimal(raw['tmf_fee_per_contract'])
            mxf_fee = Decimal(raw['mxf_fee_per_contract'])
            SinopacConnectionSettings(
                fee_discount=discount,
                minimum_fee=minimum_fee,
                tmf_fee_per_contract=tmf_fee,
                mxf_fee_per_contract=mxf_fee,
            )
        except (ValueError, TypeError, ArithmeticError, DomainError):
            return None
        return MirroredFeePreferences(discount, minimum_fee, tmf_fee, mxf_fee, raw['schedule_existed'])

    def load_fee_mirror(self) -> MirroredFeePreferences | None:
        with self.lock:
            return self._parse_fee_mirror(self.store.load())

    def save_fee_mirror(self, mirror: MirroredFeePreferences) -> None:
        if not isinstance(mirror, MirroredFeePreferences):
            raise DomainError('validation_failed', 'typed fee mirror required')
        encoded = {
            'discount': str(mirror.discount),
            'minimum_fee': str(mirror.minimum_fee),
            'tmf_fee_per_contract': str(mirror.tmf_fee_per_contract),
            'mxf_fee_per_contract': str(mirror.mxf_fee_per_contract),
            'schedule_existed': mirror.schedule_existed,
        }
        with self.lock:
            body = self.store.load()
            changed = body.get('sinopac_fee_mirror_v1') != encoded
            raw = body.get('sinopac_connection_v1')
            discount_text = str(mirror.discount)
            discount_changed = isinstance(raw, dict) and raw.get('fee_discount') != discount_text
            if not changed and not discount_changed:
                return
            body = dict(body)
            body['sinopac_fee_mirror_v1'] = encoded
            if discount_changed:
                updated_raw = dict(raw)
                updated_raw['fee_discount'] = discount_text
                body['sinopac_connection_v1'] = updated_raw
            self.store.save(body)

    def save(self, settings, selected, *, fee_mirror: MirroredFeePreferences | None = None):
        with self.lock:
            body, _ = self._body()
            if selected and body.get('sinopac_alias_reconciliation_v2', False):
                raise DomainError('reconciliation_required', 'account alias migration requires journal reconciliation')
            body['sinopac_connection_v1'] = {
                'environment': settings.environment.value,
                'key_ref': settings.key_ref,
                'certificate_path': settings.certificate_path,
                'certificate_secret_ref': settings.certificate_secret_ref,
                'fee_discount': str(settings.fee_discount),
                'selected': list(selected),
            }
            if fee_mirror is not None:
                if not isinstance(fee_mirror, MirroredFeePreferences):
                    raise DomainError('validation_failed', 'typed fee mirror required')
                body['sinopac_fee_mirror_v1'] = {
                    'discount': str(fee_mirror.discount),
                    'minimum_fee': str(fee_mirror.minimum_fee),
                    'tmf_fee_per_contract': str(fee_mirror.tmf_fee_per_contract),
                    'mxf_fee_per_contract': str(fee_mirror.mxf_fee_per_contract),
                    'schedule_existed': fee_mirror.schedule_existed,
                }
            self.store.save(body)

    def check_selection(self, selected):
        with self.lock:
            body, _ = self._body()
            known = {row['alias'] for row in self._validate_accounts(body.get('sinopac_accounts_v2', []), 'identity_hmac')}
            if selected and (body.get('sinopac_alias_reconciliation_v2', False) or not set(selected) <= known):
                raise DomainError('reconciliation_required', 'account aliases changed; reconnect and reconcile')

    def advance_revision(self):
        with self.lock:
            body, _ = self._body()
            previous = body.get('sinopac_revision_v1', 0)
            if type(previous) is not int or previous < 0:
                raise DomainError('validation_failed', 'connection revision checkpoint')
            body['sinopac_revision_v1'] = previous + 1
            self.store.save(body)
            return previous + 1

    def save_accounts(self, accounts, environment):
        with self.lock:
            body, key = self._body()
            known = {item['alias']: item for item in self._validate_accounts(body.get('sinopac_accounts_v2', []), 'identity_hmac')}
            for account in accounts:
                digest = account_digest(account.native, environment, key)
                if account.alias != 'sinopac-' + digest[:24]:
                    raise DomainError('state_conflict', 'account alias key changed; reselect accounts')
                known[account.alias] = {
                    'alias': account.alias,
                    'label': account.label,
                    'market': account.market.value,
                    'identity_hmac': digest,
                }
            body['sinopac_accounts_v2'] = list(known.values())
            self.store.save(body)

    def known_accounts(self):
        return self._last_known('accounts', lambda: self._validate_accounts(self._body()[0].get('sinopac_accounts_v2', []), 'identity_hmac'))

    def known_selection(self):
        return self._last_known('selection', lambda: self.load()[1])

    def _last_known(self, what, read):
        """Names for the screen and for routing. While the file is unavailable the last known ones serve, so that the
        screen and the stop button keep working. `check_selection` decides about orders and has no such fallback."""
        with self.lock:
            try:
                self._known[what] = read()
            except DomainError as error:
                if error.code != 'settings_unavailable' or what not in self._known:
                    raise
            return self._known[what]

    @staticmethod
    def _validate_accounts(rows, digest_field):
        if type(rows) is not list or len(rows) > 500:
            raise DomainError('validation_failed', 'generated account metadata size')
        aliases = set()
        for row in rows:
            if type(row) is not dict or set(row) != {'alias', 'label', 'market', digest_field}:
                raise DomainError('validation_failed', 'generated account metadata schema')
            identity(row['alias'])
            if (
                row['alias'] in aliases
                or not isinstance(row['label'], str)
                or '*' not in row['label']
                or row['market'] not in (Market.STOCK.value, Market.INDEX_FUTURE.value)
            ):
                raise DomainError('validation_failed', 'generated account metadata identity')
            if not isinstance(row[digest_field], str) or len(row[digest_field]) != 64 or any(char not in '0123456789abcdef' for char in row[digest_field]):
                raise DomainError('validation_failed', 'generated account identity digest')
            if row['alias'] != 'sinopac-' + row[digest_field][:24]:
                raise DomainError('validation_failed', 'generated account alias mismatch')
            aliases.add(row['alias'])
        return tuple(rows)
