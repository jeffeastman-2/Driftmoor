# dJEPA creature and NPC integration

December 8, 2026 · Driftmoor proposal for a joint plan

Companion to [Integrating dJEPA creature control into Driftmoor](../../driftmoor-spider-ai/DRIFTMOOR_INTEGRATION.md) in the sibling spider checkout. This draft reflects Driftmoor `17722d1` and driftmoor-spider-ai `d3326e9`.

## Outcome

Use the learned spider controller to run creature turns without waiting on an LLM. Keep visible creature actions in the normal play session and establish a controller interface that can also drive non-verbal NPC behavior. Start with an opt-in male and female founding pair in a bounded Echoing Caverns encounter. Let the pair court, mate, and produce offspring through Driftmoor’s normal session, then use the session measurements to choose the next scale target.

The existing spider simulations provide the controller throughput benchmark. The reported workload is ten 1,000-round runs with populations exceeding 80 spiders. A one-turn Driftmoor probe of the authored giant spider intercepted four Ollama calls with responses stubbed out. Live provider latency was unmeasured. A production comparison needs to account for the cost of building observations, resolving actions, saving state, and delivering updates to the player.

## Repository ownership

| Owner | Work and deliverables |
| --- | --- |
| **driftmoor-spider-ai** | Own training, model architecture, feature encoding, learned inference, policy memory, and experiment runners. Release the controller used in the benchmark as an installable package. Supply compatible weights, versioned input and output definitions, sample observations and expected outcomes, and an offline benchmark invocation with checkpoint, profile, and seed provenance. |
| **Driftmoor** | Own authored controller selection, activation, initiative, clocks, private sensing, track-to-target resolution, geometry, action validation, combat, resources, persistence, and player-facing results. Build the game adapter and execute commands through the session. Port reusable sensory and body geometry selectively from the simulation worktree, adapting to current DB-backed content and combat. |
| **Joint** | Agree on observation units and cadence, track lifetime, command semantics, outcome feedback, supported model and schema versions, and acceptance fixtures. Run the same released controller in both hosts and explain discrepancies before changing model or game behavior. |

The simulation worktree remains the reference environment for reproducing experiment results. Driftmoor consumes a pinned optional package release and a separately identified model artifact, loaded in process. Configuration identifies the package release, checkpoint digest, feature schema, and controller profile. Shared weights can be loaded once per model. Each creature has its own controller memory and RNG state. A clean package installation should run inference without a sibling repository or experiment bootstrap.

## Host contract

1. Driftmoor builds an observation from the actor's own state and available sensory evidence at its initiative slot. The adapter supplies units, elapsed game time, action budget, clearance, previous action feedback, and the private tracks required by the release. It owns the mapping from opaque tracks to engine IDs. The spider package encodes those observations into the model's feature schema, including the current lifecycle model's 152-input ordering.
2. The controller returns one typed command and can update its own memory. The command carries a target track or movement parameters where needed. The host verifies current visibility and target life where required, as well as legal movement, reach, and facing. An attack that fails the reach check consumes the slot under the pilot rules and reports the rejected outcome.
3. Driftmoor applies the authoritative outcome once and returns typed feedback. The controlled turn uses deterministic narration and the existing result, ledger, checkpoint, and observer paths. The web client can render position and visible cues using the per-actor update hook. Model scores and private perception are available to diagnostics.
4. Save authoritative world state and the controller's versioned per-actor state at the same checkpoint boundary. Include the private track mapping, model and schema identifiers, recurrent state, feedback, and RNG state required for resume. Validate compatibility on load and surface an explicit error for an incompatible save. For an unsupported command during the pilot, record the rejection and return feedback without entering the LLM path.

## Implementation sequence

