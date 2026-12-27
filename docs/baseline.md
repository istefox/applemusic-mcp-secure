# Isolated test environment and reference baseline

How to build a disposable macOS VM for this repository, run the simulated test suite in it with the network blocked, and compare the result with the reference values recorded here. Nothing in this procedure needs an Apple Account, a browser session, or anything from the host's Keychain.

## Reference

| Item | Value |
| --- | --- |
| Source commit | `841c964698dbe45b09bb08d516f0b62677f8bcc3` |
| Package version | 0.25.1 |
| Guest system | macOS 27.3 (26C62), arm64, 4 CPUs, 8 GB RAM |
| VM image | `ghcr.io/cirruslabs/macos-golden-gate-base@sha256:c0d35e8553bbf76548ee27eaf7399b87520ce9774c21d1872cfac3c41dee79f6` |
| Tart on the host | 2.43.0 |
| uv | 0.14.0, archive SHA-256 `9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1` |
| Python | 3.12.13, installed by uv |
| Packages | exactly `uv.lock`, all extras; the lock file is not changed by the install |

Everything here was recorded on macOS with Python 3.12 only. Other systems and Python versions are not covered by these values.

The server start and read call sections under [Observed behaviour](#observed-behaviour) were recorded at the previous reference commit, `206ec07`, and were not repeated. Every other value is from the source commit above.

## Rules

- `TEST_API` and `TEST_UI` are never set. They enable tests that use a real account and real apps.
- The guest network is open only during step 3. Everything after it runs with outgoing traffic blocked.
- Do not sign in to anything in the guest, and do not copy credentials into it.
- Do not grant the guest's automation or accessibility prompts.

## Create the environment

Run every block on the host, from the root of a clone of this repository, in the same `zsh` terminal. Needed: an Apple silicon Mac, [Tart](https://tart.run), and about 50 GB of free disk space. macOS allows two running macOS VMs at a time.

### 1. Create and start the VM

```zsh
VM=am-baseline
BASE_COMMIT=841c964
tart clone ghcr.io/cirruslabs/macos-golden-gate-base@sha256:c0d35e8553bbf76548ee27eaf7399b87520ce9774c21d1872cfac3c41dee79f6 "$VM"
nohup tart run --no-graphics --no-audio --no-clipboard "$VM" >/dev/null 2>&1 &
until tart exec "$VM" /usr/bin/true 2>/dev/null; do sleep 2; done
```

Set `VM` to any name that `tart list` does not show yet. `tart exec` runs commands in the guest without using its network, so it keeps working after step 4.

### 2. Copy the source

```zsh
git archive --format=tar "$BASE_COMMIT" | tart exec -i "$VM" /bin/zsh -c 'mkdir -p ~/am/src && tar xf - -C ~/am/src'
```

### 3. Install the tools and the locked packages

```zsh
tart exec -i "$VM" /bin/zsh -c 'cat > ~/am/setup.sh && zsh ~/am/setup.sh' <<'EOF_SETUP'
# Runs in the guest with the network open. Installs uv, Python and the locked packages.
set -eu
UV_VERSION=0.14.0
UV_SHA256=9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1
PYTHON_VERSION=3.12.13
UV_TGZ=uv-aarch64-apple-darwin.tar.gz

mkdir -p ~/am/bin ~/am/download
cd ~/am/download
curl -fsSLO "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$UV_TGZ"
echo "$UV_SHA256  $UV_TGZ" | shasum -a 256 -c -
tar xzf "$UV_TGZ" --strip-components 1 -C ~/am/bin
export PATH=~/am/bin:$PATH
uv --version

cd ~/am/src
shasum -a 256 uv.lock > ~/am/uv.lock.sha256
uv python install --no-bin "$PYTHON_VERSION"
uv sync --locked --all-extras --dev --managed-python --python "$PYTHON_VERSION"
shasum -a 256 -c ~/am/uv.lock.sha256
uv run --offline --locked python --version
EOF_SETUP
```

The last lines must be `uv.lock: OK` and `Python 3.12.13`. No browser is downloaded.

### 4. Block the network

```zsh
tart exec -i "$VM" /bin/zsh -c 'cat > ~/am/net.sh && zsh ~/am/net.sh block && zsh ~/am/net.sh check' <<'EOF_NET'
# Usage: net.sh block | open | check
# pf does not survive a reboot: run "block" and "check" again after every start.
set -eu
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
case "$1" in
  block)
    sudo ifconfig pflog0 create 2>/dev/null || true
    sudo ifconfig pflog0 up
    printf 'set skip on lo0\nblock drop in log all\nblock return out log all\n' | sudo pfctl -q -f -
    sudo pfctl -q -e 2>/dev/null || true
    sudo pfctl -q -F states
    ;;
  open)
    sudo pfctl -q -d
    ;;
  check)
    # Exit 0 only when an outgoing connection by address and one by name both fail.
    sudo pfctl -s info 2>/dev/null | grep -q '^Status: Enabled' || { echo "pf is off"; exit 1; }
    for url in http://1.1.1.1 https://pypi.org; do
      if /usr/bin/curl -s -m 5 -o /dev/null "$url"; then echo "NOT BLOCKED: $url"; exit 1; fi
      echo "blocked: $url"
    done
    ;;
  *) echo "usage: net.sh block|open|check"; exit 2 ;;
esac
EOF_NET
```

Expected: exit code 0 and two lines that start with `blocked:`. The note from `pfctl` about flushing rules is normal. The block does not survive a restart of the VM: after every start, run `tart exec "$VM" /bin/zsh -c 'zsh ~/am/net.sh block && zsh ~/am/net.sh check'` before anything else.

## Run the checks

### Test suite

Run it twice, one run after the other, with nothing else running in the guest. A run takes about three and a half minutes.

```zsh
for run in 1 2; do
  tart exec "$VM" /bin/zsh -c 'cd ~/am/src && export PATH=~/am/bin:$PATH UV_OFFLINE=1 UV_LOCKED=1 && unset TEST_API TEST_UI && zsh ~/am/net.sh check && uv run pytest tests/ -q -rs --cov=applemusic_mcp --cov-report=term-missing' > "suite-$run.txt"
  echo "exit code: $?"
  grep -E '^TOTAL|^SKIPPED|passed|failed' "suite-$run.txt"
done
```

| Result | Run 1 | Run 2 |
| --- | --- | --- |
| Exit code | 0 | 0 |
| Passed | 3110 | 3110 |
| Skipped | 3 | 3 |
| Deselected | 60 | 60 |
| Failed | 0 | 0 |
| Coverage | 96% (10071 statements, 439 missed) | 96% (10071 statements, 439 missed) |
| Duration | 220 s | 223 s |

The coverage table is the same in both runs, file by file and line by line. Durations vary and are not part of the comparison.

Skipped tests, all in `tests/test_applescript.py`: lines 1915, 1929 and 1938. Reason given by the suite: "UI tests require Music.app visible. Run with TEST_UI=1".

The 60 deselected tests carry the `slow`, `ui` or `ui_live` markers, which the pytest options in `pyproject.toml` leave out.

### Version, lint and format checks

```zsh
for check in 'python scripts/check_versions.py' 'ruff check .' 'black --check .'; do
  tart exec "$VM" /bin/zsh -c "cd ~/am/src && export PATH=~/am/bin:\$PATH UV_OFFLINE=1 UV_LOCKED=1 && uv run $check" 2>&1 | tail -2
  echo "$check, exit code: ${pipestatus[1]}"
done
```

| Check | Exit code | Result |
| --- | --- | --- |
| `scripts/check_versions.py` | 0 | all version numbers agree on 0.25.1 |
| `ruff check .` | 1 | 269 errors |
| `black --check .` | 1 | 30 files would be reformatted, 43 unchanged |

These are the values of the source commit, recorded as they are.

### Tool inventory

[`baseline/tool-inventory.json`](baseline/tool-inventory.json) lists the tools, parameters and annotations that an MCP client is offered in seven configurations: each permission level, `music` and `api` with `--allow-ui`, and no level at all. `configurations` maps each tool to the short hash of its definition, and `definitions` holds the full text once. The file has sorted keys and no dates or paths.

Capture it again and compare:

```zsh
tart exec -i "$VM" /bin/zsh -c 'cat > ~/am/inventory.py' <<'EOF_INVENTORY'
"""Record the tools an MCP client is offered at each permission level.

Usage: python inventory.py OUTPUT.json

Starts the real server over stdio, once per configuration, with an empty
APPLEMUSIC_MCP_HOME. Only the MCP handshake and the tool listing are sent.
Output is sorted JSON without dates or paths, so two captures can be compared
with diff. Each definition is stored once and referenced by a short hash.
"""

import asyncio
import hashlib
import importlib.metadata
import json
import os
import pathlib
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# The same seven configurations as tests/test_level_exposure.py.
CONFIGURATIONS = [
    ["--level", "music"],
    ["--level", "music", "--allow-ui"],
    ["--level", "api"],
    ["--level", "api", "--allow-ui"],
    ["--level", "web"],
    ["--level", "full"],
    [],
]


async def list_tools(args: list[str], home: str) -> tuple[str, list[dict]]:
    """Return the protocol version and the tool definitions offered with ``args``."""
    env = {**os.environ, "APPLEMUSIC_MCP_HOME": home}
    for name in ("APPLEMUSIC_LEVEL", "APPLEMUSIC_ALLOW_UI"):
        env.pop(name, None)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "applemusic_mcp", "serve", *args], env=env
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = (await session.list_tools()).tools
    return str(init.protocolVersion), [
        t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools
    ]


def main() -> None:
    """Capture every configuration and write the inventory."""
    configurations: dict[str, dict[str, str]] = {}
    definitions: dict[str, dict] = {}
    protocol = ""
    for args in CONFIGURATIONS:
        with tempfile.TemporaryDirectory(prefix="am-inventory-") as home:
            protocol, tools = asyncio.run(list_tools(args, home))
        offered = {}
        for tool in tools:
            text = json.dumps(tool, sort_keys=True, ensure_ascii=False)
            digest = hashlib.sha256(text.encode()).hexdigest()[:12]
            offered[tool["name"]] = digest
            definitions.setdefault(tool["name"], {})[digest] = tool
        configurations[" ".join(args) or "(no level)"] = offered
    result = {
        "applemusic_mcp_version": importlib.metadata.version("applemusic-mcp"),
        "mcp_sdk_version": importlib.metadata.version("mcp"),
        "protocol_version": protocol,
        "configurations": configurations,
        "definitions": definitions,
    }
    text = json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    pathlib.Path(sys.argv[1]).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
EOF_INVENTORY
tart exec "$VM" /bin/zsh -c 'cd ~/am/src && export PATH=~/am/bin:$PATH UV_OFFLINE=1 UV_LOCKED=1 && uv run python ~/am/inventory.py ~/am/inventory.json 2>/dev/null && cat ~/am/inventory.json' > tool-inventory.new.json
diff docs/baseline/tool-inventory.json tool-inventory.new.json && echo identical
```

To compare another version, copy its source in step 2 instead. A tool whose hash changed has a different name, description, parameter or annotation.

| Configuration | Tools offered |
| --- | --- |
| `--level music` | config, library, playback, playlist |
| `--level music --allow-ui` | the same, plus catalog |
| `--level api`, with or without `--allow-ui` | catalog, config, discover, library, playback, playlist |
| `--level web`, `--level full`, no level | all seven: the six above, plus queue |

## Observed behaviour

Measured in the guest with the network blocked, by recorders outside the Python process: Endpoint Security events for processes and files (`eslogger`), a system-call trace for connections (`dtrace`), the packet filter log, and the log of the Keychain service. Before the measurements, each recorder had to catch a known event: a blocked connection by address and one by name, a write and a read of a test Keychain item from Python, a Keychain read by `security`, and one `osascript` call. All were caught, and no recording lost any process or file event.

### During the test suite

| Check | Run 1 | Run 2 | Criterion |
| --- | --- | --- | --- |
| External connections opened by the test processes | 0 | 0 | met |
| Keychain sessions opened by the test processes | 0 | 0 | met |

Criterion "no external connection and no Keychain access during the tests": met.

Besides Python, the suite starts only `osacompile` (24 times per run), which compiles AppleScript without running it. `osascript` is never started.

### Server start

Recorded at `206ec07`. Started over stdio with an empty `APPLEMUSIC_MCP_HOME`, at levels `music` and `full`, and asked only for its tool list: no other program started by the server, no connection, no Keychain session, no file written to `APPLEMUSIC_MCP_HOME`.

### Read calls

Recorded at `206ec07`. No Apple Account is signed in and no automation prompt is answered, so calls that ask Music.app for data end in a timeout. That is the expected result here.

| Level | Calls | Result |
| --- | --- | --- |
| `music` | config info and audit-log, library snapshot list | answered from local state, under 0.1 s |
| `music` | playlist list, folders and tracks; library favorites; playback now_playing, settings and airplay | AppleScript timeout, 30 s for each `osascript` call |
| `music` | library search | AppleScript timeout, then the level refuses the web request |
| `music` | library recently_added | the level refuses the web request |
| `music` | config status | answered in 99 s: tokens missing, automation "not asked yet" |
| `full` | library browse, catalog genres, discover charts, config list-storefronts | name lookup fails after 30 s, reported as an error |
| `full` | queue list, playback now_playing | AppleScript timeout, 30 s for each `osascript` call |
| `full` | config status | no answer within the client's 100 s limit |

At level `music` the 13 calls started 9 `osascript` processes and no other program. The server processes opened no external connection and no Keychain session, and created only empty directories in `APPLEMUSIC_MCP_HOME`. macOS opened Music.app in answer to the first AppleScript; Music.app and other system services then tried to reach their own servers and were blocked.

At level `full` the 7 calls started 3 `osascript` processes and no other program, with one session to the system name resolver, no external connection by the server, and no Keychain session. The queue call made macOS open Safari, which then tried to reach its own servers and was blocked.

## Differences from the previous reference

The previous reference, `206ec07`, gave 3107 passed, 3 skipped and 60 deselected, with 96% coverage (440 statements missed) and one Keychain session per run. The source commit adds three tests that check the Keychain opt-out, so 3110 pass, and the suite opens no Keychain session.

## Stop and delete the environment

```zsh
tart stop "$VM"
```

To use it again, start it with the `nohup tart run` and `until` lines of step 1, then block the network as described in step 4.

To remove it for good, check the name first. This deletes the VM and everything in it:

```zsh
tart list
tart delete "$VM"
```

The downloaded image stays in Tart's cache and makes the next creation faster. The host keeps only the files you saved: `suite-1.txt`, `suite-2.txt` and `tool-inventory.new.json`. Do not commit them.
