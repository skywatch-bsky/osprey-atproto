# pattern: Functional Core
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlunparse

from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase
from osprey.worker.lib.osprey_shared.logging import get_logger

if TYPE_CHECKING:
    from osprey.engine.executor.execution_context import ExecutionContext

logger = get_logger('facets')


class FacetsArguments(ArgumentsBase):
    pass


class LinksFromFacets(UDFBase[FacetsArguments, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: FacetsArguments) -> list[str]:
        facets = get_facets_from_execution_context(execution_context)
        if not facets:
            return []

        links: list[str] = []

        for facet in facets:
            features = get_features_from_facet(facet)

            if not features:
                continue

            for feature in features:
                feature_type = get_feature_type(feature)

                if feature_type == 'app.bsky.richtext.facet#link' and 'uri' in feature:
                    links.append(_normalize_uri(feature['uri']))

        return links


class MentionsFromFacets(UDFBase[FacetsArguments, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: FacetsArguments) -> list[str]:
        facets = get_facets_from_execution_context(execution_context)
        if not facets:
            return []

        dids: list[str] = []

        for facet in facets:
            features = get_features_from_facet(facet)

            if not features:
                continue

            for feature in features:
                feature_type = get_feature_type(feature)

                if feature_type == 'app.bsky.richtext.facet#mention' and 'did' in feature:
                    dids.append(feature['did'].lower())

        return dids


class TagsFromFacets(UDFBase[FacetsArguments, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: FacetsArguments) -> list[str]:
        facets = get_facets_from_execution_context(execution_context)
        if not facets:
            return []

        tags: list[str] = []

        for facet in facets:
            features = get_features_from_facet(facet)

            if not features:
                continue

            for feature in features:
                feature_type = get_feature_type(feature)

                if feature_type == 'app.bsky.richtext.facet#tag' and 'tag' in feature:
                    tags.append(feature['tag'].lower())

        return tags


def _normalize_uri(uri: str) -> str:
    """Lowercase only the scheme and hostname of a URI, preserving path case."""
    try:
        parsed = urlparse(uri)
        userinfo, separator, host_port = parsed.netloc.rpartition('@')
        netloc = f'{userinfo}@{host_port.lower()}' if separator else parsed.netloc.lower()
        return urlunparse(
            (
                parsed.scheme.lower(),
                netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )
    except Exception:
        return uri


def get_facets_from_execution_context(
    execution_context: ExecutionContext,
) -> list[dict[str, Any]] | None:
    data = execution_context.get_data()

    if (
        'operation' in data
        and 'record' in data['operation']
        and 'facets' in data['operation']['record']
        and isinstance(data['operation']['record']['facets'], list)
    ):
        return data['operation']['record']['facets']

    return None


def get_features_from_facet(facet: dict[str, Any]) -> list[dict[str, Any]] | None:
    if 'features' not in facet:
        logger.warning(f'attempted to extract features from facet without features: {facet}')
        return None

    return facet['features']


def get_feature_type(feature: dict[str, Any]) -> str | None:
    if '$type' not in feature:
        logger.warning(f'attempted to extract type from feature without type: {feature}')
        return None

    return feature['$type']
