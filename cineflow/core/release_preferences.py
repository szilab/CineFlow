"""Validate, resolve and rank a flow's shared and per-kind release preferences."""

from math import isfinite

from cineflow.core.schema import Field, error, validate_value
from cineflow.utils.misc import search_preference_score
from cineflow.utils.video import release_traits

RESOLUTIONS = ('360p', '480p', '720p', '1080p', '1440p', '2160p', '4320p')
RANK_VALUES = {
    'word': (),
    'resolution': RESOLUTIONS,
    'source': ('remux', 'bluray', 'web-dl', 'webrip', 'hdtv', 'dvd'),
    'dynamic_range': ('hdr', 'hdr10', 'hlg', 'dv', 'dv-hdr10', 'sdr'),
    'codec': ('h264', 'hevc', 'av1'),
}
POLICY_FIELDS = (
    Field('rank', 'list', 'Ranking rules', 'Rules in priority order. Values are case-insensitive.',
          item_type='object', item_label='Rule', ordered=True, item_fields=(
              Field('field', 'select', 'Property', required=True, options=tuple(RANK_VALUES),
                    option_labels=('Name contains', 'Resolution', 'Video source', 'Dynamic range', 'Codec')),
              Field('value', 'string', 'Value', required=True),
          )),
    Field('prefer_smaller', 'boolean', 'Prefer smaller releases',
          'Use size to break ties after the ranking rules.'),
    Field('pack_order', 'select', 'Season release preference',
          'For a whole season, prefer a pack or prefer individual releases.',
          options=('pack', 'episodes'), option_labels=('Season pack', 'Episodes')),
)
LIMIT_FIELDS = (
    Field('min_seeders', 'integer', 'Minimum seeders', '0 disables this limit.', minimum=0),
    Field('resolution', 'select', 'Required resolution', options=('any', *RESOLUTIONS)),
    Field('max_release_gib', 'number', 'Maximum release size (GiB)', '0 disables this limit.', minimum=0),
    Field('max_episode_gib', 'number', 'Maximum episode release size (GiB)', minimum=0),
    Field('max_season_pack_gib', 'number', 'Maximum season pack size (GiB)', minimum=0),
)
MODULE_LIMIT_KEYS = {'min_seeders': 'min_seeders', 'resolution': 'resolution', 'max_release_gib': 'size_limit_gb'}


def _unknown(values: dict, fields: tuple, path: tuple) -> list:
    keys = {field.key for field in fields}
    return [error((*path, key), f"Unknown release preference '{key}'.", 'unknown')
            for key in values if key not in keys]


def preference_issues(raw) -> list:
    """Validate the optional policy with paths shared by CLI and GUI."""
    path = ('release_preferences',)
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return [error(path, 'Expected a mapping.', 'type')]
    issues = []
    for scope, policy in raw.items():
        at = (*path, scope)
        if scope not in ('default', 'movie', 'tv'):
            issues.append(error(at, 'Expected default, movie or tv.', 'choice'))
        elif not isinstance(policy, dict):
            issues.append(error(at, 'Expected a mapping.', 'type'))
        else:
            issues.extend(_policy_issues(policy, at))
    return issues


def _policy_issues(policy: dict, path: tuple) -> list:
    fields = (*POLICY_FIELDS, Field('limits', 'object', 'Hard limits'))
    issues = _unknown(policy, fields, path)
    for field in fields:
        if policy.get(field.key) is not None:
            issues.extend(validate_value(field, policy[field.key], (*path, field.key)))
    limits = policy.get('limits')
    if isinstance(limits, dict):
        issues.extend(_limit_issues(limits, (*path, 'limits')))
    rank = policy.get('rank')
    if isinstance(rank, list):
        for index, rule in enumerate(rank):
            if isinstance(rule, dict):
                issues.extend(_rank_issues(rule, (*path, 'rank', index)))
    return issues


def _limit_issues(limits: dict, path: tuple) -> list:
    issues = _unknown(limits, LIMIT_FIELDS, path)
    for field in LIMIT_FIELDS:
        value = limits.get(field.key)
        if value is not None:
            issues.extend(validate_value(field, value, (*path, field.key)))
            if isinstance(value, float) and not isfinite(value):
                issues.append(error((*path, field.key), 'Expected a finite number.', 'range'))
    return issues


def _rank_issues(rule: dict, path: tuple) -> list:
    issues = _unknown(rule, POLICY_FIELDS[0].item_fields, path)
    field = rule.get('field')
    allowed = RANK_VALUES.get(field) if isinstance(field, str) else None
    value = rule.get('value')
    if value is not None and not isinstance(value, str):
        issues.append(error((*path, 'value'), 'Expected text.', 'type'))
    elif allowed and isinstance(value, str) and value.lower() not in allowed:
        issues.append(error((*path, 'value'), f"Expected one of: {', '.join(allowed)}.", 'choice'))
    return issues


def resolve_preferences(raw: dict, kind: str, words: list) -> dict:
    """Inherit field by field with a replaceable ranking list and per-field provenance."""
    policy = {}
    layers = {}
    for scope in ('default', kind):
        for key, value in raw.get(scope, {}).items():
            if key == 'limits' and value:
                active = {name: setting for name, setting in value.items() if setting is not None}
                policy.setdefault('limits', {}).update(active)
                layers.update({f'limits.{name}': scope for name in active})
            elif key != 'limits' and value is not None:
                policy[key] = value
                layers[key] = scope
    policy.setdefault('rank', [{'field': 'word', 'value': str(word)} for word in words])
    layers.setdefault('rank', 'search_preference' if words else 'default ranking')
    return {**policy, 'from': layers}


def module_limits(policy: dict) -> dict:
    """Translate shared rules into the Jackett settings that steps may override."""
    limits = policy.get('limits', {})
    return {module_key: '' if limits[field] == 'any' else limits[field]
            for field, module_key in MODULE_LIMIT_KEYS.items() if field in limits and limits[field] is not None}


def release_rank(item: dict, words: list, policy: dict | None = None) -> tuple:
    """Rank candidates without inventing a resolution, codec or size for unknown metadata."""
    name = item.get('torrent')
    if policy is None:
        return (search_preference_score(name, words),)
    traits = release_traits(name, item.get('resolution'))
    name_text = str(name or '').lower()
    scores = tuple(_rule_matches(rule, traits, name_text) for rule in policy['rank'])
    size = item.get('size')
    return (bool(name), *scores,
            -size if policy.get('prefer_smaller') and isinstance(size, (int, float)) and size > 0
            else float('-inf') if policy.get('prefer_smaller') else 0)


def _rule_matches(rule: dict, traits: dict, name: str) -> bool:
    field, value = rule['field'], rule['value'].lower()
    if field == 'word':
        return bool(value) and value in name
    actual = traits.get(field)
    if field == 'dynamic_range' and value == 'hdr':
        return actual in ('hdr10', 'hlg', 'dv', 'dv-hdr10')
    return actual == value
