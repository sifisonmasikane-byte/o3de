# O3DE FORK — AUTONOMOUS CONTINUOUS TASK QUEUE

## Execution Rules
- Execute tasks strictly in order (`O3DE-TASK-001` → `O3DE-TASK-005`).
- Do **not** pause between tasks. Once a task passes build, CTest, and `scripts/run_o3de_llm_benchmark.py`, remove its ID from `queued_tasks` in `STATE.json`, append it to `completed_tasks` with its SHA-256 hash, set `active_task` to the next ID, commit, and trigger the next run.
- If cloud LLM credits pause (`HTTP 402/429`), automatically fall back to local Ollama or zero-credit CMake/CTest/AZSL/static-analysis steps (`[ZERO-CREDIT SAFE]` tasks below) and checkpoint state in `.agent_checkpoint/RESUME_STATE.json`.

---

### [IN_PROGRESS] `O3DE-TASK-001`: Headless CMake & Atom NullRenderer Build Baseline
- **Zero-Credit Safe:** Yes (pure CMake / Ninja / CTest execution)
- **Target Files:**
  - `CMakePresets.json`
  - `scripts/verify_headless_build.sh`
- **Objective & Acceptance Criteria:**
  1. Configure a deterministic Linux headless preset (`linux-ninja-headless`) enabling `AzCore`, `AzFramework`, `Atom_RHI.Null`, and `AzTestRunner` without requiring X11/Wayland GPU display servers.
  2. Compile core framework targets with zero errors and execute baseline `AzCore` unit tests via `ctest --output-on-failure`.
  3. Output timing metrics (configure time, compile time, test pass count) into `benchmarks/latest_o3de_benchmark.json`.

---

### [QUEUED] `O3DE-TASK-002`: Automated Frame-Time & EBus Contention Micro-Benchmark Suite
- **Zero-Credit Safe:** Yes (C++ `AZ::Benchmark` / GoogleBenchmark + Python parser)
- **Target Files:**
  - `AutomatedTesting/Benchmarks/O3DECorePerfBenchmark.cpp`
  - `AutomatedTesting/Benchmarks/CMakeLists.txt`
  - `scripts/parse_o3de_perf.py`
- **Objective & Acceptance Criteria:**
  1. Implement deterministic micro-benchmarks measuring `AZ::TickBus` dispatch latency, `AZStd::vector` / `AZ::PoolAllocator` allocation throughput, and headless Atom `NullRenderer` frame-tick stability across 1,000 simulated frames.
  2. Enforce regression thresholds (`p99` frame tick `< 16.67 ms` in headless profile build; zero memory leaks under uh AddressSanitizer).
  3. Emit canonical JSON results hashed with SHA-256.

---

### [QUEUED] `O3DE-TASK-003`: Custom O3DE Gem Scaffolding & Registry Configuration (`Gems/CustomBenchmarkGem`)
- **Zero-Credit Safe:** Yes (C++17 `AZ::Module` / `AZ::Component` + JSON `.setreg`)
- **Target Files:**
  - `Gems/CustomBenchmarkGem/gem.json`
  - `Gems/CustomBenchmarkGem/Code/CMakeLists.txt`
  - `Gems/CustomBenchmarkGem/Code/Source/CustomBenchmarkGemModule.cpp`
  - `Gems/CustomBenchmarkGem/Code/Source/CustomBenchmarkSystemComponent.h`
  - `Gems/CustomBenchmarkGem/Code/Source/CustomBenchmarkSystemComponent.cpp`
  - `Gems/CustomBenchmarkGem/Registry/benchmark_settings.setreg`
- **Objective & Acceptance Criteria:**
  1. Scaffold a clean, warning-free O3DE Gem using `AZ::Component`, `AZ::Interface`, and `SettingsRegistry` (`.setreg`) for runtime telemetry capture.
  2. Register the Gem in `enabled_gems.cmake` and verify clean compilation + `AzTestRunner` module load test.

---

### [QUEUED] `O3DE-TASK-004`: AZSL Shader Compilation & Atom Render-Pass Validation Gate
- **Zero-Credit Safe:** Yes (`azslc` shader compiler + JSON validation)
- **Target Files:**
  - `Gems/CustomBenchmarkGem/Assets/Shaders/TelemetryHeatmap.azsl`
  - `Gems/CustomBenchmarkGem/Assets/Shaders/TelemetryHeatmap.shader`
  - `scripts/verify_azsl_shaders.py`
- **Objective & Acceptance Criteria:**
  1. Author a clean AZSL shader (`TelemetryHeatmap.azsl`) and `.shader` JSON descriptor compatible with Atom's Forward/Deferred pipeline.
  2. Run `azslc` compilation checks to confirm zero syntax or semantic errors across Vulkan/SPIR-V target profiles.

---

### [QUEUED] `O3DE-TASK-005`: Full Regression Audit & Upstream Fork Sync Check
- **Zero-Credit Safe:** Hybrid (Git diff/conflict check offline + LLM architectural review when credits active)
- **Target Files:**
  - `scripts/check_upstream_sync.sh`
  - `benchmarks/RELEASE_READINESS_REPORT.md`
- **Objective & Acceptance Criteria:**
  1. Check divergence against upstream `o3de/o3de` (`development` branch), verify zero merge conflicts in core `Code/Framework/` directories, and run `clang-tidy` / formatting checks across all custom commits.
  2. Run `scripts/run_o3de_llm_benchmark.py --stage=llm_benchmark` to generate the final SHA-256 signed benchmark audit report.
