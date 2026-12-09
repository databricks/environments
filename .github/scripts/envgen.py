"""Core transformation: official requirements list -> uv pyproject.toml + pip constraints.txt.

The published Databricks environment package list (one ``name==version`` per line,
as found in the release-notes "Installed Python libraries" section) is not used
verbatim. A consistent set of rules is applied so the artifacts install cleanly on
a developer machine:

  * Names normalized   - lowercased, ``_``/``.`` -> ``-`` (Cython -> cython).
  * ``==`` -> ``~=``    - allow security/patch bumps within a minor.
  * connect-governed   - databricks-sdk, grpcio and grpcio-status are widened to
    widened              ``~=MAJOR.MINOR`` instead of the default single-patch pin,
                         because databricks-connect (installed from the dev group)
                         governs their versions and can require outside the runtime's
                         patch line. See ``req`` (CONNECT_GOVERNED) / issues #16,#19,#20.
  * Security floors    - a package whose runtime version is below its minimum safe
                         version is pinned to ``>=FLOOR,<NEXT_MAJOR`` instead. A
                         CA bundle (TRUST_STORES) is pinned to
                         ``>=max(VERSION, FLOOR)`` with no upper bound. See
                         SECURITY_FLOOR.
  * databricks-connect - pinned to ``~=MAJOR.MINOR.0`` and emitted into
                         ``[dependency-groups].dev`` of the pyproject (installed by
                         default under uv); omitted from constraints.txt so the pip
                         path is constraints-only.
  * Non-installable    - system/OS packages and the Spark client bundle that cannot
    packages dropped     be pip-installed locally or that ship vendored inside
                         setuptools (see DROP / DROP_PREFIX). py4j is kept; pyspark
                         is dropped so DB Connect supplies its own bundled build.
  * Local segments     - a PEP 440 local version segment (``+cu129`` / ``+cpu`` /
    stripped             ``+db1``) is stripped and the base release pinned
                         (``torch 2.9.0+cu129`` -> ``torch~=2.9.0``); ``~=`` is
                         invalid with a local segment and the build exists only
                         off-index, while its base is an ordinary PyPI release. See ``req``.
  * GPU-only dropped   - ``nvidia-*`` / ``cuda-*`` CUDA wheels and tooling, plus
                         triton, flash-attn, deepspeed, horovod and pynvml — all need
                         a GPU (and CUDA/MPI toolchain) a dev machine lacks (see
                         DROP / DROP_PREFIX).
  * Env-scoped drops   - a pin dropped for specific environments only (DROP_BY_ENV)
                         when its version has no wheel for that env's Python and no
                         in-range version does either — e.g. pandas 1.5.3 on the
                         Python 3.12 runtimes DBR 16.4 / serverless-v3 (issue #18).
  * requires-python    - taken from the runtime's Python version (major.minor).

This module is imported by ``sync.py`` (the weekly discovery + reconciliation Action).
"""
import re

# Present in the environment image but not wanted as a local constraint: system
# libs, the spark client, pip itself, and deps vendored inside setuptools.
DROP = {
    "pyspark", "dbus-python", "pygobject", "pip", "unattended-upgrades",
    # Ubuntu system packages carried in the image but not pip-installable. Named
    # explicitly so they stay dropped even though req() now strips local segments
    # (their +ubuntu / +build local builds would otherwise resurrect as a base pin).
    "python-apt", "distro-info",
    # setuptools-vendored
    "autocommand", "inflect", "typeguard", "backports-tarfile",
    "importlib-resources", "more-itertools",
    # GPU-only: need an NVIDIA GPU + CUDA toolchain a dev machine does not have.
    # (nvidia-* / cuda-* are dropped by prefix below.) horovod is the same class — a
    # source-only distribution needing MPI/NCCL + a compiler to build. pynvml is the
    # NVML binding (same as nvidia-ml-py); useless without a driver.
    "triton", "flash-attn", "deepspeed", "horovod", "pynvml",
}
DROP_PREFIX = (
    "jaraco-",        # jaraco.collections / jaraco.context / ... (setuptools-vendored)
    "nvidia-",        # nvidia-* CUDA wheels (and nvidia-ml-py): GPU tooling, no local use
    "cuda-",          # cuda-toolkit / cuda-bindings / cuda-pathfinder: CUDA tooling, GPU-only
)

