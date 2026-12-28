# Early lessons, for review

Written by Haiku 5.5 from past bug fixes, before the full run. Links to the wiki are removed.

## python-on-whales (32 lessons)

### 2020-09-04 · `4f36386` · Fix bug that downloads the file multiple times.
- files: `python_on_whales/client_config.py`, `python_on_whales/download_binaries.py`
- root cause: `ClientConfig.client_binary_path` only checked for a system `docker` on PATH and otherwise called `download_docker_cli()` on every access where the path was not yet cached, so a previously downloaded binary in the cache was never reused and the file was fetched again. The cached location `DOCKER_BINARY_PATH` was not consulted before downloading.
- rule: In `ClientConfig.client_binary_path`, resolve the docker client in order: system `docker` via `shutil.which`, then an already-downloaded `DOCKER_BINARY_PATH` if it exists, and only then call `download_docker_cli()`.
- how it was fixed: Added an `elif DOCKER_BINARY_PATH.exists()` branch in `client_binary_path` that reuses the cached binary. Changed `download_docker_cli()` to return nothing, so the caller sets `self.client_binary_path = DOCKER_BINARY_PATH` after downloading.
- remember when: Bug reports that docker CLI binary is downloaded repeatedly, re-downloads on every run or command, or the cached docker-cli file is ignored by python-on-whales.

### 2020-10-02 · `4fcdb7c` · Some fixes here and there for swarm.
- files: `python_on_whales/__init__.py`, `python_on_whales/components/network.py`, `python_on_whales/components/stack.py`, `python_on_whales/components/swarm.py`, `python_on_whales/docker_client.py`
- root cause: The swarm CLI wrappers passed flag names that did not match the Docker CLI: `--advertize-addr` was misspelled, `--resolve_image` used an underscore instead of a hyphen, and `join-token` was called without `--quiet`, so the returned value was not a bare token.
- rule: Flag strings passed to `add_simple_arg` and `add_flag` in `SwarmCLI` (`init`, `join`, `join_token`) and `StackCLI.deploy` must exactly match the Docker CLI spelling, which uses hyphens, and any command whose return value is used as a bare token must include `--quiet`.
- how it was fixed: Correct the flag string in place inside the relevant method, e.g. `--advertise-addr` in `join` and `--resolve-image` in `deploy`, and add the new options (`--data-path-port`, `--listen-addr`) as `add_simple_arg` calls in `init`; for `join_token`, append `--quiet` to the `full_cmd` list before adding flags.
- remember when: A swarm init/join/join-token or stack deploy option is ignored or rejected by the Docker CLI with an unknown-flag error, or a join token call returns extra text instead of only the token.

### 2020-10-03 · `b4fc1e3` · Fix cirlcular dependencies. (#20) (#20)
- files: `python_on_whales/components/buildx.py`, `python_on_whales/components/container.py`, `python_on_whales/components/image.py`, `python_on_whales/components/network.py`, `python_on_whales/components/service.py`, `python_on_whales/components/volume.py`
- root cause: Modules under `python_on_whales/components/` imported each other's classes at module load (for example `container.py` importing `Image` from `.image` and `VolumeDefinition` from `.volume`), creating import cycles that fail at import time. Annotations were evaluated eagerly, so they forced those imports to resolve immediately.
- rule: Component modules in `python_on_whales/components/` must not import sibling component classes directly at module level; reference them through the module (`import python_on_whales.components.image`) and enable `from __future__ import annotations` so type hints are not evaluated at import time.
- how it was fixed: Add `from __future__ import annotations` at the top of each affected component module, replace `from .image import Image` and `from .volume import VolumeDefinition` with module imports, and qualify uses as `python_on_whales.components.image.Image` and `python_on_whales.components.volume.VolumeDefinition` in annotations and bodies, wrapping long annotations over multiple lines.
- remember when: An ImportError or circular import error appears when importing `python_on_whales` or a component such as `Container`, `Image`, `Network`, `Volume` or `Service`, or when adding a new cross-reference between component modules.

### 2020-10-06 · `67c8061` · Fix inspect in container.
- files: `python_on_whales/components/container.py`
- root cause: `ContainerCLI.inspect` assumed its argument was always a single reference string, so it could not accept multiple containers; a list passed in was wrapped whole into one `Container` object.
- rule: `ContainerCLI.inspect` in python_on_whales/components/container.py accepts either a single name/ID string or a list of them; when a list is given it must return a list of `Container` objects, not a single one.
- how it was fixed: Widen the parameter to `Union[str, List[str]]`, branch on `isinstance(x, list)` and return a list comprehension of `Container(self.client_config, reference)`, otherwise return one `Container`; update the docstring to describe both return shapes.
- remember when: A bug report says inspecting several containers at once fails, returns the wrong type, or a list passed to container inspect is not handled; also when adding multi-item support to other single-reference CLI methods.

### 2020-10-07 · `a704f57` · Small fix for docker run to see the pull.
- files: `python_on_whales/components/container.py`
- root cause: In `ContainerCLI.run` the non-detached branch calls the shared `run` helper with its default stderr capture, so the stderr output of the container, including Docker's pull progress, is captured and swallowed instead of reaching the user's terminal.
- rule: When a `ContainerCLI.run` call is not detached, the underlying `run` helper must be called with `capture_stderr=False` so that Docker's pull and progress output is streamed to the user rather than hidden.
- how it was fixed: In `python_on_whales/components/container.py`, the non-detached `return run(full_cmd)` was changed to `return run(full_cmd, capture_stderr=False)`, passing the keyword argument explicitly at the call site.
- remember when: A bug report says docker run from python-on-whales hides the image pull progress or other stderr output, or the output appears only after the command finishes.

### 2020-10-10 · `855551a` · Fix behavior when docker run has an error.
- files: `python_on_whales/components/container.py`, `python_on_whales/utils.py`
- root cause: `stream_stdout_and_stderr` never checked the subprocess exit code, so a failing `docker run` silently produced no exception, and stderr was streamed but not kept for error reporting. Also the command list was passed to Popen without converting its items to str, so non-string arguments could break.
- rule: Streaming helpers in `python_on_whales/utils.py` (`stream_stdout_and_stderr`) must wait for the process, check its exit code, and raise `DockerException` with the collected stderr when it is non-zero; commands must be converted to strings before being passed to Popen.
- how it was fixed: In `stream_stdout_and_stderr`, accumulate stderr lines into `full_stderr` while yielding, call `process.wait()` after the queue loop, and raise `DockerException(full_cmd, exit_code, stderr=full_stderr)` on non-zero exit; also normalize `full_cmd` with `list(map(str, ...))`. Type hints of `ContainerCLI.run` in `python_on_whales/components/container.py` were updated to accept `ValidImage`.
- remember when: A docker run (or other streamed docker command) fails but no exception is raised, or the error message/stderr is missing from the raised error, or a command argument that is not a string causes a Popen failure.

### 2020-10-18 · `27f05fa` · Added tests for bake and fix the build issue.
- files: `python_on_whales/components/buildx.py`
- root cause: The `bake` method in `BuildxCLI` required a `targets` argument with no default, and the build path depended on an iidfile temp-directory workaround for `load` that was fragile and commented out as a TODO for container drivers, so the image could not be reliably returned.
- rule: Optional-looking CLI wrappers in `BuildxCLI` (such as `bake` and `build`) should have defaults matching the underlying docker CLI behaviour, and image results should be obtained via `ImageCLI(self.client_config).inspect(...)` on a tag rather than by parsing an iidfile.
- how it was fixed: In `BuildxCLI.bake` the parameter was given a default of `[]`; in `BuildxCLI.build` a `return_image: bool = False` parameter was added, the iidfile/tempfile branch was removed, the command is always run once, and when `return_image` is set it raises `ValueError` if no tags are given and returns `ImageCLI(self.client_config).inspect(to_list(tags)[0])`.
- remember when: A bug report mentions `bake` failing with a missing argument, or `build` not returning an image, failing with `load` under a container driver, or the build helper's image return value being None.

