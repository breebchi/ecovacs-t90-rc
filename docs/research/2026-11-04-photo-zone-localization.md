# Locating photo-drawn cleaning zones on a robot map

* **Author:** Mahmoud Kraiem
* **Research date:** 2026-11-04
* **Status:** Evidence and candidate approaches for the EGM brainstorm; no product decision or Goldfish review yet.

The intended feature is to photograph floor space, draw an area, choose cleaning details, and start cleaning. The user can save the resulting zone, group zones, and schedule routines from a phone or browser. The commanded cleaning region should contain the selection, with any necessary expansion visible to the user.

The strongest first experiment is a brief alignment against a known physical reference, followed by phone motion tracking. Photographing the robot is a plausible way to obtain that reference. A calibrated marker on the robot or dock makes the experiment simpler; markerless recognition can be assessed against it later. Using a laser flash as an angular signal is physically plausible under additional conditions, but the reviewed evidence does not establish it for an ordinary phone and an unmodified T90.

## What actually needs to be known

The required output is a mapping from selected floor pixels to the robot's map. Precise phone location is one way to obtain it, but is not itself the goal. There are three useful routes:

1. Estimate the phone camera's position and orientation relative to the robot map, then intersect image rays with the floor.
2. Match known floor points directly between the photograph and the map. For an adequately flat floor, a perspective transformation can map between them without separately reporting phone position.
3. Draw on an image from a calibrated robot camera. Its relationship to the robot is fixed, so phone location is irrelevant.