| Stage | Driftmoor deliverable | Spider project deliverable | Evidence to proceed |
| --- | --- | --- | --- |
| **1. Contract and packaging** | Define the typed action and result path and identify the sensing and body primitives needed. | Package benchmarked inference with explicit model loading, schema documentation, per-actor state APIs, and fixture observations. | Clean install loads the pinned checkpoint and reproduces fixture decisions and state restoration. |
| **2. Observation and action prerequisites** | Port the minimum private sensing and body geometry. Observe the authored spider passively in a real session. Add engine-owned wait, move, and stationary bite, exercised with a scripted test controller. | Compare Driftmoor observation captures with matching experiment fixtures. Identify where changed units, elapsed time, or behavior semantics require validation or retraining. | Occlusion and elevation fixtures preserve private perception. Blocking, facing, and reach work. A rejected bite leaves position and HP unchanged, and an admitted hit applies damage once. |
| **3. Learned founding-pair pilot** | Author a male and female with distinct identities and controller memories. Implement scene-scoped courtship, mating, egg sac state, and hatching. Register hatchlings with fresh controller state and admit them to initiative at the next round boundary. Run founders and offspring through normal session results with no provider calls. | Supply a learned release validated for mate seeking and courtship under the pilot profile. Provide a seed and conditions that reliably exercise mating and hatching, and report unsupported commands. | A seeded web session shows the pair mate and offspring enter play. Saving with an egg sac pending and resuming produces the same hatch once. Provider-call assertions cover founders and hatchlings, existing dialogue routes pass, and the benchmark reports time to the player's next prompt. |
| **4. Scale and lifecycle** | Stress-test fixed populations, then extend the founding-pair lifecycle with scene-scoped wrapping, feeding, web signals, and resource limits as the chosen policy requires. Use one authoritative needs clock and finite resources with explicit gameplay rates. | Validate learned behavior under the gameplay profile and reproduce the ten-seed ecology benchmark for comparison. | Turn latency holds at the agreed actor counts. Resource accounting, birth/death identity, and checkpoint continuation pass before running a growing-population trial in Driftmoor. |
| **5. Non-verbal NPC pilot** | Add one authored reaction such as turning toward a sound or stepping back. Define when it may change world state, when it is a presentation cue, and how it fits with dialogue. | Evaluate a learned NPC controller if an authored reaction supplies a testable baseline for behavior quality. | Visible cues appear in normal play, obey visibility and initiative, and preserve player-directed dialogue. |

## Performance comparison

- **Controller benchmark.** Reproduce the simulation workload with the pinned release. Record wall time, actor decisions, peak population per seed, command mix, machine, and checkpoint. Take the exact seeds and profile from the experiment record.
- **Driftmoor scaling.** Use explicitly seeded, fixed actor counts up through 80 in an isolated scene. Report controller time and total session time per actor and round, plus actual actor decisions. Once the founding-pair pilot and the required ecology services are in place, run the growing-population comparison with documented clock, needs, and spawn rules.
- **Player-facing benchmark.** Compare the current provider-backed spider, the scripted test controller, and the released learned controller in the same encounter. Record warm and cold runs, provider call counts, time from input to the first visible result, and median and tail time until the next actionable prompt. Break out sensing, inference, resolution, persistence, and browser delivery. Report live provider timings only from a reachable, identified provider.

## Decisions for the joint plan

- **Pilot checkpoint and commands.** The first learned release needs to support courtship through successful hatching in Driftmoor. Decide which feeding, wrapping, and web-signal capabilities the checkpoint needs to reach that outcome under the pilot profile. Agree on founding hunger, mating eligibility, egg-sac timing, and hatchling placement and initial needs. Use a seeded reproduction case for acceptance and record outcomes across other seeds, including pairs that fail to establish.
- **Timing and geometry.** Agree on how the experiment's six-second rounds map to Driftmoor's exploration and combat cadence, including cooldowns, movement budget, and hunger features. Confirm minimum 3D sensing and body geometry for the authored ceiling ambush or choose an explicitly bounded pilot setup.
- **Distribution and saves.** Choose where release packages and weights live, how Driftmoor pins them, and which state migrations each project owns. Agree on exact-resume fixtures and behavior when a configured release or checkpoint is unavailable.
- **Activation and latency targets.** Choose the authored trigger for the pilot and the player-facing latency target after measuring the baseline. Agree on the actor counts and observer update cadence required for the next milestone.