### 2020-10-18 · `916a3b1` · Fix the volume copy.
- files: `python_on_whales/components/volume.py`
- root cause: The code assumed `buildx.build` returns an image object by default, but without `return_image=True` it returns nothing useful for the dummy image, so the later use of `dummy_image` fails.
- rule: When `BuildxCLI.build` is used and its returned image object is needed (for example in `VolumeCLI` copy logic), pass `return_image=True`; the default does not return an image.
- how it was fixed: In `python_on_whales/components/volume.py`, the call `buildx.build(...)` that creates the dummy image inside `VolumeCLI` was changed to add `return_image=True` as a keyword argument.
- remember when: Volume copy fails or misbehaves, a dummy image built for a volume is None or unusable, or code calling `buildx.build` gets no image back.

### 2020-10-21 · `ffcd6f6` · Fix a race condition in docker.container.list.
- files: `python_on_whales/components/container.py`
- root cause: `docker.container.list` built `Container` objects from ids returned by `docker container ls`, but without `is_immutable_id`, so each `Container` treated the id as a mutable reference and re-resolved it on attribute access; a container removed between listing and reading made those lookups fail.
- rule: Containers built from ids returned by a listing in `ContainerCLI.list` must be constructed with `is_immutable_id=True`, so their attributes are not re-read from a container that may have disappeared.
- how it was fixed: In `ContainerCLI.list`, pass `is_immutable_id=True` when constructing each `Container(self.client_config, x, ...)` from the output lines of `run(full_cmd)`.
- remember when: Bug reports of intermittent errors or missing-container failures when listing containers and then reading their attributes, especially race conditions with containers being stopped or removed during listing.

### 2020-11-08 · `59a95a1` · Fix a bug when loading the configuration of a buildkit container.
- files: `python_on_whales/components/container.py`
- root cause: The `ContainerHostConfig` model assumed fields like `port_bindings`, `dns`, `dns_options` and `dns_search` are always present in the Docker inspect JSON, but some containers (such as buildkit) return them as null or omit them.
- rule: Fields of the pydantic models in `python_on_whales/components/container.py` (e.g. `ContainerHostConfig`) must be typed `Optional[...]` when Docker may return null or leave them out of the inspect output.
- how it was fixed: Change the annotation of the affected field in `ContainerHostConfig` from a required type such as `Dict[str, Any]` or `List[str]` to `Optional[...]` with the same inner type, leaving the rest of the model untouched.
- remember when: Loading or inspecting a container configuration fails with a pydantic validation error about a None or missing value, especially for buildkit containers or containers with no port bindings or DNS settings.

### 2020-11-16 · `9baa098` · Fix environment variables propagation for buildx and stack. (#23) (#23)
- files: `python_on_whales/components/buildx.py`, `python_on_whales/components/stack.py`
- root cause: The code passed only the user-supplied variables dict as the subprocess environment, so the child docker process lost the inherited os.environ (PATH, DOCKER_HOST, etc.). In stack deploy, the env was built from read_env_files alone, dropping the process environment entirely.
- rule: When calling `run` with a custom `env`, the environment must start from `dict(os.environ)` and then be updated with the extra variables; never pass a bare dict of extra variables. This applies in `BuildxCLI.bake` and `StackCLI.deploy`.
- how it was fixed: Build `env = dict(os.environ)` before the call, then `env.update(...)` with the variables (for stack deploy, env files first, then `variables`), and pass that merged `env` to every `run(...)` call in the function.
- remember when: A docker buildx bake or docker stack deploy call fails to find docker, misses DOCKER_HOST or credentials, or otherwise ignores environment variables set in the calling shell.

### 2020-12-14 · `f8905b0` · Fix a bug in the buildx wrapper where it cannot get the image. (#36) (#36)
- files: `python_on_whales/components/buildx.py`
- root cause: The method selector `_method_to_get_image` returned bare strings ("tag" / "iidfile") while the caller compared against a different literal ("tags"), so the TAG branch never matched and the image lookup took the wrong path, failing to get the image.
- rule: In `BuildxCLI._method_to_get_image`, the returned strategy must be a `GetImageMethod` enum member, and every caller that branches on it (such as the build method in `BuildxCLI`) must compare against the enum member, not a string literal.
- how it was fixed: Added a `GetImageMethod` Enum (TAG, IIDFILE) in buildx.py, changed `_method_to_get_image` to return `GetImageMethod.IIDFILE` or `GetImageMethod.TAG`, and changed the caller's check to `== GetImageMethod.TAG`.
- remember when: A buildx build returns the wrong image or fails to retrieve the image, especially with non-docker drivers, or when a string-compared mode flag in python_on_whales buildx code never takes its branch.

### 2020-12-20 · `be42175` · Fix wrong type in post_binding. (#48) (#48)
- files: `python_on_whales/components/container.py`
- root cause: The `ContainerHostConfig` model typed `port_bindings` as an untyped `Dict[str, Any]` with a 'needs reworking' note, so the real shape of Docker's port binding data (a map to lists of host_ip/host_port objects, possibly null) was never modeled and was not validated.
- rule: Container inspect models in `python_on_whales/components/container.py` (such as `ContainerHostConfig`) should give nested Docker API fields concrete pydantic-style types, like a dedicated class (`PortBinding`) inside `Optional[Dict[str, Optional[List[...]]]]`, instead of `Any`.
- how it was fixed: Define a small `DockerCamelModel` subclass for the nested object (`PortBinding` with `host_ip: str` and `host_port: str`) above the containing config class, then replace the `Dict[str, Any]` annotation on the field with the nested generic type that allows None values.
- remember when: A container inspect or host config field such as port bindings has wrong or unparsed values, a type error when reading `port_bindings`, or a task asks to rework an `Any`-typed field in the container models.

### 2020-12-22 · `1d9b841` · setup.py Needs to Limit Python Support to >=3.7 (#54, #56)
- files: `setup.py`
- root cause: The `setup()` call in setup.py declared no Python version constraint, so installers would accept the package on unsupported Python versions (below 3.7 or 4.x and later).
- rule: Package metadata in setup.py must declare the supported interpreter range via `python_requires` in the `setup()` call; when adding or changing supported Python versions, update this constraint too.
- how it was fixed: Added a `python_requires=">=3.7, &lt;4"` keyword argument directly inside the `setup()` call in setup.py, next to `license`, leaving the rest of the arguments unchanged.
- remember when: Users report pip installing python-on-whales on an unsupported Python version, or install errors/incompatibility on old or new interpreters, or when reviewing packaging metadata in setup.py.

### 2020-12-23 · `cae57f8` · Fix docs generation by building the docs outside docker. (#57) (#57)
- files: `.github/workflows/gh-pages.yml`, `docker-bake.hcl`
- root cause: The docs build depended on a Docker buildx bake target (docker-bake.hcl using docs/Dockerfile) that produced the generated sources, so the docs pipeline was coupled to Docker and its environment rather than the project's own Python install and requirements.
- rule: Docs generation must run directly from the Python project: install `requirements.txt` and the package itself, then run `docs/autogen.py` to produce `docs/generated_sources` and `docs/mkdocs.yml`; do not reintroduce a Docker-based docs build.
- how it was fixed: In the `.github/workflows/gh-pages.yml` prepare step, replace `docker buildx bake docs` with a Python setup step (actions/setup-python 3.8), then `pip install keras-autodoc -r ./requirements.txt`, `pip install -e .`, and `python docs/autogen.py`, keeping the existing `mv` steps for generated sources and mkdocs.yml. The `docker-bake.hcl` file was deleted.
- remember when: The GitHub Pages / docs deployment workflow fails, the generated docs or generated_sources are missing, or someone asks to change how docs are built or why docker buildx bake is not used.

### 2021-01-04 · `186b8e6` · Pydantic Validation Failures (#78, #79)
- files: `python_on_whales/components/container.py`
- root cause: The `ContainerHostConfig` model declared `volumes_from` as a single optional string, but Docker's inspect JSON returns a list of container references under HostConfig.VolumesFrom, so pydantic validation failed on any container that had that field populated.
- rule: Pydantic models used to parse Docker inspect JSON, such as `ContainerHostConfig` in python_on_whales/components/container.py, must type fields to match the actual Docker API shape: list-valued fields like VolumesFrom must be `Optional[List[...]]`, not scalar types.
- how it was fixed: Changed the annotation of `volumes_from` in `ContainerHostConfig` from `Optional[str]` to `Optional[List[str]]`, keeping the same field name and the DockerCamelModel alias mapping.
- remember when: A pydantic ValidationError such as 'HostConfig -> VolumesFrom str type expected' or similar type_error when inspecting or listing containers, or when adding a new field parsed from docker inspect output that Docker returns as an array.

