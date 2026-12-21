import plistlib

from tidytabs.schedule import LABEL, schedule_off, schedule_on


class FakeRun:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)

        class Done:
            returncode = 0
            stderr = ""

        return Done()


def test_schedule_on_writes_an_hourly_launch_agent_and_loads_it(tmp_path):
    run = FakeRun()
    plist_path = schedule_on(
        agents_dir=tmp_path / "LaunchAgents", log_dir=tmp_path / "data",
        python="/venv/bin/python", browser="brave", uid=501, run=run,
    )
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["Label"] == LABEL
    assert plist["ProgramArguments"] == ["/venv/bin/python", "-m", "tidytabs.cli", "tidy", "--browser", "brave"]
    assert plist["StartInterval"] == 3600
    assert plist["StandardOutPath"] == str(tmp_path / "data" / "tidy.log")
    assert run.calls[-1] == ["launchctl", "bootstrap", "gui/501", str(plist_path)]


def test_schedule_off_unloads_and_removes_the_agent(tmp_path):
    run = FakeRun()
    plist_path = schedule_on(agents_dir=tmp_path, log_dir=tmp_path, python="p", browser="brave", uid=501, run=run)
    assert schedule_off(agents_dir=tmp_path, uid=501, run=run) is True
    assert run.calls[-1] == ["launchctl", "bootout", f"gui/501/{LABEL}"]
    assert not plist_path.exists()


def test_schedule_off_when_not_scheduled(tmp_path):
    assert schedule_off(agents_dir=tmp_path, uid=501, run=FakeRun()) is False