# Environment-scoped drops: removed for the named environments only (DROP is global).
# pandas 1.5.3 has no cp312 wheel — pandas ships CPython 3.12 wheels only from 2.1.1 —
# so `uv sync` on a Python 3.12 runtime can't install it and falls back to a failing
# source build. DBR 16.1, 16.4 and serverless-v3 are the only 3.12 runtimes still pinned
# to pandas 1.5.x: 13.3/14.3/15.4 predate 3.12, and 17.3+ / serverless-v4+ already ship
# pandas 2.x (which has cp312 wheels). No in-range (~=1.5) version has a cp312 wheel,
# so the pin can't be salvaged by widening — it is dropped for just these envs, and
# pandas resolves to an installable version locally. See issue #18.
#
# Value = the version prefix that triggers the drop, so the exception is version-gated
# and self-expiring: if one of these runtimes is ever re-pinned to a cp312-wheel 2.x,
# the version no longer matches and the pin is kept rather than silently discarded.
DROP_BY_ENV = {
    # DBR 16.1 is an EoS line published from sync.DBR_EOS_PUBLISH; it too is Python 3.12
    # on pandas 1.5.3, so it carries the same drop.
    "16.1.x-scala2.12": {"pandas": "1.5."},
    "16.4.x-scala2.12": {"pandas": "1.5."},
    "16.4.x-cpu-ml-scala2.12": {"pandas": "1.5."},
    "16.4.x-gpu-ml-scala2.12": {"pandas": "1.5."},
    # DBR 16.4 also ships a Scala 2.13 image (same Python packages, so same pandas
    # 1.5.x-on-cp312 problem). Drop it for those envs too, keyed by their own names.
    "16.4.x-scala2.13": {"pandas": "1.5."},
    "16.4.x-cpu-ml-scala2.13": {"pandas": "1.5."},
    "16.4.x-gpu-ml-scala2.13": {"pandas": "1.5."},
    "serverless-v3": {"pandas": "1.5."},
}

# Packages whose exact version databricks-connect (installed from the dev group)
# governs, and can require outside the runtime's patch line. Their pin is widened to
# ~=MAJOR.MINOR so the runtime version stays the floor while databricks-connect's own
# metadata (and wheel availability) picks the version in-range. See req() / issue #16.
CONNECT_GOVERNED = {"databricks-sdk", "grpcio", "grpcio-status"}

# Minimum versions required for security, whatever the runtime lists. A runtime
# version below the floor is pinned to ``>=FLOOR,<NEXT_MAJOR``; at or above the floor
# the normal pin is kept. TRUST_STORES packages are the exception (see below).
#
# grpcio 1.84.1 requires Python >= 3.10. No Python 3.9 environment pins grpcio today.
# certifi 2026.10.19 is the first release without emSign ECC Root CA - G3. 2026.10.23
# also drops emSign Root CA - C1 and ECC Root CA - C3, which 2026.10.19 kept. Requires
# Python >= 3.7.
SECURITY_FLOOR = {"grpcio": "1.84.1", "certifi": "2026.10.23"}

# Floors that a SECURITY_FLOOR release itself requires, so runtimes listing an older
# version stay resolvable. grpcio 1.84.1 requires typing-extensions~=4.12, and DBR
# 13.3 to 16.4 and serverless-v1 to v3 list typing-extensions 4.3 to 4.11.
FLOOR_DEPENDENCIES = {"typing-extensions": "4.12"}