### 2021-01-05 · `6c37077` · Fix service json parsing for completed_at. (#83) (#83)
- files: `python_on_whales/components/service.py`
- root cause: The `ServiceUpdateStatus` model declared `completed_at` as a required non-optional string, but Docker omits or nulls this field while a service update is still in progress, so parsing the service JSON failed.
- rule: Fields in `DockerCamelModel` subclasses such as `ServiceUpdateStatus` in python_on_whales/components/service.py must be typed `Optional` when Docker may omit them or send null, such as while an operation is still running.
- how it was fixed: Change the annotation of the affected field in the component's model class to `Optional[str]` (here `completed_at: Optional[str]`) rather than adding special-case parsing code.
- remember when: Parsing a service or other Docker component JSON fails with a validation error about a missing or None timestamp field such as completed_at, especially for services with an update in progress.

### 2021-01-28 · `cba96c1` · Error when running container with detach=False (#112, #113)
- files: `python_on_whales/components/container.py`
- root cause: The `ContainerDeviceRequest` model assumed Docker always reports `DeviceIDs` as a list of strings, `count` as a string, and `Capabilities` as strings. When a container is started with `gpus=all`, Docker reports `DeviceIDs` as null and `Capabilities` as nested lists, so pydantic validation in `ContainerInspectResult` fails.
- rule: Models in `python_on_whales/components/container.py` that parse `docker inspect` JSON must match Docker's real output, including null values and nested lists; optional fields need `Optional[...]` with the correct alias, and types must not be guessed from one example.
- how it was fixed: In `ContainerDeviceRequest`, change `count` to `int`, make `device_ids` `Optional[List[str]]` with `pydantic.Field(alias="DeviceIDs")`, change `capabilities` to `List[Any]` and `options` to `Dict[str, str]`. Fix the field type in the model class, not in the parsing code.
- remember when: A container inspect or run fails with a pydantic ValidationError on HostConfig, DeviceRequests, DeviceIDs or Capabilities, for example when using gpus=all or detach=True with a GPU container.

### 2021-01-28 · `3b134a6` · Added a pretty error message when there is a bug parsing the json. (#114) (#114)
- files: `python_on_whales/client_config.py`
- root cause: `ReloadableObjectFromJson._fetch_and_parse_inspect_result` assumed the Docker daemon's inspect JSON always matches the pydantic models built by `_parse_json_object`. When it did not, the raw pydantic `ValidationError` surfaced with no way for the user to report the offending payload.
- rule: Parsing of Docker daemon JSON in `ReloadableObjectFromJson._fetch_and_parse_inspect_result` must wrap `_parse_json_object` failures so users get an actionable error; the raw JSON response must be preserved for bug reports.
- how it was fixed: Wrap the `_parse_json_object` call in try/except `pydantic.error_wrappers.ValidationError`, write the original `json_str` to a temp file via `tempfile.mkstemp`, and re-raise a custom `ParsingError` (defined in `client_config.py`) with an issue-reporting message using `raise ... from err`.
- remember when: A user reports a pydantic validation error or crash when inspecting or reloading Docker objects (containers, images, volumes, networks) with an unexpected JSON structure from the daemon, or when adding new parsing of daemon JSON in `ReloadableObjectFromJson` subclasses.

### 2021-02-02 · `1769727` · Fix two bugs. The anonymous volume wasn't remove and parsing json. (#121) (#121)
- files: `python_on_whales/components/container.py`, `python_on_whales/components/volume.py`
- root cause: The `Container` class assigned `self.remove = self.remove` in `__init__`, a no-op self-assignment that did nothing useful, and `__exit__` called `self.remove()` without `volumes=True`, so anonymous volumes of a container were left behind. Separately, `VolumeInspectResult.labels` was typed as a required `Dict[str, str]`, which fails to parse when Docker returns no labels.
- rule: When a `Container` is removed on context exit (`Container.__exit__`), pass `volumes=True` so anonymous volumes are removed too. Inspect-result models such as `VolumeInspectResult` must mark optional Docker fields like `labels` as `Optional`, since Docker JSON may omit them.
- how it was fixed: In `Container.__exit__`, change `self.remove()` to `self.remove(volumes=True)` and delete the stray `self.remove = self.remove` line from `Container.__init__`. In `volume.py`, change the field type to `labels: Optional[Dict[str, str]]` in `VolumeInspectResult`.
- remember when: A container's anonymous volumes remain after leaving a `with` block, or a volume inspect/parsing error occurs about missing or null labels in the JSON from docker volume inspect.

### 2021-02-09 · `061dcc6` · Fix a bug where we couldn't parse the service specs. (#126) (#126)
- files: `python_on_whales/components/service.py`
- root cause: The `EndpointPortConfig` model declared `published_port` as a required `int`, but Docker's service inspect output can omit or null it (e.g. for ports that are not published), so parsing service specs failed.
- rule: Fields in `EndpointPortConfig` (components/service.py) that Docker may omit or set to null must be typed `Optional[...]` in the pydantic-style DockerCamelModel, not as required values.
- how it was fixed: Changed the annotation of `published_port` in `EndpointPortConfig` from `int` to `Optional[int]`, a one-line type change in the model class rather than parsing code.
- remember when: Parsing service specs or service inspect output fails with a validation error about a missing or None port field, such as published port, in python_on_whales service objects.

### 2021-02-18 · `eae2eda` · ParsingError: There was an error parsing the json response from the Docker daemon (#131, #132)
- files: `python_on_whales/components/image.py`, `python_on_whales/components/network.py`, `python_on_whales/components/service.py`, `python_on_whales/components/task.py`
- root cause: The pydantic models parsing Docker daemon inspect JSON (`ServiceInspectResult`, `TaskInspectResult`, `ImageInspectResult`, `NetworkInspectResult`, and nested specs like `ChangeConfig`, `ContainerSpec`, `EndpointPortConfig`, `AssignedGenericResources`) declared many fields as required, but the daemon omits these keys when they are unset or the object is in a broken or partial state, so validation failed.
- rule: Every field in the inspect-result pydantic models in python_on_whales/components (service.py, task.py, image.py, network.py) must be Optional unless the Docker API always returns it; a field the daemon can omit must never be a bare required annotation.
- how it was fixed: Wrap the annotation in Optional[...] in the relevant DockerCamelModel class (e.g. `monitor: Optional[int]` in `ChangeConfig`, `exit_code: Optional[int]` in `ContainerStatus`), and widen the matching property return type (e.g. `Optional[Dict[str, str]]` on `Image.metadata`) so the public API matches.
- remember when: A ParsingError or pydantic ValidationError 'field required' is raised when calling stack services, stack ps, service/task/image/network inspect, especially for a stack with a failing or partially deployed service.

### 2021-02-19 · `d30d912` · docker.stack.ps: ValidationError (#134, #135)
- files: `python_on_whales/components/task.py`
- root cause: The `TaskInspectResult` pydantic model assumed every task has a `NodeID`, but a task that is not yet scheduled (e.g. Pending with 'no suitable node') has no node id in the inspect JSON, so parsing raised a ValidationError.
- rule: Fields in `TaskInspectResult` (components/task.py) must be declared Optional when Docker may omit them for tasks in certain states; do not assume all inspect output fields are always present.
- how it was fixed: Change the field type to `Optional[...]` while keeping the `pydantic.Field(alias=...)` mapping, e.g. `node_id: Optional[str] = pydantic.Field(alias="NodeID")`, in the `TaskInspectResult` model.
- remember when: A docker stack ps or task inspect call raises a pydantic ValidationError 'field required' for a task, especially for pending or unscheduled tasks with errors like 'no suitable node'.

### 2021-03-04 · `f60959b` · Fix bug when checking for the experimental message when there is no output.(#141) (#141)
- files: `python_on_whales/components/compose.py`
- root cause: The code assumed the compose command output always has at least one line, so it indexed `ids[0]` to check for the experimental warning; when the output is empty, `result.splitlines()` returns an empty list and the index raises IndexError.
- rule: In `ComposeCLI` parsing of command output (the code that splits `result` into `ids`), never index `ids[0]` without first checking that the list is non-empty, since docker compose may print nothing.
- how it was fixed: Guard the experimental-warning check with a length test before indexing, e.g. `if len(ids) > 0 and "experimental" in ids[0]:` followed by `ids.pop(0)`, in the same spot in python_on_whales/components/compose.py.
- remember when: A bug report mentions an IndexError or 'list index out of range' from compose commands, or a compose command that returns no output (such as listing containers with no matches) crashes while parsing results.

