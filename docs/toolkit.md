# Writing an agent

Start with examples/custom_agent.py. The image includes Python, NumPy, Pillow and the harness. To run your own script without model credentials:

```sh
docker run --rm --network none -v "$PWD/examples:/examples:ro" rjbench-public:v1.0 python /examples/custom_agent.py
```

Use rjb.make_tick for each row of buttons, movement and view angles. In tas.Toolkit, task_info describes the objective, map_entities lists triggers, trace tests collisions, render produces a camera view, simulate_batch tries candidate runs, and submit checks one official candidate twice. Probe starts can change the initial state for simulation only. See harness/tas.py for the complete API. Container results disappear on exit unless you mount a writable volume at /opt/rjbench/results.

## Custom suites

Copy suites/completion.json to suites/practice.json and add an "only" object mapping jump_beef to ["j01_02"]. Keep just the Beef jump file in jump_files and change the suite name and description. Add !suites/practice.json to .dockerignore, rerun setup and pass --suite practice. For a new map add a tasks/jump_NAME_full.json with its BSP path and SHA-256, plus a tasks/jumps/NAME.json. Set MAPS_DIR to the directory containing the map before setup.

Each jump needs a standing start, orientation, finish volume and course line. See harness/suite.py for alternative paths and teleport constraints. Validate the geometry in the image:

```sh
docker run --rm --network none rjbench-public:v1.0 python harness/suite.py check tasks/jumps/jump_beef.json
```

The optional reference-run check requires your own replay. Task expansion and official scoring work without it.