# CA bundles, pinned to ``>=max(VERSION, FLOOR)`` with no upper bound. A newer bundle is
# always at least as safe, and certifi is calendar-versioned, so <NEXT_MAJOR would shut
# out every release from the next January and ~= every release from the next month,
# including later root removals.
TRUST_STORES = {"certifi"}


def _release(version):
    """Leading numeric release of a version, as a tuple of ints ('1.84.1rc1' -> (1, 84, 1))."""
    return tuple(int(p) for p in re.match(r"\d+(?:\.\d+)*", version).group(0).split("."))


def norm(name):
    # Strip the '*' footnote marker the release-notes tables append to some package
    # names ('*' is not legal in a PEP 508 distribution name).
    return name.strip().lower().replace("*", "").strip().replace("_", "-").replace(".", "-")


def req(name, version):
    """Render one requirement. Compatible-release ``~=`` allows patch bumps.

    A PEP 440 local version segment (``+cpu`` / ``+cu118`` / ``+db1``) is stripped:
    ``~=`` is invalid with a local segment, and the segment names a build published
    only off-index (``download.pytorch.org``) or rebuilt inside the image, while its
    base release is an ordinary PyPI version. So the base is pinned instead
    (``torch 2.9.0+cu129`` -> ``torch~=2.9.0``, ``flask 1.1.2+db1`` -> ``flask~=1.1.2``).
    Ubuntu system builds like ``python-apt 2.7.7+ubuntu5.2`` would strip to a bogus
    PyPI pin, so those are dropped by name in ``DROP`` before reaching here.

    ``databricks-sdk``, ``grpcio`` and ``grpcio-status`` (CONNECT_GOVERNED) are a
    special case: they move in lockstep with ``databricks-connect``, which is installed
    from PyPI in the dev group and governs their versions — and its requirement can be
    *newer* than the version the release-notes "Installed Python libraries" table lists
    (e.g. DBR 18.2 lists ``databricks-sdk 0.67.0`` but ``databricks-connect~=18.2.0``
    requires ``databricks-sdk>=0.93,<1``; DBR 14.3 lists ``grpcio-status 1.48.1`` but
    connect requires ``grpcio-status>=1.56``). A single-patch-line pin (``~=0.67.0`` →
    ``>=0.67.0,<0.68``) then makes ``uv sync`` unresolvable, and an old patch line can
    also lack a wheel for the local platform (``grpcio 1.48.x`` has no macOS-arm64
    wheel). Widening to ``MAJOR.MINOR`` (``~=0.67`` → ``>=0.67,<1``) keeps the runtime's
    version as the floor while letting databricks-connect's metadata and wheel
    availability pick the exact version in-range. See issues #16, #19, #20.

    A package in ``SECURITY_FLOOR`` or ``FLOOR_DEPENDENCIES`` whose version is below
    its floor is rendered as ``>=FLOOR,<NEXT_MAJOR`` (``grpcio 1.60.0`` ->
    ``grpcio>=1.84.1,<2``, ``typing-extensions 4.4.0`` -> ``typing-extensions>=4.12,<5``).
    A ``TRUST_STORES`` package is rendered as ``>=max(VERSION, FLOOR)`` with no upper
    bound (``certifi 2021.10.8`` -> ``certifi>=2026.10.23``, ``certifi 2026.11.20`` ->
    ``certifi>=2026.11.20``).
    """
    version = version.split("+", 1)[0]
    floor = SECURITY_FLOOR.get(name) or FLOOR_DEPENDENCIES.get(name)
    below_floor = bool(floor) and _release(version) < _release(floor)
    if name in TRUST_STORES:
        return f"{name}>={floor if below_floor else version}"
    if below_floor:
        return f"{name}>={floor},<{_release(floor)[0] + 1}"
    if name in CONNECT_GOVERNED:
        version = ".".join(version.split(".")[:2])
    return f"{name}~={version}"