### 2021-04-19 · `28feb56` · ssh argument not working as expected (#157, #159)
- files: `python_on_whales/components/buildx/cli_wrapper.py`, `python_on_whales/components/stack/cli_wrapper.py`, `python_on_whales/utils.py`
- root cause: `utils.run` passed the caller's `env` dict straight to `subprocess.run`, and when it was non-empty it replaced the whole process environment, so variables like `SSH_AUTH_SOCK` were lost. Callers in `buildx` and `stack` had to re-merge `os.environ` themselves, and the `env == {}` check to pass `None` was the only inheritance path.
- rule: Environment variables passed to `run` in `python_on_whales/utils.py` are overrides only: the child process must always inherit `os.environ`, so new callers must not build an env dict from scratch or pass a bare dict that drops the inherited environment.
- how it was fixed: In `utils.run`, build `subprocess_env = dict(os.environ)` then `subprocess_env.update(env)`, add `DOCKER_CLI_EXPERIMENTAL` to that copy, and pass `env=subprocess_env`; remove the per-caller `os.environ` merging in `buildx/cli_wrapper.py` (`env = dict(variables)`) and `stack/cli_wrapper.py`.
- remember when: A docker subcommand fails with an env-dependent error such as SSH agent socket empty, missing credentials, or missing config even though the variable is set in the shell; or when adding a new subprocess call that passes an env argument.

### 2021-05-03 · `3f33bd2` · ParsingError: missing ImageRootFS.layers field (#162, #163)
- files: `python_on_whales/components/image/models.py`
- root cause: The `ImageRootFS` model assumed every image has a non-empty `layers` list in the docker inspect output. A `scratch`-based image reports no layers, so parsing the inspect JSON in `ImageInspectResult` failed validation.
- rule: Fields of the pydantic models in `python_on_whales/components/image/models.py` that mirror docker inspect JSON must be typed `Optional` when docker may omit or leave them empty, such as `ImageRootFS.layers` for images built from `scratch`.
- how it was fixed: Change the field annotation in the model class in `python_on_whales/components/image/models.py` to `Optional[List[str]]`, mirroring how `base_layer` is already declared as optional in `ImageRootFS`.
- remember when: Parsing an image inspect result fails with a pydantic ValidationError about a missing field, especially for images built FROM scratch or other images with no layers.

### 2021-05-27 · `796900b` · docker buildx command always fails in install check on Windows (#171, #173)
- files: `python_on_whales/download_binaries.py`, `python_on_whales/utils.py`
- root cause: The `install_buildx_if_needed` check ran `docker buildx` via `subprocess.run` with `env={"DOCKER_CLI_EXPERIMENTAL": "enabled"}`, which replaced the whole environment instead of extending it, so on Windows the probe failed (missing variables) and buildx was re-downloaded on every build step. The check also assumed buildx was absent from most Docker installs, which the docs contradict.
- rule: Subprocess environments in `run` must be built by copying `os.environ` and updating it, never by passing a fresh dict; and the library should not auto-download buildx, since `run` only sets `DOCKER_CLI_EXPERIMENTAL` for `buildx` commands and leaves installation to the user.
- how it was fixed: The fix removed the buildx probe and download path entirely: `install_buildx_if_needed` and `download_buildx` were deleted from `utils.py` and `download_binaries.py` along with `get_buildx_url` and `get_arch_for_buildx_url`, and `run` keeps only `subprocess_env["DOCKER_CLI_EXPERIMENTAL"] = "enabled"` for buildx calls.
- remember when: A bug report says 'docker buildx' fails or is re-downloaded on every build, buildx is reported missing on Windows, or the environment passed to a subprocess call drops variables like PATH or DOCKER_CLI_EXPERIMENTAL.

### 2021-05-28 · `f7e748b` · Error parsing extra_hosts (#175, #176)
- files: `python_on_whales/components/container/models.py`
- root cause: The `ContainerHostConfig` model assumed Docker returns `extra_hosts` as a mapping of host to IP, but the Docker API actually returns a list of `"host:ip"` strings, so parsing failed when a container defined extra hosts.
- rule: Fields of the `ContainerHostConfig` model in `python_on_whales/components/container/models.py` must match the raw JSON shape the Docker API returns; do not assume a dict where the API uses a list of strings.
- how it was fixed: Change the type annotation of the field in `ContainerHostConfig` to the real shape, here `extra_hosts: Optional[List[str]]` instead of `Optional[Dict[str, str]]`, leaving the rest of the model unchanged.
- remember when: Parsing errors or validation failures when inspecting or wrapping a container that has extra hosts, or other host-config fields that fail to parse in container models.

### 2021-07-01 · `cbe2040` · Fixed include of py.typed file (#193) (#193)
- files: `MANIFEST.in`
- root cause: The MANIFEST.in entry listed `py.typed` as a bare filename, which is not a valid include directive in MANIFEST.in, so the typing marker file was not packaged into the distribution.
- rule: Files to ship in the sdist must be declared in MANIFEST.in using a directive such as `global-include` with a glob pattern; a bare filename line is not a valid include for `py.typed`.
- how it was fixed: Replace the bare `py.typed` line in MANIFEST.in with a `global-include` pattern matching the file, following the existing `global-include *.txt` and `global-include *.md` lines.
- remember when: A typed package is missing its py.typed marker in a built or installed distribution, or type checkers ignore the package's inline type hints after packaging.

### 2021-07-07 · `555e95f` · Missing docker compose --env-file option (#196, #197)
- files: `python_on_whales/client_config.py`, `python_on_whales/docker_client.py`
- root cause: The compose command builder in `ClientConfig` only knew about `--file` options, so the `docker compose` invocation had no way to receive a custom env file path and always fell back to the default `./.env` lookup.
- rule: Compose CLI options must be carried as fields on `ClientConfig` and appended in `ClientConfig.docker_compose_cmd`; `DockerClient.__init__` must accept the same option and forward it into the `ClientConfig` it builds, and the option must be documented in the `DockerClient` docstring.
- how it was fixed: Added an `Optional[ValidPath]` field `compose_env_file` to `ClientConfig`, appended it in `docker_compose_cmd` with `base_cmd.add_simple_arg("--env-file", ...)`, then added the same keyword parameter to `DockerClient.__init__`, passed it through to the `ClientConfig` constructor, and documented it in the class docstring.
- remember when: A bug report says python-on-whales ignores a compose option such as a custom .env location, or a docker compose flag is missing from the generated command, or a new compose CLI flag needs to be exposed through DockerClient.

### 2021-07-08 · `ec34d86` · There was an error parsing the json response from the Docker daemon. (#190, #199)
- files: `python_on_whales/components/container/models.py`
- root cause: The pydantic models assumed every mount entry in the Docker daemon's inspect JSON carries a `source` string, but some mounts (e.g. tmpfs or certain volume types) omit it, so validation of `ContainerMount` and `Mount` failed and raised ParsingError.
- rule: Fields in the models `ContainerMount` and `Mount` (in python_on_whales/components/container/models.py) that the Docker daemon may omit must be declared Optional, not required, because a missing field makes pydantic parsing of the inspect result fail.
- how it was fixed: Change the field annotation from `source: str` to `source: Optional[str]` in the affected pydantic model classes in models.py so the container inspect JSON parses when the key is absent.
- remember when: A ParsingError or pydantic ValidationError 'field required' is raised while parsing a container inspect JSON response, especially for HostConfig -> Mounts or Mount entries, or when Docker output lacks an expected mount field.

