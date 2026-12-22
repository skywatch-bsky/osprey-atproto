# pattern: Imperative Shell
"""Resolve read-source trust independently from the label emission identity."""

import json
import re

from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.logging import get_logger

logger = get_logger(__name__)

_DID_PATTERN = re.compile(r'^did:[a-z0-9]+:[A-Za-z0-9._:%-]+(?::[A-Za-z0-9._:%-]+)*$')


def resolve_labeler_dids(config: Config) -> list[str]:
    """Return the trusted read set from LABEL_VALUE_SOURCE_DIDS.

    Precedence: a valid LABEL_VALUE_SOURCE_DIDS array wins outright; a valid
    OSPREY_BLUESKY_LABELER_DID emission DID follows; FALLBACK_LABELER_DID is
    honored only after the source array and the emitter both fail. When none
    of the three yields a valid DID, warn and return an empty set: services
    then trust no read source, never all of them.
    """
    missing: list[str] = []
    raw: str | list[str] | None = None
    try:
        try:
            raw = config.get_str_list('LABEL_VALUE_SOURCE_DIDS', missing)
        except TypeError:
            raw = config.get_str('LABEL_VALUE_SOURCE_DIDS', '').strip() or missing

        if raw is not missing:
            dids = json.loads(raw) if isinstance(raw, str) else raw
            if (
                not isinstance(dids, list)
                or not dids
                or not all(isinstance(did, str) and _DID_PATTERN.fullmatch(did) for did in dids)
            ):
                raise ValueError('expected a nonempty JSON array of labeler DIDs')
            resolved = list(dict.fromkeys(dids))
            logger.info(f'Label read-source trust: {resolved}')
            return resolved
    except Exception as error:
        logger.error(f'Invalid LABEL_VALUE_SOURCE_DIDS {raw!r}: {error}')

    try:
        emission_did = config.get_str('OSPREY_BLUESKY_LABELER_DID', '')
        if isinstance(emission_did, str) and _DID_PATTERN.fullmatch(emission_did):
            return [emission_did]
    except Exception as error:
        logger.error(f'Failed to read OSPREY_BLUESKY_LABELER_DID: {error}')

    try:
        fallback_did = config.get_str('FALLBACK_LABELER_DID', '')
        if isinstance(fallback_did, str) and _DID_PATTERN.fullmatch(fallback_did):
            return [fallback_did]
    except Exception as error:
        logger.error(f'Failed to read FALLBACK_LABELER_DID: {error}')

    logger.warning(
        'No trusted label read source configured: set LABEL_VALUE_SOURCE_DIDS (or '
        'OSPREY_BLUESKY_LABELER_DID / FALLBACK_LABELER_DID); label reads will return no labels'
    )
    return []
