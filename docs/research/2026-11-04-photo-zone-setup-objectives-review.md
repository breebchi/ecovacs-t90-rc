# Review of the experiment setup against the intended feature

Date: 2026-11-04

## Verdict

The setup is a useful measurement control, but it does not yet test the central product hypothesis: a user can briefly establish alignment, photograph an ordinary floor area, draw a region, and have that region located reliably on the robot's map. Most of that hypothesis remains in later, unimplemented experiments.

The plan is explicit about these limits. The concern is the choice and ordering of experiments, not a claim that the agent misrepresented the kit as a finished feature. Keep the kit, shorten the initial manual-grid trial, and make reference-based map alignment plus a drawn region the next milestone.

Reviewed against the user's original workflow and subsequent dynamic-alignment ideas, the [research report](2026-11-04-photo-zone-localization.md), the [experiment plan](../superpowers/plans/2026-11-04-photo-zone-experiments.md), and the [runbook](../experiments/photo-zone/README.md). This is an objectives review, not a Goldfish review or another implementation audit.

## Objective coverage

| Intended result | What is actually ready | Assessment |
|---|---|---|
| Take a photo and draw a cleaning area on a phone | Phone photography followed by desktop marking of eight predefined points | Provides measurement input, not the intended interaction |
| Locate that area on the robot map | A fitted transformation into a manually measured local floor frame | Central map-alignment question remains open |
| Use a short, repeatable alignment step | Printed marker; no marker pose estimator or map registration | Physical aid prepared; method not yet testable |
| Move after alignment and still select accurately | Written paths and interruption cases; no AR capture harness | Dynamic workflow remains untested |
| Compare robot appearance, room guides, range and LiDAR ideas | Later protocols and prerequisites | Preserves alternatives, but cannot compare them yet |
| Clean a region containing the drawing with chosen settings | No polygon drawing, region command or coverage measurement | End-to-end feasibility remains open |
| Save zones, group them and schedule routines | Mentioned after later experiments | Deferred implementation is reasonable; their data needs should inform the capture prototype now |
| Use phone and browser without unnecessary duplicate apps | Existing kit runs locally on desktop; platform choice deferred | No evidence yet about the intended phone capture path |

## Findings

### 1. The first experiment bypasses the hardest alignment problem

E1 gives the system four manually identified points spread around a one-metre floor square. Those points already supply the floor geometry and reference frame that the proposed user experience must obtain from a brief view of a robot, dock or room feature.

That is a valid control for annotation and planar projection. It does not establish that a compact reference on the robot can locate a target elsewhere. Even a photograph taken three metres from the grid still tests points inside a large calibration square; it does not test a target three metres from a small reference. The printable marker is not used by the scorer.

**Change:** run a few manual-grid captures to verify the measurement process. Then implement one concrete reference route and predict independently measured floor points near and far from that reference. Keep the grid points for evaluation, but do not feed them to the reference-based estimator. This directly tests the research recommendation without committing to markers as a product requirement.

### 2. The dynamic test can miss errors at the moment the user draws

E3 emphasizes returning to a stationary reference and measuring endpoint error. A tracking system could be wrong at the target and recover when it sees the original reference again. A low return error would then conceal the error that actually affects the cleaning selection.

**Change:** measure selection error at independently surveyed targets along the path, while the original reference is out of view, before returning. Preserve the estimate used at capture time. Report return/recovery error separately; later corrections must not replace the original target estimate in the measurement record.

This is a methodological failure case, not a claim that a particular tracking implementation already behaves this way.

### 3. Point error and the 100 mm screen do not answer the coverage requirement

The user wants the cleaning region to contain the drawn region. E1 scores four interior points. It neither draws a region nor measures missed boundary portions or unwanted expansion. The plan correctly calls 100 mm provisional, but using it as the main continuation gate leaves the decision disconnected from the intended zone sizes.

For illustration, expanding a 20 cm square by 10 cm on every side creates a 40 cm square: four times the area. The same margin around a one-metre square adds 44% area. These are geometric examples, not measured error bounds; passing four point checks cannot justify either margin.

**Change:** add a drawn polygon and a preview of the proposed containing cleaning shape. Evaluate independently measured boundary points, missed selected area, extra area, and any intersections with forbidden regions. Specify illustrative small and large target sizes with the user before treating any numerical screen as a product gate. Point error remains a diagnostic metric.

### 4. Robot command feasibility is checked too late

The research identified a separate uncertainty: point cleaning does not establish support for an arbitrary containing region, or its cleaning settings. The plan leaves region capability work until E5, after map alignment and dynamic tracking.

**Change:** investigate region-command support and limits early, alongside the geometry work. Establish accepted shapes, minimum sizes, mode/detail controls and how completion is reported. This can begin with source/protocol inspection; it does not require immediately running physical cleaning tests. Retain the later physical-coverage stage.

Otherwise, a successful camera prototype could discover late that the available command cannot express the intended task without unacceptable extra cleaning.

### 5. The alternatives need explicit comparison and exit criteria

The plan mentions markerless robot features, wall/corner overlays, robot-camera access, LiDAR timing and range constraints. They are not yet operational comparisons. The strongest practical route may depend on which interfaces are actually available.

**Change:** use one shared set of independently measured target regions and compare methods on target error, false acceptance, alignment effort, repeat-session recovery and device requirements. Perform cheap prerequisite checks early: camera-frame access, usable scan timing, and a real source of electronic range. Stop a branch when a required interface is unavailable; do not build every alternative.

For the virtual-line idea, test alignment against a named physical wall/corner or robot feature. A line placed only in the phone's arbitrary local frame cannot independently verify robot-map alignment. Keep this limitation from the research visible in the experiment definition.

### 6. Persistent zones should influence the prototype before all sensing work finishes

Deferring production storage, grouping and scheduling is sensible. Making their design wait until E2/E3/E5 all pass is unnecessarily restrictive: a successful static-photo route might already support saved zones even if continuous AR tracking proves unsuitable.

**Change:** make the first mapped polygon carry map identity/frame, geometry, capture/alignment provenance and the proposed execution shape. Check conceptually that it can be reused from another client without the original phone session, and that remapping invalidates or requires revalidation of it. Then implement storage, groups and routines once the chosen capture route and robot execution are supported. Dynamic AR should be a gate only if the agreed user experience requires it.

## Recommended next milestone

The next milestone should be a small integrated experiment: **capture a photograph containing one known reference and a floor target; draw a polygon; show that polygon and its proposed cleaning envelope on the correct robot map; compare it with independently measured ground truth.** No robot movement is necessary for this milestone.

Use the current manual-grid tool to establish the control measurements. Choose one phone and one reference method, resolve camera calibration and reference-to-map registration, and preserve the exact image associated with the estimate. Then extend this same experiment to moving away from the reference and repeating the session.

In parallel with that experimental sequence, resolve the read-only feasibility questions about region commands and optional robot sensors. This prevents investment in a capture route whose result cannot be executed.

Keep the current separation between synthetic evidence, local-floor error, robot-map error and actual cleaning coverage. Keep independent check points, recording failures, private captures and the explicit absence of a final marker requirement. Those decisions follow the research and should survive any revision.

## Limits

This assessment compares the current artifacts with the conversation's objectives and earlier research; it does not repeat the literature search or add hardware evidence. No implementation or experiment-plan changes were made. The principal unresolved product choices remain acceptable setup effort, target phone support, smallest useful zone and tolerable extra cleaning.
