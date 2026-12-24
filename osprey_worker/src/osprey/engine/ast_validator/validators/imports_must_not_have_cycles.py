from collections.abc import Sequence  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from osprey.engine.ast.ast_utils import filter_nodes
from osprey.engine.ast.grammar import Call, Source, Span
from osprey.engine.utils.graph import CyclicDependencyError, Graph

from ..base_validator import BaseValidator, HasResult
from .validate_call_kwargs import UDFNodeMapping, ValidateCallKwargs


@dataclass
class ImportGraphResult:
    sorted_sources: Sequence[Source]
    import_graph: Graph[Source]


class ImportsMustNotHaveCycles(BaseValidator, HasResult[ImportGraphResult]):
    """
    Validates that imports do not have cyclic dependencies. The result of this validator is the
    topologically sorted source list, which can be used by the execution graph compiler to
    iterate over the sources to build cross-source dependency chains in a single pass, as well
    as the import graph itself, which is used by validators that need to know about the import
    relationships between source files.
    """

    _graph: Graph[Source]
    """The dependency graph of sources that we will eventually try to resolve cycles on."""

    _udf_node_mapping: UDFNodeMapping
    """Cached result of  ValidateCallKwargs"""

    _pairs: dict[tuple[Source, Source], Span]
    """A mapping of XSource imported YSource -> Span, that will be used to build the error message if a cyclic
    dependency is found."""

    _sorted_imports: Sequence[Source]

    def __init__(self, context: ValidationContext):
        super().__init__(context)
        self._udf_node_mapping = self.context.get_validator_result(ValidateCallKwargs)
        self._graph = Graph()
        self._sorted_imports = []
        self._pairs = {}

    def run(self) -> None:
        for source in self.context.sources:
            self.validate_source(source)

        try:
            self._sorted_imports = self._graph.topological_sort()
        except CyclicDependencyError as e:
            cycle_path = cast('list[Source]', list(e.path))

            spans: list[Span] = []

            traversing_path = list(cycle_path)
            while len(traversing_path) >= 2:
                [node, edge] = traversing_path[:2]
                spans.append(self._pairs[node, edge])
                traversing_path.pop(0)

            spans.append(self._pairs[cycle_path[-1], cycle_path[0]])

            [span, *additional_spans] = spans
            self.context.add_error(
                message='import cycle detected here',
                span=span,
                hint='this import results in a cyclic dependency',
                additional_spans_message='the import chain is displayed below:',
                additional_spans=additional_spans,
            )

    def validate_source(self, source: Source) -> None:
        from osprey.engine.stdlib.udfs.import_ import Import

        for call_node in filter_nodes(source.ast_root, Call):
            udf, _ = self._udf_node_mapping[id(call_node)]
            if not isinstance(udf, Import):
                continue

            for edge, span in udf.sources_and_spans:
                self._graph.add_edge(source, edge)
                self._pairs[source, edge] = span

    def get_result(self) -> ImportGraphResult:
        return ImportGraphResult(self._sorted_imports, self._graph)


if TYPE_CHECKING:
    from ..validation_context import ValidationContext
