# O3DE upload controller: initial WIP

This is an offline intake-checking prototype, not an autonomous upload or release system. Its tests cover selected validation and file-byte hashing behaviors. The GitHub Actions workflow checks the controller itself; a green controller check is not proof that O3DE builds, CTest passes, Android works, or a release is ready.

`python3 scripts/run_o3de_llm_benchmark.py validate --root . --paths <relative files>` checks selected input paths. It rejects specified credential files, some likely hardcoded credentials, invalid Python/JSON, selected CRLF files, C++ TODO markers and symlinks. Secret detection is heuristic and is not comprehensive. The caller is responsible for selecting the files. This prototype does not route or upload files, enforce file-extension placement, set executable bits, validate all shader formats, or operate on the Git staging area.

`SHA256SUMS.txt` contains byte hashes of the candidate files in this initial commit, excluding itself. It is a fixed snapshot, not an automatic staged-file manifest.

The workflow uses read-only repository permissions and does not auto-commit, dispatch subsequent tasks, or send secrets to any LLM. Its controller benchmark status is unavailable. A real engine build requires a configured O3DE toolchain; none is provided by the workflow. Continuous task execution, external LLM benchmarking, upload retries/checkpointing, 180-second quota polling, and autonomous queue advancement have not been implemented. No engine build, CTest suite or LLM benchmark result is claimed.
