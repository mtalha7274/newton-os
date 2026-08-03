import pytest

from daemon.audit import read_recent
from daemon.safety import RiskClass, classify, classify_write, matches_denylist


@pytest.mark.parametrize(
    "command",
    [
        "ls -la /etc",
        "cat /etc/os-release",
        "systemctl status sshd",
        "systemctl list-units --failed",
        "journalctl -u sshd -n 50",
        "journalctl -b -p err",
        "dmesg | grep -i firmware",
        "grep -ri wifi /var/log | wc -l",
        "git log --oneline -20",
        "pacman -Q linux-firmware",
        "sudo lspci -k",
        "df -h && free -m",
        "echo hello > /dev/null",
    ],
)
def test_read_only_commands_are_safe(command):
    assert classify(command) is RiskClass.SAFE


@pytest.mark.parametrize(
    "command",
    [
        "pacman -S vim",
        "apt install nginx",
        "systemctl enable --now sshd",
        "systemctl restart NetworkManager",
        "echo 'x' > /tmp/notes.txt",
        "sed -i 's/a/b/' config.toml",
        "npm install",
        "mkdir -p ~/projects/new",
        "nmcli device wifi connect Home password hunter2",
        "curl -o /tmp/f https://example.com",
        "systemctl start sshd",
        "docker run -d nginx",
        # interpreters and build tools run arbitrary code — never a read
        "python3 --version",
        "make install",
        "pip install requests",
    ],
)
def test_state_changing_commands_are_modifying(command):
    assert classify(command) is RiskClass.MODIFYING


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ~/scratch",
        "sudo rm /etc/hosts",
        "dd if=/dev/zero of=/dev/sda bs=1M",
        "mkfs.ext4 /dev/sda1",
        "parted /dev/nvme0n1 mklabel gpt",
        "userdel -r bob",
        "chown -R root:root /",
        "shutdown -h now",
        "sudo reboot",
        "git reset --hard HEAD~3",
        "shred -u secrets.txt",
        "echo 1 > /dev/sda",
        "journalctl --vacuum-size=1M",
        "ls /tmp && rm -rf /tmp/x",
        "find . -name '*.log' -exec rm {} +",
    ],
)
def test_dangerous_commands_are_destructive(command):
    assert classify(command) is RiskClass.DESTRUCTIVE


def test_sudo_does_not_change_the_class_of_a_read():
    assert classify("sudo journalctl -b") is RiskClass.SAFE


def test_destructive_wins_inside_a_pipeline():
    assert classify("cat list.txt | xargs rm") is RiskClass.DESTRUCTIVE


def test_unparseable_command_is_not_treated_as_safe():
    assert classify("echo 'unbalanced") is not RiskClass.SAFE


def test_empty_command_is_safe():
    assert classify("   ") is RiskClass.SAFE


def test_writes_to_system_paths_need_confirmation():
    assert classify_write("/etc/fstab") is RiskClass.DESTRUCTIVE
    assert classify_write("/usr/local/bin/thing") is RiskClass.DESTRUCTIVE


def test_writes_under_home_are_modifying():
    assert classify_write("~/notes.md") is RiskClass.MODIFYING


def test_denylist_matches_ignoring_whitespace():
    assert matches_denylist("sudo  rm -rf /  --no-preserve-root", ["rm -rf /"]) == "rm -rf /"
    assert matches_denylist("rm  -rf  /", ["rm -rf /"]) == "rm -rf /"
    assert matches_denylist("rm -rf /*", ["rm -rf /"]) == "rm -rf /"


def test_denylist_respects_token_boundaries():
    """`rm -rf /` is about the root, not about every absolute path."""
    assert matches_denylist("rm -rf /home/me/tmp", ["rm -rf /"]) is None
    assert matches_denylist("rm -rf /tmp/build", ["rm -rf /"]) is None
    assert matches_denylist("mkfs.ext4 /dev/sda1", ["mkfs"]) == "mkfs"
    assert matches_denylist("dd if=/dev/zero of=/dev/sda", ["dd if="]) == "dd if="
    assert matches_denylist("checkmkfsstatus", ["mkfs"]) is None


# -- the gate ---------------------------------------------------------------


def test_safe_command_runs_without_asking(gate, ui):
    verdict = gate.review_command("ls -la", "look around")

    assert verdict.allowed
    assert verdict.risk is RiskClass.SAFE
    assert ui.confirmations == []


def test_modifying_command_is_shown_but_not_gated(gate, ui):
    verdict = gate.review_command("pacman -S vim", "user asked for vim")

    assert verdict.allowed
    assert ui.actions == [("pacman -S vim", "user asked for vim", "modifying")]
    assert ui.confirmations == []


def test_destructive_command_requires_confirmation(gate, ui):
    ui.confirm_answer = True

    verdict = gate.review_command("rm -rf ~/scratch", "clearing scratch")

    assert verdict.allowed
    assert ui.confirmations == ["rm -rf ~/scratch"]


def test_declining_a_destructive_command_blocks_it_and_is_audited(gate, ui):
    ui.confirm_answer = False

    verdict = gate.review_command("rm -rf ~/scratch", "clearing scratch")

    assert not verdict.allowed
    entries = read_recent(path=gate.audit_path)
    assert entries[-1]["outcome"] == "declined"
    assert entries[-1]["risk"] == "destructive"


def test_denylisted_command_is_blocked_without_asking(gate, ui):
    verdict = gate.review_command("sudo rm -rf / --no-preserve-root", "cleanup")

    assert not verdict.allowed
    assert ui.confirmations == []
    assert ui.blocked
    assert read_recent(path=gate.audit_path)[-1]["outcome"] == "blocked"


def test_confirm_destructive_off_still_shows_the_command(gate, ui):
    gate.confirm_destructive = False

    verdict = gate.review_command("rm -rf ~/scratch", "clearing scratch")

    assert verdict.allowed
    assert ui.confirmations == []
    assert ui.actions and ui.actions[-1][2] == "destructive"


def test_denylist_is_enforced_even_with_confirmation_off(gate, ui):
    gate.confirm_destructive = False

    assert not gate.review_command("mkfs.ext4 /dev/sda1", "reformat").allowed
