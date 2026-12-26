# Parser file contract

`parse_project(source_path: Path, output_path: Path) -> Path` accepts only
`Path` instances. It atomically writes Graph DTO schema v1 / parser semantics v7
with canonical file, class, field, module-constant and callable nodes; containment, import,
inheritance, field-type, field-access and call edges; callsites, type references,
diagnostics and structural owner facts, then returns the resolved output path.
The file DTO does not contain `body`. `starter()` keeps returning the unchanged
unversioned legacy graph, including `body`, for compatibility. That `starter()`
result is not an input to the canonical Metrics core; Metrics accepts only
Graph DTO schema v1 / parser semantics 6 or 7.

`parse_project_with_source_index(source_path: Path, graph_output_path: Path,
source_index_output_path: Path) -> tuple[Path, Path]` performs the same canonical
analysis and additionally writes Source Index schema v1 during the same
definition pass. The index contains the analyzed project root and fingerprint,
file hashes and encodings, direct lookup maps, symbol ownership, and UTF-8 byte
and line spans. Graph and index targets must differ; each file is published
atomically and returned as a resolved `Path`.

Every real function/method node carries canonical `complexity_facts`: callable
span and async status, ordered structural controls with parent indices and
cardinalities, and scoped occurrences. Nested function/class/lambda bodies are
excluded, while their declarations remain statement occurrences. The legacy
`body.metrics` projection is produced from the same facts in one AST pass.

Call records may include transitional `semantic_target` with exact project-local
`module` and callable `object`. The legacy `object` field remains unchanged.
Canonical callsites are collected independently, including nested calls, so this
projection does not alter legacy call records or metrics input.
Inheritance and field types are resolved in Parser from local declarations and
proven local import bindings. Aliased and qualified imports use the same
effective-module index as import/call resolution, including package initializer
precedence. Parser does not use project-wide short-name guessing. External and
unresolved references are preserved as non-topological `type_references`.

Every static import alias, including imports nested in functions, classes and
control-flow bodies, is preserved as an occurrence-level `import_references`
record. Project-local imports are `exact` and create one canonical edge;
non-local absolute imports are `external`; failed relative imports, including
traversal above package context, are `unresolved`. For `from module import name`,
`exact` means that the dependency module was resolved, not that the imported
attribute was proven to exist. Non-exact imports do not create nodes or edges.
Dynamic imports remain callsites. The separate legacy `starter()` result
continues to expose only its established module-level import projection.

Each class node carries the existing parser classification as `class_kind`.
Every supported top-level module constant is represented by a separate canonical
occurrence node with a stable ID; repeated declarations and chained targets are
not collapsed. These neutral declaration facts let Metrics calculate structural
populations without reading their legacy mirror.

Every file root and real function/method has one neutral
`owner_structural_facts` record. Its call count follows the historical traversal:
each root legacy call is counted, and recursion follows only direct
`args[*].value` call records. File records also count direct module-body import
aliases as project-local or non-project; nested imports remain canonical import
references but do not enter these counts. Synthetic constructors are excluded.
Metrics processes semantics 6 and 7 without reading `body`; semantics 7 makes
that boundary explicit by prohibiting the mirror in the file DTO.

Canonical instance fields include single-target assignments and annotated
assignments to `self.<field>` in the bodies of direct instance methods, not
just `__init__`. Earlier class-body and supported constructor declarations
keep their existing field IDs. For new declarations and canonical field
accesses, methods must have `self` as their first positional parameter and
must not rebind it; recognized static, class and property methods are excluded.
Nested scopes do not declare fields for the enclosing method. The canonical
`accesses_field` edges are occurrence-level. The default semantics 7 publishes
only reads. The file APIs accept `parser_semantics_version=8` to also publish
`write` and `read_write`; a direct augmented assignment emits one
`read_write` edge for the target. An annotation without a value and deletion
do not emit writes. Existing read IDs and the Source Index are unchanged.
The legacy serializer and service protocol remain unchanged.
Executable declaration expressions (defaults, annotations, class keywords and
class-suite expressions) use the surrounding file/callable owner. Bodies of
nested functions and lambdas are intentionally not attributed to that owner
until nested declaration nodes are part of the DTO.
