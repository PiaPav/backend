# Parser

`src/parser` contains the canonical Parser Core. `src/parser_service` contains
the service contracts, handler, local filesystem and SQLite adapters, and local
runtime developed in `algorithm`. The service accepts `parser.start.v1` and emits
`graph.ready.v1` or `parser.failed.v1`.

The shared Graph DTO remains in `app/algorithm/src`. Run tests from the repository
root with the source directories on `PYTHONPATH`:

```sh
PYTHONPATH=app/parser/src:app/metrics/src:app/algorithm/src \
  app/algorithm/.venv/bin/python -m pytest -q \
  app/parser/src/parser_service/tests app/parser/src/parser/test_core.py
```

`parser_service.composition.build_application` and `build_runtime` construct
the local service. There is currently no broker adapter or standalone process
entrypoint for this version.

## Opt-in parser semantics v9 (P5)

Passing `parser_semantics_version=9` adds the canonical `data_references`
occurrence collection and one `accesses_data` edge for every exact reference.
The supported conservative subset is direct module expressions (with RHS read
before assignment) and real function/method bodies reading an unshadowed bare
module constant, an exact `from` import, or an exact qualified module import.
Rebound names and duplicate declarations are never exact. Comprehensions,
lambdas, nested scopes, class-body reads, star/dynamic imports, attributes other
than a single module alias, and unresolved external data are intentionally not
inferred. Semantics v7/v8, graph-view v1, and parser-service defaults are
unchanged.