The second route uses a planar homography. Four correctly matched floor points in a non-degenerate arrangement determine this transformation in the ideal model; extra points help detect mistakes. Lens distortion and points above the floor must be handled. Matching four arbitrary furniture corners does not establish a floor transformation. [OpenCV homography documentation](https://docs.opencv.org/4.x/d9/dab/tutorial_homography.html)

## Closest research and its limits

| Research | What it contributes | What it does not establish |
|---|---|---|
| **Virtual Borders**, Sprute, Tönnies and König; 2017 preprint / IROS 2018 | A Tango RGB-D tablet lets users define robot workspace boundaries through AR. It transforms floor selections into a robot map. | The visual map is manually aligned with the robot map. Its 15-person study reported 68.5% mean area overlap for AR; this is not a centimetre error or full-coverage guarantee. |
| **AprilTag**, Olson, ICRA 2011 | A printed target supplies identifiable geometry for camera-relative position and orientation. | Tag detection alone does not establish the target's placement on the robot map. |
| **DREAM: Camera-to-Robot Pose Estimation from a Single Image**, Lee et al., 2019 preprint | Known robot geometry and detected image keypoints can recover camera-to-robot pose. | The demonstrated robots are articulated manipulators, not round domestic vacuums; a vacuum-specific detector and validation would be needed. |
| **F³Loc**, Chen et al., CVPR 2024 | Combines individual and consecutive RGB views with filtering to localize within a floor plan. | A trained research pipeline is not evidence of dependable small-zone selection on household robot maps. |
| **PALMS+**, Cheng et al., 2025 preprint, accepted to WACV 2026 | Combines image-derived depth, camera poses and floor-plan matching; keeps alternative position/orientation hypotheses. | Its reported global localization results are far from a reliable small-patch guarantee. |
| **GALoc**, Han et al., September 2026 preprint | Uses gravity-aligned structural lines and junctions instead of learned depth to match images to floor plans. | Needs sufficient visible structure and accurate feature extraction; results do not establish readiness on T90 maps. |
| **HTC Vive: Analysis and Accuracy Improvement**, Borges et al., IROS 2018 | Demonstrates localization from timed optical sweeps and explains calibration and repeatability problems. | Uses synchronized beacons and dedicated photodiode trackers, not an ordinary phone observing a vacuum's laser. |

Sources: [Virtual Borders](https://arxiv.org/html/1709.00954v2), [AprilTag paper](https://april.eecs.umich.edu/papers/details.php?name=olson2011tags), [DREAM](https://arxiv.org/html/1911.09231v1), [F³Loc paper](https://openaccess.thecvf.com/content/CVPR2024/papers/Chen_F3Loc_Fusion_and_Filtering_for_Floorplan_Localization_CVPR_2024_paper.pdf), [PALMS+](https://arxiv.org/html/2511.09724v1), [GALoc](https://arxiv.org/abs/2609.08385), [Vive study](https://wp.isr.tecnico.ulisboa.pt/rventura/wp-content/papercite-data/pdf/rventura-iros18b.pdf).

One useful reality check: PALMS+ reports 30.4% of full-view estimates within 1 m and 30 degrees on its custom four-building dataset, rising to 38.0% with manually masked depth artifacts. These are results from its particular global-localization evaluation, not expected performance in this home. They nevertheless argue against assuming that an arbitrary room photograph already provides cleaning-grade coordinates. Its comparison also restricts F³Loc to its monocular component, so it is not a general ranking of complete systems. [PALMS+, Tables 1–2 and evaluation setup](https://arxiv.org/html/2511.09724v1)

## The distance-circle proposal

**Geometric assessment:** useful as a constraint, insufficient on its own.

If the robot's map position is known and the horizontal phone-to-robot distance is known, possible phone positions lie on a circle. Measurement uncertainty makes this a band. Walls, the selected room, and visibility can reject candidates, but often leave an arc or multiple possibilities. Wall constraints should be treated cautiously when the map is incomplete or represents furniture at a different height.

A measured straight-line distance is actually a sphere in 3D. We need the height difference to obtain the horizontal circle. For example, a 2 m straight-line distance and 1.2 m height difference imply a horizontal distance of 1.6 m, not 2 m. This is a geometry example, not a sensor measurement.

A photo gives the bearing toward the robot **relative to the camera**. If the camera's heading relative to the room is unknown, rotating the hypothetical phone position around the circle while turning the phone toward the robot preserves that observation. Merely putting the robot in the middle of the photo therefore does not remove the ambiguity.

The missing constraint could come from:

* Recognizing the robot's front and several identifiable points of known geometry, together with its reported map heading.
* Recognizing a known marker whose position and orientation relative to the robot or dock have been measured.
* Aligning to identified room geometry, such as a particular corner and wall direction.
* Taking additional observations from different measured positions, with sufficient motion to distinguish the remaining hypotheses.

The useful refinement is that **a calibrated view of a known object can provide both distance and orientation**. A separate distance sensor is then optional. Camera parameters, physical feature dimensions, and adequate visible geometry are required. A circular silhouette alone is weak evidence for yaw; an asymmetric target supplies the missing orientation cues. [OpenCV marker pose estimation](https://docs.opencv.org/4.x/d5/dae/tutorial_aruco_detection.html), [DREAM](https://arxiv.org/html/1911.09231v1)

If independent range is desired, UWB is a real implementation family. Apple's Nearby Interaction supports distance/direction with compatible devices and accessories. That requires a participating compatible peer; phone UWB does not make an arbitrary vacuum rangeable. Support on the user's robot has not been established. [Apple Nearby Interaction](https://developer.apple.com/documentation/nearbyinteraction/)

## Can the LiDAR flash or “click” supply the angle?

The laser-lighthouse research supports the underlying principle: a receiver detects a rotating beam at a known time, and calibrated sweep timing yields a direction. In the Vive system, synchronized sweeps, several receivers with known relative positions, and an IMU contribute to pose estimation. [Vive study](https://wp.isr.tecnico.ulisboa.pt/rventura/wp-content/papercite-data/pdf/rventura-iros18b.pdf)

Applying that idea to a vacuum would require establishing all of the following:

1. The exact emitter and scan pattern, including whether the observed light comes from navigation or obstacle sensing.
2. Detection by the selected phone camera at normal operating heights and lighting conditions.
3. A reference for scan phase and direction relative to the robot body.
4. Exposure/row timing and synchronization precise enough to turn detections into angles.
5. Fresh robot position and heading associated with the observation.
6. Enough additional geometry or range to recover position and orient the selected floor region.

**Derived timing example:** for a hypothetical scanner making 10 turns per second, one degree corresponds to approximately 0.278 ms. Simply identifying which 30 fps frame contains a flash is insufficient for that angular precision. Rolling-shutter information could offer finer timing, but would itself need calibration. These numbers are illustrative and are not T90 specifications.

A single unreferenced flash indicates that light was detected. It does not identify an absolute scan angle. An imaged reflection on a surface offers a different possibility—triangulation—but only after relating the camera ray to a known laser ray or plane. This again requires calibrated geometry. [Laser triangulation calibration documentation](https://evision.docs.alliedvision.com/en/latest/using/3d_processing/easy3dlaserline/calibration.html)

Phone infrared sensitivity varies, so visible artifacts on one camera cannot establish support across phones. [Sony infrared detection guidance](https://www.sony.com/electronics/support/accessories-remote-controls/articles/00025283)

I interpreted “click” as an optical detection event. If it means an audible mechanical click, that would also require a demonstrated relationship to scan phase and treatment of acoustic delay; no such relationship was established here.

**Assessment:** retain as a separate sensing experiment. The search found related optical tracking and calibration work, but did not establish a validated stock-phone/stock-T90 implementation. That is a search limitation, not proof that none exists. The earlier generic camera-damage warning also does not establish risk from this particular robot; emitter specifications would need to be checked before any deliberate direct-beam experiment.

## Aiming the phone at a known part of the room

This is viable if the reference supplies enough geometry. An instruction such as “look toward the kitchen” is too weak. A specific mapped corner, two identifiable nonparallel walls, or a calibrated dock target provides stronger constraints.

An overlay could ask the user to align drawn edges with actual wall-floor edges, or fit an outline to a known robot/dock. The alignment must account for distance and camera height as well as direction. One wall direction can help orient the view but still permits movement along the wall.

With a metric AR floor coordinate system already established, two distinct, correctly matched floor points can determine the planar rotation and translation into the robot map. A third point provides an independent consistency check. This is a geometric deduction, assuming a flat common floor, known scale, correct point correspondence and adequate separation between points.

For automated room recognition, F³Loc, PALMS+ and GALoc are relevant starting points. Their map-matching methods should initially propose and check alignments, with ambiguity exposed to the user. Matching an architectural floor plan to a photograph is also a different problem from matching a vacuum's partly clutter-derived map. [F³Loc](https://openaccess.thecvf.com/content/CVPR2024/papers/Chen_F3Loc_Fusion_and_Filtering_for_Floorplan_Localization_CVPR_2024_paper.pdf), [GALoc](https://arxiv.org/abs/2609.08385)

## Virtual lines and a repeatable, dynamic setup

Virtual lines are useful **guidance**, but cannot create their own map reference. Before alignment, the application could draw a stable line on its locally detected floor while still having no idea where that line lies on the robot map. Asking the user to stand there does not supply the missing connection. Their feet and phone camera also occupy different positions.

Three grounded uses of guides are worth testing:

* Fit an on-screen outline to the robot or dock, then verify several recognized points.
* Match an on-screen line and corner to a named physical wall/corner that is also identified on the map.
* After alignment, show where to move the **phone** for a better view, or use a second reference to check drift.

The user need not remain at the alignment position. An AR session combines camera observations and motion sensors to track subsequent movement. Crucially, the session's coordinates need an explicit link to the robot map: even ARKit's default gravity-aligned system starts at the device's initial position. [Apple world alignment](https://developer.apple.com/documentation/arkit/arconfiguration/worldalignment-swift.enum)

There is a smaller baseline before adding continuous tracking: include both the calibrated reference and the selected floor in one photograph. Given the reference's known relationship to the floor and map, that frame can supply the necessary geometry. The tradeoff is that the reference must remain visible near every target. This would test the core photo-selection idea before committing to a native AR component.

A candidate interaction is:

1. Aim at the stationary robot, dock, or established room reference.
2. Verify alignment and floor detection; show a map overlay against a second visible feature.
3. Move normally while the AR session tracks the camera.
4. Capture a frame and preserve its matching pose and floor data. Draw on that frozen frame.
5. Convert the selection to map coordinates and show the proposed cleaning region.
6. Reacquire a reference when tracking is lost or the validation error is too high.

ARCore supports ray intersections with detected planes and depth surfaces. Its instant-placement mode initially uses estimated depth and can revise the result, which makes that provisional geometry unsuitable for committing a cleaning target. Floor selection must also avoid treating a chair or tabletop hit as a floor point. [ARCore hit tests](https://developers.google.com/ar/develop/hit-test)

Later sessions can either reacquire the reference or attempt visual relocalization. ARKit can save world data and asks the user to revisit previously observed areas to restore it. This supports repeatability, not guaranteed recovery after furniture changes or remapping. [Apple saving and loading world data](https://developer.apple.com/documentation/ARKit/saving-and-loading-world-data)

## Using the robot's camera

This could simplify the coordinate problem substantially: present a robot-camera image, let the user select visible floor, and transform it through the camera's calibrated relationship to the robot and the robot's current map pose. The phone is just a display. The floor-plane transformation follows established camera geometry. [OpenCV homography documentation](https://docs.opencv.org/4.x/d9/dab/tutorial_homography.html)

The practical costs are a low viewpoint, occlusion, and poor geometry for distant floor near the horizon. A pixel there can correspond to a large range change. We also need accessible frames, camera parameters, camera-to-body mounting calibration, and a robot pose corresponding to the capture time. The robot may need to travel before the selected area is visible.

A second possibility is for the robot camera to see a known-size marker displayed on the phone, thereby locating the phone. That adds screen-scale, camera-access and timing requirements, and often requires turning the phone around before taking the floor photo. It is an alternative experiment, not the first choice.

Official T90 Pro documentation identifies an AIVI camera and laser navigation. The product specification lists Mini-ToF navigation and structured-light/RGB obstacle sensing. This is evidence of onboard sensors, not evidence that their frames, scan phase or calibration are exposed to our service. The exact user's model/region must be matched before relying on it. [Official T90 Pro EU manual, indexed sensor section](https://site-static.ecovacs.com/upload/file/support/2026/02/26/022121_6934%24T90PROOMNIInstructionManual-EU.pdf), [official product specifications](https://www.ecovacs.com/us/shop/deebot-robotic-vacuum-cleaner/deebot-t90-pro-omni)

## Phone browser versus installed app

Google documents ARCore-backed WebXR on supported Android devices in Chrome, including hit tests and anchors. Its comparison page also lists feature differences from native ARCore. This makes an Android browser prototype plausible, but does not establish feature parity across all phones. [WebXR platform](https://developers.google.com/ar/develop/webxr), [feature comparison](https://developers.google.com/ar/develop/webxr/arcore-comparison)

A browser-first fallback can use a frozen photo with explicit floor correspondences. A native capture component becomes attractive when continuous tracking, camera calibration access or repeatable world-map handling cannot be obtained reliably through target browsers. Zone storage, grouping and routine editing can still share the same service and web interface. The research does not yet justify creating two complete apps.

Phone access also needs a concrete deployment path. WebXR requires a secure browser context, while this checkout documents the gateway as loopback-only and unauthenticated. Opening its existing port to the LAN is not a complete phone-access design. [WebXR requirements](https://developers.google.com/ar/develop/webxr/requirements), [local README](../../README.md)

## Implications for coverage, saved zones and routines

“At least as large” should mean **contains the selected floor region**, not merely has equal or greater area. A larger rectangle in the wrong place fails that requirement.

The command region must include a measured allowance for mapping and selection error, and obey the robot's supported minimum dimensions and shapes. If only rectangles are supported, enclose the selected polygon and show the expansion. Uncertainty that leaves multiple possible rooms should trigger realignment, not an enormous bounding rectangle. No-go constraints and inaccessible floor prevent an unconditional physical-coverage promise.

As a scale illustration, a 3-degree angular error produces about 16 cm of lateral displacement at 3 m; 5 degrees gives about 26 cm. These are calculated geometric examples, not measured system errors. A margin must reflect translation, heading, floor estimation, robot-map error and drift together.

Save the accepted zone geometry in the robot map's coordinate frame, along with its map identity and relevant validity information. A photo may serve as a thumbnail or editing reference. Groups and routines should refer to these accepted zones, so routine execution does not require the phone or its AR session. A map replacement, moved reference, or changed coordinate frame requires revalidation; routine execution must not silently reinterpret old coordinates.

The application should distinguish an accepted region request, completed robot work, and evidence of actual coverage. A successful command acknowledgement or center-line trace is not proof that every selected patch was cleaned. These are design deductions for this feature, not claims established by the localization papers.

## What this checkout currently supports

Read-only inspection on 2026-11-04 found:

* One browser UI, plus a shared HTTP/WebSocket service and thin MCP client. [README](../../README.md)
* Canonical millimetre maps, explicit frame/revision context, and freshness-aware readings. [Architecture](../architecture.md)
* Map and pose capabilities, point cleaning, and separate point navigation. The current capability contract has no camera-frame or raw-LiDAR interface. [Capabilities](../../server/robot/capabilities.py)
* No typed arbitrary-zone cleaning entry point in the inspected capability contract. Historical protocol notes list `customArea` with unknown format. A point-cleaning command must not be assumed to cover an arbitrary drawn polygon. [Protocol notes](../protocol.md)
* Schedule and saved-plan capabilities are documented as reads. Creating zone groups and writing routines remain separate work. [Capabilities](../../server/robot/capabilities.py)

There are substantial pre-existing changes in this checkout. They were not modified, and no hardware call was made. These observations describe the inspected source, not a deployed or hardware-validated state.

## Experiments that would decide the approach

| Experiment | What to do | Evidence needed to continue |
|---|---|---|
| Reference-based baseline | Measure a marker's placement relative to a stationary robot/dock and compare mapped floor targets with independently measured targets. | Position and boundary errors across distances, view angles, lighting and repeated sessions; explicit rejection of bad estimates. |
| Dynamic capture | Align, walk to a target, freeze a frame, then return to the reference. Test tracking interruption and phone restarts. | Drift and recovery error, alignment time, and rate of confidently wrong alignments. |
| Markerless robot/room alignment | Fit robot features or room geometry using the same measured targets. | Performance relative to the marker baseline, including symmetric rooms and partly occluded robots. |
| Robot-camera alternative | First establish authorized frame access and calibration feasibility without movement. | Usable frame/pose timing, visible-floor extent and measured projection error. |
| LiDAR optical experiment | First identify emitter/scan properties and accessible timing; then assess detection and angle observability. | Repeatable angle estimates against independent reference angles, not merely visible flashes. |
| Zone execution | Separately establish supported region commands and cleaning footprints. | Requested containment and actual coverage, including mode/settings behavior and inaccessible regions. |

No numerical product acceptance threshold is set here: that depends on the smallest intended zone and how much extra cleaning is acceptable. The evidence should include boundary error and false acceptance, not just average phone-position error.

The recommendation is to validate the reference-plus-tracking baseline first, keeping markers as an experiment aid until their acceptability is discussed. Continue room recognition and optical ranging only if they improve the interaction without hiding uncertainty. Saving, grouping and scheduling zones can use a common map-based representation regardless of which capture method succeeds.

## Research boundaries

This was a targeted survey of primary papers, author materials and platform/vendor documentation, not an exhaustive systematic review. The WACV PDF fetch was blocked; PALMS+ details were checked in the authors' arXiv version. The full EU manual exceeded the browsing tool's size limit; only its indexed sensor passage was used. Some platform content was available through indexed text when its rendered page was inaccessible.

No phone/robot experiment, implementation, protocol commissioning or Goldfish review was performed. The remaining product questions include acceptable alignment effort, marker acceptance, target phone platforms, minimum zone size, tolerable expansion and the intended meaning of verified coverage.
