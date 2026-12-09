"""TC-B16 (setup half): the gw_uplink block that setup_mosquitto.sh writes and setup_uplink.sh
rewrites agree with each other and with the interop tests, and setup_uplink.sh upgrades a gateway
set up before Iteration 5 without touching the other blocks."""
import re
import subprocess
from pathlib import Path

from tests.brokers import UPLINK_ACL

SETUP = Path(__file__).resolve().parents[3] / "tools" / "Fixed-Gateway-Setup"
OLD = """# Local gateway services (loopback listener only)
user gw_services
topic read  mm/fixed/+/telemetry
topic write mm/fixed/+/command

# The uplink bridge (gateway/uplink): forwards alerts and statuses to the cloud
user gw_uplink
topic read  mm/fixed/+/alert
topic read  mm/fixed/+/status
"""


def rewrite_script() -> str:
    text = (SETUP / "setup_uplink.sh").read_text()
    return re.search(r'^python3 - "\$SERVICES_ACL" <<\'EOF\'\n.*?^EOF$', text, re.S | re.M).group(0)


def uplink_lines(acl: str) -> str:
    block = acl.split("user gw_uplink\n", 1)[1]
    return "".join(line + "\n" for line in block.splitlines() if line.startswith("topic "))


def test_both_setup_scripts_write_the_same_gw_uplink_lines():
    mosquitto = (SETUP / "setup_mosquitto.sh").read_text()
    assert uplink_lines(mosquitto.split("<<'EOF'\n# Local gateway services")[1].split("\nEOF")[0] + "\n") == UPLINK_ACL
    assert uplink_lines(rewrite_script()) == UPLINK_ACL


def test_setup_uplink_upgrades_an_existing_acl_once(tmp_path):
    acl = tmp_path / "services.acl"
    acl.write_text(OLD)
    for _ in range(2):  # run twice: the same result
        subprocess.run(["bash", "-c", rewrite_script()], env={"SERVICES_ACL": str(acl), "PATH": "/usr/bin:/bin"},
                       check=True)
    text = acl.read_text()
    assert text.count("user gw_uplink") == 1 and text.count("# The uplink bridge") == 1
    assert uplink_lines(text) == UPLINK_ACL
    assert text.startswith(OLD.split("\n\n")[0] + "\n\n")  # gw_services untouched