def parse_requirements(text):
    """Parse ``name==version`` lines into {normalized_name: version}."""
    pkgs = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;]+)", line)
        if m:
            pkgs[norm(m.group(1))] = m.group(2)
    return pkgs


def _filtered(pkgs, env_name=None):
    # Inclusion only: drop the global name-based DROP set and DROP_PREFIX, plus any
    # environment-scoped drops (DROP_BY_ENV) for env_name. A PEP 440 local version
    # segment is NOT a reason to drop — its base release is on PyPI — so those pins
    # are kept here and req() strips the segment when rendering.
    env_drop = DROP_BY_ENV.get(env_name, {})
    return {n: v for n, v in pkgs.items()
            if n not in DROP and not n.startswith(DROP_PREFIX)
            and not (n in env_drop and v.startswith(env_drop[n]))}


def dbconnect_pin(pkgs):
    """Return the dev-group databricks-connect requirement, or None.

    Serverless lists a concrete databricks-connect (e.g. '18.0.9'). The pin is by
    MAJOR.MINOR — ``~=MAJOR.MINOR.0`` (e.g. '18.0.9' -> ``databricks-connect~=18.0.0``,
    resolving ``>=18.0.0, <18.1``) — matching the minor series the constraint list was
    generated from. A broader major-only pin (``~=18.0``) allows newer minor releases
    whose bundled pyspark protobuf stubs may be incompatible with the pinned runtime
    libraries (protobuf, grpcio) in the constraint list.
    """
    v = pkgs.get("databricks-connect")
    if not v:
        return None
    return f"databricks-connect~={'.'.join(v.split('.')[:2])}.0"


def build_pyproject(pkgs, env_name, python_version, dbconnect=None):
    """Build the pyproject.toml text.

    ``dbconnect`` optionally overrides the dev-group databricks-connect pin with a
    ``MAJOR.MINOR`` string (e.g. "17.3"). Serverless pages list databricks-connect
    in the package set, so the default (derive from pkgs) works there. DBR pages do
    not list it — the matching version is the runtime version, passed in explicitly.
    """
    mm = ".".join(python_version.split(".")[:2])     # 3.12.3 -> 3.12
    body = {n: v for n, v in _filtered(pkgs, env_name).items() if n != "databricks-connect"}
    dev = f"databricks-connect~={dbconnect}.0" if dbconnect else dbconnect_pin(pkgs)
    project = "constraint-env-" + re.sub(r"[^a-z0-9]+", "-", env_name.lower()).strip("-")
    out = [
        f"# pyproject.toml file for Databricks {_label(env_name)}",
        "",
        "[project]",
        f'name = "{project}"',
        'version = "0.1.0"',
        f'requires-python = "=={mm}.*"',
        "",
        "[dependency-groups]",
        "dev = [",
        *([f'    "{dev}",'] if dev else []),
        "]",
        "",
        "[tool.uv]",
        "constraint-dependencies = [",
        *[f'    "{req(n, body[n])}",' for n in sorted(body)],
        "]",
    ]
    return "\n".join(out) + "\n"


def build_constraints(pkgs, env_name):
    body = {n: v for n, v in _filtered(pkgs, env_name).items() if n != "databricks-connect"}
    out = [f"# constraints.txt file for Databricks {_label(env_name)}", ""]
    out += [req(n, body[n]) for n in sorted(body)]
    return "\n".join(out) + "\n"


def _label(env_name):
    m = re.fullmatch(r"serverless-v(\d+)(-ml)?", env_name)
    if m:
        return f"Serverless environment version {m.group(1)}" + (" (ML)" if m.group(2) else "")
    # Point-release folders are '18.2.x-...'; umbrella LTS folders drop the minor
    # to match a cluster's spark_version ('19.x-...'). Match both.
    if re.match(r"\d+(\.\d+)?\.x", env_name):
        return f"Runtime {env_name}"
    return env_name.replace("-", " ")
