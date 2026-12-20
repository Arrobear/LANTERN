# Third-party sources

The package includes a metadata-only BugsInPy fixture with version/dependency
metadata and script entry points. Its patch files list changed filenames.
Benchmark repositories are cloned when running experiments.

Optional upstream components use these pinned public revisions:

| Component | Public repository | Revision |
| --- | --- | --- |
| CoverUp | `plasma-umass/coverup` | `d9ca25b9282621d2779560f2be397ab0683a6733` |
| Pynguin v0.17.0 | `se2p/pynguin` | `9ccbdc170b7268013b31bca613f638b52b18d089` |
| SlipCover 1.0.14 | `plasma-umass/slipcover` | `6a7a972021ec393a8f9d487cc486a28e679ce98b` |
| Tests4Py | `smythi93/Tests4Py` | `3e2328f95ff3934f9d4cc48d3053ac89cc3e1797` |

`scripts/fetch_third_party.py` retrieves these public sources and retains their
license files. CoverUp patches are under `rq1/patches/`. The runtime installs
SlipCover's pinned 1.0.14 PyPI release. Tests4Py and the optional seed tools are
not needed by the core LANTERN wrapper.

Applicable upstream licensing terms remain in effect. This notice does not
grant additional rights to code without a license.