### 2021-07-12 · `c67d637` · Make all fields optional when parsing the docker engine json responses (#205, #209)
- files: `python_on_whales/components/image/models.py`, `python_on_whales/components/network/models.py`, `python_on_whales/components/plugin/models.py`, `python_on_whales/components/secret/models.py`, `python_on_whales/components/service/models.py`, `python_on_whales/components/system/models.py`
- root cause: Pydantic models wrapping Docker Engine JSON declared fields as required or Optional without defaults, but the daemon omits some fields entirely, so parsing raised validation errors when a key was absent.
- rule: Every pydantic model in python_on_whales/components/*/models.py that wraps Docker JSON output (e.g. ImageInspectResult, NetworkInspectResult, PluginInspectResult, SecretInspectResult, ServiceInspectResult) must be decorated with `@all_fields_optional` from python_on_whales/utils.py, and fields should be declared with plain types, not Optional[...] annotations.
- how it was fixed: Import `all_fields_optional` alongside `DockerCamelModel` from python_on_whales.utils, add the `@all_fields_optional` decorator above each model class, and drop the `Optional[...]` wrappers and unused `Optional` imports from field annotations.
- remember when: A parsing or validation error occurs on a docker inspect/list JSON response because a key is missing, or when adding or editing a pydantic model that maps Docker engine JSON output.

## click (33 lessons)

### 2014-04-25 · `8ca33a9` · Correct fix for #20 (#20)
- files: `click.py`
- root cause: In `Argument.handle_parse_result` the `found` flag was computed as `not value`, which is inverted: it is True when no values were given, so the code treated missing arguments as found and skipped the envvar fallback, while real values were treated as not found.
- rule: In `Argument.handle_parse_result`, `found` must be truthy exactly when the parsed value is non-empty, so that the environment-variable fallback runs only when no command-line value was supplied; for nargs != 1 the fallback result must be wrapped in a tuple only when it is non-empty.
- how it was fixed: Changed `found = not value` to `found = value` in both the nargs &lt; 0 and fixed-nargs branches, and replaced `value = (value,)` with `value = value and (value,) or ()` in the `if not found:` block so an empty envvar result becomes an empty tuple.
- remember when: Click arguments with nargs set (including -1) return wrong values, ignore the envvar setting, or show empty or unexpected tuples when the argument is omitted or read from an environment variable.

### 2014-04-26 · `e7f6b38` · Fix Python 3 issue with errors arg on binary open_stream
- files: `click.py`
- root cause: The `open_stream` helper unconditionally passed the `errors` argument to the built-in `open` on Python 3 even when opening in binary mode, where `open` rejects `errors` with a ValueError. The code assumed `errors` was always safe to forward.
- rule: In `open_stream`, do not pass `errors` (or `encoding`) to `open` for binary modes; only forward text-only keyword arguments when they are actually set (encoding not None), and keep the Python 2 and Python 3 branches consistent.
- how it was fixed: Inside `open_stream` in click.py, branch on whether `encoding` is not None: pass `encoding=encoding, errors=errors` to `open` only in that branch, and fall back to a plain `open(filename, mode)` call otherwise.
- remember when: A bug report mentions a ValueError about binary mode and errors or encoding argument, or opening a file with a binary mode like 'rb' or 'wb' fails on Python 3 through click's file or stream handling.

### 2014-04-26 · `0a44670` · Make documentation invoke click and fix a bunch of issues
- files: `click.py`
- root cause: Prompt functions were hard-wired to `raw_input` and `getpass.getpass` inside `confirm` and `prompt`, so the doc tools and tests had no hook to replace them. Separately, `echo` assumed `file.encoding` always exists and is usable when encoding text under Python 2, which fails for file-like objects without that attribute.
- rule: Input prompts must go through the module-level `hidden_prompt_func` and `visible_prompt_func` in click.py, never call `raw_input` or `getpass.getpass` directly; `echo` must tolerate a missing or empty `file.encoding` by falling back to 'utf-8'.
- how it was fixed: Define the prompt callables as module-level globals near the top of click.py and reference them by name inside `confirm` and `prompt`'s `prompt_func`. In `echo`, encode with `getattr(file, 'encoding', None) or 'utf-8'` and errors='replace'.
- remember when: Bug reports about prompts not being overridable or mockable in documentation builds or tests, about `prompt` hiding input incorrectly, or about `echo` crashing with UnicodeEncodeError or AttributeError on Python 2 when writing to a redirected or custom stream.

### 2014-04-27 · `ded4bd5` · optparse optimizations break gettext (#38)
- files: `click/_optparse.py`
- root cause: The module temporarily set `sys.modules['gettext']` to None to block the stdlib import inside optparse, then only restored it when a saved `_gettext` existed. When gettext had never been imported, the None placeholder was left behind, so any later import of gettext by another library (e.g. ipdb) failed, because a None entry is not the same as an absent entry.
- rule: In `click/_optparse.py`, any temporary manipulation of `sys.modules` used to block an import must leave the module table exactly as it was: restore the previous module if one existed, otherwise delete the key with `del`, never leave it set to None.
- how it was fixed: Added an `else:` branch after the `if _gettext is not None:` restore check that runs `del sys.modules['gettext']`, so the placeholder is removed when gettext was not previously loaded.
- remember when: Import errors or failures in other libraries (such as ipdb or other gettext users) that appear only when click is imported first, or reports of 'gettext' being unavailable or None after importing click.

### 2014-04-27 · `8f7caca` · Some small fixes for problems
- files: `click/_optparse.py`, `click/core.py`
- root cause: `MultiCommand.list_commands` was defined without a `ctx` parameter, yet `_format_extra_help` called it in a context-aware way, and the code assumed every listed name resolves to a command via `get_command`, so a missing or None lookup could break help output.
- rule: `MultiCommand.list_commands(ctx)` must accept the context argument, and every subclass override such as `Group.list_commands` must use the same signature; callers in `_format_extra_help` must pass `ctx` and skip entries where `get_command(ctx, name)` returns None.
- how it was fixed: Changed the signature of `list_commands` in `MultiCommand` and `Group` to take `ctx`, updated `_format_extra_help` in `core.py` to call `self.list_commands(ctx)`, and added an `if cmd is None: continue` guard before reading `cmd.short_help`. The `_optparse.py` change re-exports `SUPPRESS_HELP` alongside `make_option`.
- remember when: Help or usage output crashes or shows wrong subcommands in a MultiCommand/Group, a TypeError about list_commands arguments appears, or a custom subclass overrides list_commands and its help listing breaks.

### 2014-05-01 · `083d566` · Fixed a bug that caused random prints
- files: `click/exceptions.py`, `click/helpers.py`
- root cause: `echo` treated a falsy message (such as None) as empty text but still wrote a newline, and `Abort` derived from KeyboardInterrupt, so internal abort signalling was caught as a real interrupt and printed stray output.
- rule: `echo` in click/helpers.py must only convert and write the message when `message is not None`, and internal signalling exceptions like `Abort` in click/exceptions.py must not subclass KeyboardInterrupt.
- how it was fixed: Change truthiness checks on optional arguments to explicit `is not None` checks in `echo`, and rebase `Abort` onto RuntimeError instead of KeyboardInterrupt in click/exceptions.py.
- remember when: Bug reports of random or unexpected blank lines or extra prints from click output, or click aborts being treated as Ctrl+C or KeyboardInterrupt.

### 2014-05-02 · `2ca87b3` · Fixed a bug with formatting for arguments
- files: `click/core.py`
- root cause: Usage line was built from the command's options metavar alone, and arguments were only appended to the parser's usage string in `Argument._add_to_parser`, so `Command.format_usage` and `Command._format_usage` never showed arguments and the help output depended on parser state.
- rule: The usage line must be assembled from `Command._collect_usage_pieces`, which every parameter contributes to via `Parameter.get_usage_pieces`; subclasses like `MultiCommand` extend it rather than overriding `_format_usage`, and `Argument._add_to_parser` must not touch usage text.
- how it was fixed: Add `get_usage_pieces(ctx)` to `Parameter` (default `[]`) and override it in `Argument` to return `[self.make_metavar()]`; make `Command._collect_usage_pieces` join the pieces, have `Command._format_usage` and `format_usage` call `formatter.write_usage(ctx.command_path, ' '.join(pieces))`, and have `MultiCommand._collect_usage_pieces` append `subcommand_metavar` to the base result.
- remember when: Usage line or help output is missing command arguments, shows wrong argument metavars, or the usage string is inconsistent between `format_usage` and `format_help`, especially for MultiCommand subcommand usage.

### 2014-05-02 · `40987c9` · Fixed a bug with empty help texts causing extra newlines
- files: `click/core.py`
- root cause: `Command._format_usage` unconditionally called `formatter.write_paragraph()` after writing the usage line, so when `self.help` or `self.epilog` was empty the paragraph break still emitted, leaving extra blank lines in the help output.
- rule: Paragraph separators written by the formatter must be emitted only when the section they precede is actually written; `write_paragraph()` belongs inside the `if self.help:` and `if self.epilog:` guards in `Command._format_help` and `Command._format_epilog`, not in `Command._format_usage`.
- how it was fixed: Removed the unconditional `formatter.write_paragraph()` from `Command._format_usage` and moved it inside the `if self.help:` block of `_format_help` and the `if self.epilog:` block of `_format_epilog`, just before the indented `write_text` call.
- remember when: Help or usage output has stray or extra blank lines, especially when a command has an empty help text or epilog; formatting spacing bugs in `Command` help rendering.

### 2014-05-02 · `a25bf13` · Help doesn't show up if help is a longer string? (#53)
- files: `click/core.py`, `click/utils.py`
- root cause: The default `short_help` in `Command.__init__` was derived by taking the first sentence of `help` and discarding it entirely (set to None) when it exceeded 45 characters, so long help text silently disappeared from the command listing.
- rule: Default `short_help` derived from `help` in `Command.__init__` must never be dropped for length; long text is shortened to a word-bounded truncation via `make_default_short_help` in `click/utils.py`, not replaced with None.
- how it was fixed: Moved the sentence-splitting and length logic into a new helper `make_default_short_help(help, max_length=45)` in `click/utils.py` that splits on whitespace, cuts at the first period, and appends '...' when the limit is hit; `Command.__init__` now just calls this helper.
- remember when: A command's help text is missing from the parent group's command listing when the help string is long, or the 'Commands:' section shows a bare command name with no description.

### 2014-05-06 · `e77783d` · Feature: override defaults from a config file (#42)
- files: `click/core.py`
- root cause: Parameter values were only read from parsed command-line options and environment variables; the Context had no notion of a external default source, so values from a config-like mapping could not be supplied for parameters.
- rule: Parameter.consume_value must resolve values in order: parsed opts first, then Context.lookup_default (via default_map), then value_from_envvar; new default sources should be plugged into this chain rather than handled ad hoc in commands.
- how it was fixed: Added a default_map argument to Context.__init__ and a Context.lookup_default(name) method that calls .get(name) and invokes callables; Command.make_context propagates the child's section from parent.default_map by info_name when no default_map is passed explicitly; Parameter.consume_value calls ctx.lookup_default when the opts value is None.
- remember when: A bug report or feature request asks for parameter defaults loaded from a config file, a dict, or a per-subcommand section, or says a configured default is ignored or not applied to a subcommand.

### 2014-05-06 · `c6d4143` · Fixed last broken commit
- files: `click/core.py`
- root cause: The option-name inference in `Option.__init__` assumed a plain string from `_cleanup_name`, which stripped leading prefix characters, and then sorted by `split_opt(x)[0]` on that string. This mixed up the prefix-length information that `split_opt` returns, so the chosen name could be the wrong declaration (e.g. a long option versus a short one).
- rule: In `Option.__init__`, option declarations must be parsed with `split_opt`, which returns a (prefix, name) tuple; the derived parameter name must be taken from the name element, and the sort must use the same tuple shape. Do not introduce a separate prefix-stripping helper like the removed `_cleanup_name`.
- how it was fixed: Removed `_cleanup_name` from click/core.py and used `split_opt(decl)` directly when building `possible_names`. The name is now chosen by sorting `possible_names` by `len(x[0])` and taking `possible_names[0][1]`, then replacing '-' with '_' and checking `isidentifier`.
- remember when: Option name is inferred wrongly from declarations like '--foo/--no-foo' or '-f --flag', the parameter gets an unexpected name, or a bug report mentions `_cleanup_name`, `split_opt`, or option name derivation in `Option.__init__`.

### 2014-05-06 · `fb7f674` · Fixed a bug with rewrapping of options.
- files: `click/formatting.py`
- root cause: `wrap_text` was called with a subsequent indent, but the help text's first line was already positioned by the caller, so the wrapped output did not line up with the option column; the wrapping and indentation logic in `HelpFormatter.write_dl` was coupled to `wrap_text`'s indent arguments in a way that broke on rewrap.
- rule: In `HelpFormatter.write_dl`, wrap option help text with `wrap_text` using only the width, then write the first line directly and indent every following line manually by `first_col + self.current_indent`; do not rely on `wrap_text`'s initial_indent/subsequent_indent arguments.
- how it was fixed: Inside `write_dl` in click/formatting.py, replaced the single `self.write(wrap_text(...))` call with `wrap_text(second, text_width).splitlines()`, wrote the first line plus newline, and looped over the remaining lines writing them with a `'%*s%s\n'` padded indent.
- remember when: Option or command help text is wrapped incorrectly, misaligned, or has bad indentation on continuation lines in `--help` output, or when changing how `HelpFormatter.write_dl` or `wrap_text` is used.

### 2014-05-06 · `4e2a329` · Fixed a bug with whitespace preservation.
- files: `click/formatting.py`
- root cause: In `wrap_text`, the paragraph indent was recomputed for every line, so the last line's indentation overwrote the first line's, and the indent was never reset between paragraphs; the code assumed one indent per paragraph and mishandled it.
- rule: In `wrap_text`, a paragraph's indentation is taken from its first line only and must be reset to None after each blank line, so that each paragraph is flushed with its own indent; lines after the first must not change it.
- how it was fixed: Initialise `indent` to None, set it only when it is None (from the first non-empty line, after stripping and measuring the difference), reset it to None on empty lines, and use `indent or 0` when appending to `p` in `_flush_par`.
- remember when: Bug reports about wrapped help text or docstring paragraphs losing or mis-applying indentation, whitespace not preserved in `wrap_text` output, or indentation bleeding from one paragraph into the next, including `\b` no-rewrap blocks.

### 2014-05-10 · `7ebd3b9` · Fixed a bug with forwarding and added a test
- files: `click/core.py`
- root cause: In `Context.forward`, the loop iterates over `self.params` (a dict keyed by parameter name), so `param` is already a name string; the code then indexed it again as if it were a Parameter object, mixing up the key and the value. The assumption that the loop variable was a parameter object with a `.name` attribute was wrong, so the membership checks and dict writes used the wrong thing.
- rule: In `Context.forward` (click/core.py), `self.params` is a dict mapping parameter names to values; iterate over its keys as names and use those names directly for membership checks against `kwargs` and for lookups into `self.params`.
- how it was fixed: Edited the loop body in `Context.forward` so every use of the loop variable is treated as a name: `if param in self.params and param not in kwargs:` then `kwargs[param] = self.params[param]`. Accompanied by a regression test for forwarding.
- remember when: Bug reports where forwarding parameters to another command via `Context.forward` or `Context.invoke` drops values, raises KeyError, or passes wrong arguments to a callback.

### 2014-05-10 · `d227e5e` · Delay resolve version
- files: `click/decorators.py`
- root cause: The version lookup in `version_option` ran eagerly when the decorator was applied, at import time, so pkg_resources could not yet see the installed distribution or the entry point, and the check raised RuntimeError too early. The lookup belonged at the time the option was actually invoked.
- rule: In `version_option`, the auto-detection of the version (via pkg_resources console_scripts entry points, keyed by the calling module name) must be deferred until the option callback runs, not performed while the decorator is being built.
- how it was fixed: The caller's module name is captured eagerly as `module`, and the pkg_resources search is moved inside the `decorator`/callback, assigning to a local `ver` that falls back to the explicit `version` and raises RuntimeError only when it is still None at callback time.
- remember when: Bug reports where `version_option()` raises 'Could not determine version' at import or startup, or where --version prints the wrong or missing version for a click command installed as a console script.

### 2014-05-11 · `4fd19ce` · File arguments documentation is confusing (#77)
- files: `click/parser.py`
- root cause: In `OptionParser._process_args_for_options` the long-option branch tested only that the first two characters were a valid prefix, so a bare `-` (length 1) whose slice `arg[0:2]` equals `-` was routed into `_process_long_opt` and rejected as an unknown option instead of being treated as a positional argument.
- rule: In `OptionParser._process_args_for_options`, a lone `-` must not be parsed as an option: the long-option branch needs a length check (arglen > 2) just as the short-option branch already requires arglen > 1, so `-` falls through as a positional value such as stdin/stdout for `click.File`.
- how it was fixed: Computed `arglen = len(arg)` once at the top of the loop, changed the long-option condition from `arg[0:2] in self._opt_prefixes` to `arg[:2] in self._opt_prefixes and arglen > 2`, and used `arglen` in the short-option check; added a test for the `-` argument.
- remember when: A user passes `-` as a file argument (stdin/stdout) and gets 'no such option: -' or 'Did you mean --help?', or a lone dash or single-character argument is wrongly parsed as an option by the command line parser.

### 2014-05-21 · `817ef38` · Multiple options passed via environment variables are split by character (#87)
- files: `click/core.py`, `click/types.py`
- root cause: Option.resolve_envvar_value returned the raw environment string even when the option has multiple=True, so the string was later iterated character by character. The code assumed envvar values were already a single scalar value and never produced a list for multiple options.
- rule: When an Option with multiple=True takes its value from an environment variable, the raw string must be split into a list before returning, using the parameter type's splitter (ParamType.split_envvar_value / envvar_list_splitter) in Option's envvar resolution path; never return the bare string for a multiple option.
- how it was fixed: In core.py Option's autoenv branch, read os.environ into rv and, if self.multiple, set rv = self.type.split_envvar_value(rv) before returning. In types.py add an envvar_list_splitter class attribute (None for whitespace, os.path.pathsep for File and Path) and a ParamType.split_envvar_value method that splits on that splitter, treating a missing value as empty.
- remember when: A bug report says an option with multiple=True or nargs collecting values gets split into single characters when set through an environment variable or auto_envvar_prefix, or a multiple option from an envvar behaves like a string instead of a tuple.

### 2014-05-23 · `50469da` · Fixed a bug that caused text files on 2.x to not accept bytestrings.
- files: `CHANGES`, `click/_compat.py`
- root cause: On Python 2, `io.TextIOWrapper` enforces text-only writes, so `_NonClosingTextIOWrapper` rejected native `str` (bytestring) input that Python 2 text streams normally accept. The wrapper assumed the io module's Python 3 text semantics apply to all Python 2 writes.
- rule: On Python 2, `_NonClosingTextIOWrapper` write paths (`write` and `writelines`) must coerce input to `unicode` before delegating to `io.TextIOWrapper`; the `PY2` flag in click/_compat.py gates this behavior.
- how it was fixed: Added `write` and `writelines` overrides inside `_NonClosingTextIOWrapper`, defined under `if PY2:`, that wrap arguments with `unicode(...)` before calling `io.TextIOWrapper.write`/`writelines`; also let `__init__` forward `**extra` kwargs, and moved the `PY2` definition to the top of click/_compat.py so it is available to the class body.
- remember when: Reports on Python 2 that writing a byte string or native str to a click text stream or wrapped stdout/stderr raises a TypeError or is rejected, or that click.echo or file writes fail only on 2.x.

### 2014-05-25 · `4e099e5` · Fixed a python 3 syntax error.
- files: `click/utils.py`
- root cause: The docstring of `get_app_dir` contains backslash sequences (such as a Windows path like `%APPDATA%\` or `\` escapes) in a plain string literal, which Python 3 rejects as an invalid escape sequence, causing a SyntaxError.
- rule: Docstrings in `click/utils.py` that contain backslashes (for example Windows paths in `get_app_dir`) must be raw strings, i.e. prefixed with `r`, so they compile under Python 3.
- how it was fixed: Add the `r` prefix to the opening triple quote of the affected docstring in `get_app_dir` (changing `"""` to `r"""`) and leave the text unchanged.
- remember when: A SyntaxError or 'invalid escape sequence' / 'unicodeescape' error is reported on import of click, or a docstring containing backslashes or Windows paths breaks compilation.

### 2014-05-28 · `e0486c6` · Fixed a bug with click.edit and None as text.
- files: `click/_termui_impl.py`
- root cause: `Editor.edit` assumed its `text` argument was always a string, so calling `text.endswith` on None raised an AttributeError before the temporary file was created.
- rule: `Editor.edit` in `click/_termui_impl.py` must accept None as text (meaning empty content); normalize the value to an empty string before any string method is called on it.
- how it was fixed: In `Editor.edit`, coerce the input with `text = text or ''` and guard the newline append with `if text and not text.endswith('\n')`, so an empty or None value yields an empty temp file without appending a newline.
- remember when: A bug report says click.edit crashes with AttributeError or NoneType errors, or when editing with no default text or a None value, or when the editor opens with an unexpected empty file.

### 2014-05-28 · `a6af25d` · Fixed a bug in argument handling
- files: `click/core.py`
- root cause: In `Argument.__init__`, when no default is given, the `required` flag was derived from `nargs` with a fallback of 0, so an argument without an explicit `nargs` was treated as not required. The default `nargs` for an argument is 1, so the fallback did not match the actual default.
- rule: When `Argument.__init__` infers `required` from `nargs` (and no default is set), the fallback for a missing `nargs` must equal the real default of one value, so that arguments without explicit `nargs` are required.
- how it was fixed: Changed the fallback in the `attrs.get('nargs', ...)` expression inside `Argument.__init__` in click/core.py from 0 to 1, keeping the same `> 0` comparison.
- remember when: An argument declared without an explicit nargs is unexpectedly optional or not reported as missing, or required-ness of click Arguments differs from the expected behavior.

### 2014-05-29 · `ae0572b` · Write argument errors to stderr (#103)
- files: `CHANGES`, `click/exceptions.py`
- root cause: ClickException.show and UsageError.show called echo without a file, so the message went to the default stdout. Also, the base show computed nothing with the file argument it accepted, and the stderr default was never applied to the base class path.
- rule: Error display in `ClickException.show` and `UsageError.show` must default `file` to the text stderr stream (via `get_text_stderr`) and pass that file to every `echo` call, so error output never lands on stdout.
- how it was fixed: Added `if file is None: file = get_text_stderr()` at the top of each `show` method in click/exceptions.py, imported `get_text_stderr` from `._compat`, and passed `file=file` to the echo call in `ClickException.show`.
- remember when: A bug report says error or usage messages print to stdout instead of stderr, or when adding a new exception whose show method prints a message.

### 2014-05-30 · `3d34ddf` · Fix editor failing with Python 3
- files: `click/_termui_impl.py`
- root cause: The editor code reads the temporary file in text mode with `open(name)`, which on Python 3 returns `str` rather than the bytes the surrounding logic expects, so decoding and comparison of the edited result break.
- rule: In `Editor` (click/_termui_impl.py), files read back after editing must be opened in binary mode ('rb') and handled as bytes, since the module must work on both Python 2 and Python 3.
- how it was fixed: Change the file read in `Editor` to `open(name, 'rb')` so `f.read()` returns bytes, keeping the rest of the read/mtime-check logic unchanged.
- remember when: Editor or prompt-edit fails or returns wrong content under Python 3, or a TypeError/UnicodeDecodeError appears when reading the edited temporary file in click's editor support.

### 2014-05-30 · `3982fbe` · Fixed some 3.x problems.
- files: `click/termui.py`, `examples/termui/termui.py`
- root cause: Inside the `click` package, `click/termui.py` imported its private implementation module with an absolute name `_termui_impl`, which fails on Python 3 (and in any non-top-level import context) because implicit relative imports no longer exist there.
- rule: Modules inside the `click` package must import sibling modules with explicit relative imports (for example `from ._termui_impl import ...`) in functions such as `launch` and `getchar` in `click/termui.py`, never with bare module names.
- how it was fixed: Add a leading dot to the module path of the in-function import in `click/termui.py` so it reads `from ._termui_impl import ...`; the lazy import shape inside the function is kept unchanged.
- remember when: Bug reports of ImportError or ModuleNotFoundError for `_termui_impl` on Python 3, or failures of `click.launch` or `click.getchar` on Python 3; also when a new lazy import is added inside a click module.

### 2014-05-30 · `9877d9a` · _tempfilepager typo (#107)
- files: `click/_termui_impl.py`
- root cause: `_tempfilepager` unpacked the result of `open_stream` by index `[1]`, which is the second return value (the close/flag element) rather than the file stream itself, so the code wrote text to the wrong object. The code assumed the stream was at index 1 when `open_stream` returns the stream first.
- rule: When `open_stream` is used in `_tempfilepager` (click/_termui_impl.py), take the file object at index `[0]` of its returned tuple; index `[1]` is the other return value and must not be used as the writable stream.
- how it was fixed: Change the subscript in the `with open_stream(filename, 'w')[...] as f:` line inside `_tempfilepager` from `[1]` to `[0]`, leaving the rest of the temp-file logic unchanged.
- remember when: Pager output is wrong or fails when paging through a temporary file, such as errors writing to a tempfile, AttributeError or unexpected object on write in the pager, or 'less'/pager command receiving empty or broken content on Windows or other non-tty paths.

### 2014-05-30 · `336e5e0` · Fixed a bug with the version flag introduced last commit.
- files: `click/decorators.py`
- root cause: The version_option callback in click/decorators.py had its early-return guard inverted, so it returned when the flag was set and ran when it was not, making --version behave wrongly.
- rule: Callbacks such as the one inside version_option in click/decorators.py must return early when the parameter value is falsy (flag not given) or when ctx.resilient_parsing is set, and only then print the version and exit.
- how it was fixed: Corrected the guard condition in the callback defined in version_option from `if value or ctx.resilient_parsing:` to `if not value or ctx.resilient_parsing:`, a one-line change inside the existing callback.
- remember when: The --version flag does nothing, prints when it was not requested, or exits at the wrong time; or a recently changed flag callback in click/decorators.py behaves inverted.

### 2014-05-30 · `1b9e2c0` · Fixed a bug with autowidth on progress bars.
- files: `click/_termui_impl.py`, `examples/termui/termui.py`
- root cause: When a progress bar is created with width=0 (autowidth), `ProgressBar.render_progress` builds the animated bar from `self.width`, which is 0 at that point, so the empty bar list has no slots and the fill index computed from `self.width` is out of range or meaningless. The code assumed `self.width` is always a positive number when the bar is not finished.
- rule: In `ProgressBar.render_progress` (click/_termui_impl.py), any computation sized by `self.width` must tolerate autowidth where `self.width` is 0; use `self.width or 1` for the empty-bar list and related index math.
- how it was fixed: Changed the unfinished-bar branch of `ProgressBar.render_progress` to build `bar = list(self.empty_char * (self.width or 1))`, falling back to 1 when width is 0, and added an autowidth example (`width=0`) to examples/termui/termui.py as a regression reference.
- remember when: A progress bar with autowidth (width=0) crashes, shows an IndexError, or renders incorrectly while it is still in progress, or any bug where click.progressbar with width=0 misbehaves before completion.

### 2014-06-04 · `264fa24` · add option for displaying full help when missing required args (#120)
- files: `CHANGES`, `click/core.py`, `click/types.py`
- root cause: The missing-value message in `Parameter.get_missing_message` only named the option, never the valid values, because the parameter type had no hook to contribute extra text about a missing value; `Choice` therefore could not tell users which choices were allowed.
- rule: Error text for a missing parameter is built in `Parameter.get_missing_message`, which now appends whatever `ParamType.get_missing_message(param)` returns; type-specific hints about missing values belong in that type hook, not in the parameter's generic message.
- how it was fixed: Add a `get_missing_message(self, param)` hook to the base `ParamType` in `click/types.py` that returns None by default, override it in `Choice` to return 'Choose from ...' with the choices joined, and in `Parameter.get_missing_message` in `click/core.py` append the non-empty result after two spaces; also note the change in CHANGES.
- remember when: A user reports that a missing required option error does not show the valid choices, or asks for extra hints in the 'Missing option' message, or a new ParamType needs to add guidance when its value is missing.

### 2014-06-05 · `fd401cd` · Automatically dedent help text of options? (#122)
- files: `click/decorators.py`
- root cause: The option help string passed to `option` is stored verbatim, so triple-quoted docstring-style indentation and blank-line padding leak into the rendered help. The code assumed help text was already clean single-line or pre-formatted, while `write_dl` only aligns the text and does not dedent it.
- rule: Help text supplied to `click.option` (the `help` attribute consumed by `Option`) must be normalized in `option` in click/decorators.py before the Option is created; do not rely on `write_dl` in the formatter to strip leading whitespace.
- how it was fixed: In the `decorator` inside `option` in click/decorators.py, when 'help' is in attrs, replace attrs['help'] with inspect.cleandoc(attrs['help']) before calling `_param_memo(f, Option(param_decls, **attrs))`.
- remember when: Option help text renders with extra indentation, leading spaces, or odd line breaks in --help output, especially when help is a multiline triple-quoted string.

### 2014-06-08 · `0135331` · Fixed the launch function on windows
- files: `CHANGES`, `click/_termui_impl.py`
- root cause: The Windows branch of `open_url` built an argument list and passed it to `subprocess.Popen`, but `start` is a cmd.exe builtin, not an executable, and the quoting of paths and the `/select,` argument was wrong for how Windows parses command lines. Also the URL was not stripped of double quotes before being embedded.
- rule: On Windows, `open_url` in `click/_termui_impl.py` must build a single command string for `os.system` (shell builtins like `start` and `explorer` need the shell), and any URL or path embedded in it must have double quotes removed first.
- how it was fixed: In the `sys.platform.startswith('win')` branch of `open_url`, replaced the argument list and `subprocess.Popen(args).wait()` with a formatted string passed to `os.system`, using `url.replace('"', '')` and an empty title argument `""` after `start` so the URL is not taken as the window title.
- remember when: Bug reports that `click.launch` or `open_url` fails, opens nothing, or misbehaves on Windows, especially with paths containing spaces, quoted paths, `locate=True`, or `wait=True`.

### 2014-06-10 · `2b08764` · complex example does not run under python 3 (#142)
- files: `examples/complex/complex/cli.py`
- root cause: In `ComplexCLI.get_command` the code called `name.encode('ascii', 'replace')` unconditionally, which returns bytes on Python 3 and cannot be concatenated with the str prefix 'complex.commands.cmd_', so the Python 3 path crashed while listing subcommands in the help output.
- rule: Code in `ComplexCLI.get_command` (examples/complex/complex/cli.py) must work on both Python 2 and Python 3; do not apply bytes-producing `encode` to command names unless running under Python 2, since str and bytes do not mix on Python 3.
- how it was fixed: Guard the Python 2-only conversion with `if sys.version_info[0] == 2:` and reassign `name = name.encode('ascii', 'replace')` only in that branch, then build the module name from the unchanged `name` in `__import__`.
- remember when: Traceback on Python 3 with a TypeError or bytes/str concatenation error inside a `get_command` or a help/command-listing call in the complex example, or any click example that encodes strings for Python 2 compatibility.

### 2014-06-13 · `8ff7d53` · Fixed an issue with custom types on Python 3.
- files: `CHANGES`, `click/types.py`
- root cause: The error path in `FuncParamType.convert` called the Python 2-only builtin `unicode()`, which does not exist on Python 3, so a failing custom function type raised NameError instead of the intended click usage error.
- rule: Code in `click/types.py` must not use Python 2-only builtins such as `unicode`; use the compatibility name `text_type` (and similar shims) so the same code runs on both Python 2 and Python 3.
- how it was fixed: Replace the bare `unicode(value)` call inside `FuncParamType.convert`'s except branch with `text_type(value)`, keeping the existing UnicodeError fallback and the `self.fail` call unchanged.
- remember when: A custom function type or click parameter conversion fails on Python 3 with a NameError (name 'unicode' is not defined) instead of a usage error, or any new code in click that references unicode, basestring or similar Python 2 names.

### 2014-06-26 · `924ea9d` · `click.progressbar` doesn't work in PyPy (#164)
- files: `click/_compat.py`
- root cause: The `_NonClosingTextIOWrapper` wrapper did not report the wrapped stream's tty status: on PyPy the io.TextIOWrapper's isatty() does not inherit from the underlying stream, so progress bar code that checks isatty() saw False and hid the bar.
- rule: In `_NonClosingTextIOWrapper` (click/_compat.py), any stream query that must reflect the underlying stream, such as isatty(), has to be delegated explicitly to the wrapped stream rather than relying on io.TextIOWrapper's inherited behavior, since PyPy does not forward it.
- how it was fixed: The wrapped stream is kept as `self._stream` in `__init__` (the same `_FixupStream` object passed to io.TextIOWrapper.__init__), and a method `isatty()` is added to `_NonClosingTextIOWrapper` that returns `self._stream.isatty()`.
- remember when: Progress bar not displayed or hidden on PyPy, isatty() returning False for a stream that is a terminal, or click.progressbar / termui output missing only under PyPy while CPython works.
