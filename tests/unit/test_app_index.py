"""services/app_index.py: open any installed app by its name, ask before guessing.

An exact name (or a name the app is known by) launches. Anything else that only
resembles an app is a question, never a launch. A shell, script host or system
tool is refused whatever shortcut points at it. The sources (Start apps, App
Paths, PATH) are read once and kept; entries that are not apps are dropped.
"""
from __future__ import annotations

import pytest

from agent_friday.services import app_index as ai

START_APPS_JSON = (
    '[{"Name":"100110603","AppID":"::{20D04FE0-3AEA-1069-A2D8-08002B30309D}\\\\\\\\?\\\\usb#vid_0e8d"},'
    '{"Name":"7-Zip File Manager","AppID":"{6D809377-6AF0-444B-8957-A3773F02200E}\\\\7-Zip\\\\7zFM.exe"},'
    '{"Name":"7-Zip Help","AppID":"{6D809377-6AF0-444B-8957-A3773F02200E}\\\\7-Zip\\\\7-zip.chm"},'
    '{"Name":"Figma","AppID":"com.squirrel.figma.Figma","Target":"C:\\\\Users\\\\x\\\\AppData\\\\Local\\\\Figma\\\\Figma.exe"},'
    '{"Name":"Calculator","AppID":"Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"},'
    '{"Name":"Visual Studio Code","AppID":"Microsoft.VisualStudioCode","Target":"C:\\\\Program Files\\\\Microsoft VS Code\\\\Code.exe"},'
    '{"Name":"Visual Studio 2022","AppID":"VisualStudio.4b5d2f2e","Target":"C:\\\\Program Files\\\\Microsoft Visual Studio\\\\2022\\\\Common7\\\\IDE\\\\devenv.exe"},'
    '{"Name":"Command Prompt","AppID":"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\\\cmd.exe"},'
    '{"Name":"Windows PowerShell","AppID":"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe"},'
    '{"Name":"Quick Notes","AppID":"{6D809377-6AF0-444B-8957-A3773F02200E}\\\\Tools\\\\cmd.exe"}]')


@pytest.fixture
def index():
    apps = ai.parse_start_apps(START_APPS_JSON)
    apps += [ai.App("obs64", r"C:\Program Files\obs-studio\bin\64bit\obs64.exe", "apppath")]
    return ai.AppIndex(apps)


def test_entries_that_are_not_apps_are_dropped():
    names = [a.name for a in ai.parse_start_apps(START_APPS_JSON)]
    assert "100110603" not in names, "a device is not an app"
    assert "7-Zip Help" not in names, "a help file is not an app"
    assert "Figma" in names and "7-Zip File Manager" in names
    assert ai.parse_start_apps("not json") == [] and ai.parse_start_apps('{"Name": "x"}') == []


def test_an_exact_name_launches_whatever_its_case_and_spacing(index):
    r = index.resolve("  figma ")
    assert r.kind == "launch" and r.app.name == "Figma"
    assert index.resolve("Calculator").kind == "launch"
    assert index.resolve("obs64").kind == "launch"


def test_a_name_that_only_resembles_an_app_is_a_question_not_a_launch(index):
    r = index.resolve("figmaa")
    assert r.kind == "ask" and [a.name for a in r.candidates] == ["Figma"]
    r = index.resolve("visual studio")
    assert r.kind == "ask" and {a.name for a in r.candidates} == {"Visual Studio Code", "Visual Studio 2022"}
    assert "Figma" in index.answer(index.resolve("figmaa"))


def test_a_name_like_nothing_installed_is_no_answer(index):
    assert index.resolve("photoshop").kind is None
    assert index.resolve("").kind is None


def test_a_shell_or_system_tool_is_refused_whatever_points_at_it(index):
    for name in ("Command Prompt", "Windows PowerShell", "Quick Notes"):
        r = index.resolve(name)
        assert r.kind == "refuse", name
    assert all(c.name not in ("Command Prompt", "Quick Notes") for c in index.resolve("command prompts").candidates)


def test_a_path_or_a_file_name_is_left_to_the_file_resolver(index):
    for target in ("budget.xlsx", r"C:\tools\figma", "~/notes", "report.pdf"):
        assert index.resolve(target).kind is None, target


def test_the_launch_command_opens_a_start_app_through_the_shell_and_a_file_app_directly(index):
    assert index.resolve("figma").app.command() == ["explorer.exe", r"shell:AppsFolder\com.squirrel.figma.Figma"]
    assert index.resolve("obs64").app.command() == [r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"]


def test_the_index_is_read_once_and_kept(monkeypatch):
    calls = []
    monkeypatch.setattr(ai, "_read_sources", lambda: calls.append(1) or [ai.App("Figma", "com.figma", "start", r"C:\Apps\Figma.exe")])
    ai.reset()
    assert ai.resolve("figma").kind == "launch"
    assert ai.resolve("figma").kind == "launch"
    assert len(calls) == 1
    ai.reset()


# ── in the open path and the gate ───────────────────────────────────────────

@pytest.fixture
def machine(monkeypatch, index):
    import subprocess
    from agent_friday.services import agent
    monkeypatch.setattr(ai, "_read_sources", lambda: list(index.apps))
    monkeypatch.setattr(agent.sys, "platform", "win32")
    monkeypatch.setattr(agent, "is_os_mode", lambda: False)
    launched = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, *a, **k: launched.append(list(cmd)))
    monkeypatch.setattr(agent.os, "startfile", lambda p: launched.append(["startfile", p]), raising=False)
    monkeypatch.setattr(agent, "_resolve_open_target", lambda t: None)
    ai.reset()
    yield agent, launched
    ai.reset()


def test_an_installed_app_opens_by_its_exact_name(machine):
    agent, launched = machine
    assert "launched **Figma**" in agent._perform_open("Figma")
    assert launched == [["explorer.exe", r"shell:AppsFolder\com.squirrel.figma.Figma"]]


def test_a_near_name_is_asked_about_and_nothing_launches(machine):
    agent, launched = machine
    assert "Did you mean **Figma**" in agent._perform_open("figmaa")
    assert "don't open **Command Prompt**" in agent._perform_open("Command Prompt")
    assert launched == []


def test_a_file_or_folder_of_that_name_wins_over_a_near_app_name(machine, monkeypatch, tmp_path):
    agent, launched = machine
    monkeypatch.setattr(agent, "_resolve_open_target", lambda t: str(tmp_path))
    assert "Did you mean" not in str(agent._perform_open("figmaa"))
    assert launched == [["startfile", str(tmp_path)]]


def test_the_gate_holds_an_indexed_launch_for_the_owner(machine):
    from agent_friday.governance.action_gate import INTERNAL, OUTWARD
    from agent_friday.services import open_safety
    assert open_safety.classify_open({"path": "Figma"})[0] == OUTWARD
    assert open_safety.classify_open({"path": "notepad"})[0] == INTERNAL, "the fixed list is unchanged"
    assert open_safety.classify_open({"path": "photoshop"})[0] == INTERNAL, "nothing to open"


# ── what a shortcut really runs (security critic, 11-29) ─────────────────────

@pytest.mark.parametrize("app", [
    ai.App("WSL", "Microsoft.WSL_8wekyb3d8bbwe!App", "start"),
    ai.App("Ubuntu", "CanonicalGroupLimited.Ubuntu_79rhkp1fndgsc!ubuntu", "start"),
    ai.App("Services", "services.msc", "start"),
    ai.App("Windows Defender Firewall with Advanced Security", "WF.msc", "start"),
    ai.App("Component Services", "comexp.msc", "start"),
    ai.App("Backup", r"{6D809377-6AF0-444B-8957-A3773F02200E}\Tools\backup.bat", "start"),
    ai.App("Tidy", r"{6D809377-6AF0-444B-8957-A3773F02200E}\Tools\tidy.ps1", "start"),
    ai.App("Greeter", r"{6D809377-6AF0-444B-8957-A3773F02200E}\Tools\greet.vbs", "start"),
    ai.App("Notes", r"{6D809377-6AF0-444B-8957-A3773F02200E}\Tools\notes.cmd", "start"),
    ai.App("Git Bash", r"C:\Program Files\Git\git-bash.exe", "start"),
    ai.App("git-bash", r"C:\Program Files\Git\git-bash.exe", "path"),
    ai.App("sh", r"C:\Program Files\Git\usr\bin\sh.exe", "path"),
    ai.App("python3", r"C:\Users\x\AppData\Local\Programs\Python\Python312\python3.exe", "path"),
    ai.App("python3.12", r"C:\Python312\python3.12.exe", "path"),
    ai.App("Console", r"C:\Windows\System32\mmc.exe", "apppath"),
    ai.App("Helper", r"C:\Tools\helper.com", "apppath"),
], ids=lambda a: a.name)
def test_a_shell_script_or_console_is_refused_whatever_its_shortcut_is_named(app):
    got = ai.AppIndex([app]).resolve(app.name)
    assert got.kind == "refuse", "%s -> %s launched" % (app.name, app.target)


@pytest.mark.parametrize("app", [
    ai.App("Calculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App", "start"),
    ai.App("Figma", "com.squirrel.figma.Figma", "start", r"C:\Users\x\AppData\Local\Figma\Figma.exe"),
    ai.App("7-Zip File Manager", r"{6D809377-6AF0-444B-8957-A3773F02200E}\7-Zip\7zFM.exe", "start"),
    ai.App("obs64", r"C:\Program Files\obs-studio\bin\64bit\obs64.exe", "apppath"),
], ids=lambda a: a.name)
def test_an_ordinary_program_still_launches(app):
    assert ai.AppIndex([app]).resolve(app.name).kind == "launch"


def test_a_refused_app_is_never_offered_as_a_near_name():
    idx = ai.AppIndex([ai.App("Services", "services.msc", "start"),
                       ai.App("Service Desk", r"C:\Apps\desk.exe", "apppath")])
    got = idx.resolve("service")            # near both names; only the one that is not refused is offered
    assert got.kind == "ask" and [a.name for a in got.candidates] == ["Service Desk"]


# ── the chat fast path: a question is not an app (security critic, 11-29) ────

@pytest.fixture
def weather(machine, monkeypatch):
    agent, launched = machine
    apps = [ai.App("Weather", "Microsoft.BingWeather_8wekyb3d8bbwe!App", "start"),
            ai.App("Sticky Notes", "Microsoft.MicrosoftStickyNotes_8wekyb3d8bbwe!App", "start")]
    monkeypatch.setattr(ai, "_read_sources", lambda: apps)
    ai.reset()
    return agent, launched


@pytest.mark.parametrize("said", ["show me the weather", "show me my notes", "bring up the weather",
                                  "go to notes", "open my notes", "open the wether"])
def test_a_question_that_names_an_app_falls_through_to_the_model(weather, said):
    agent, launched = weather
    assert agent._maybe_handle_open_intent(said) is None
    assert launched == []


@pytest.mark.parametrize("said", ["open weather", "launch Weather", "please open up the weather"])
def test_an_explicit_open_of_an_exact_name_launches_from_chat(weather, said):
    agent, launched = weather
    assert "launched **Weather**" in agent._maybe_handle_open_intent(said)
    assert launched == [["explorer.exe", r"shell:AppsFolder\Microsoft.BingWeather_8wekyb3d8bbwe!App"]]


# ── an id that hides what it runs is judged by its real target, or refused ────

GIT_BASH_ID = "Microsoft.AutoGenerated.{0FDD9C6B-656B-0F1F-AB08-B1CDBB7067B3}"


@pytest.mark.parametrize("app", [
    ai.App("Git Bash", GIT_BASH_ID, "start", r"C:\Program Files\Git\git-bash.exe"),
    ai.App("Git CMD", "Microsoft.AutoGenerated.{1A2B3C4D-0000-0000-0000-000000000001}", "start",
           r"C:\Program Files\Git\git-cmd.exe"),
    ai.App("Node.js command prompt", "Microsoft.AutoGenerated.{499EE7CA-0000-0000-0000-000000000002}", "start",
           r"C:\Windows\System32\cmd.exe"),
    ai.App("Task Scheduler", "Microsoft.AutoGenerated.{5A6B7C8D-0000-0000-0000-000000000003}", "start",
           r"C:\Windows\System32\taskschd.msc"),
    ai.App("Computer Management", "Microsoft.AutoGenerated.{6A6B7C8D-0000-0000-0000-000000000004}", "start",
           r"C:\Windows\System32\compmgmt.msc"),
    ai.App("IDLE (Python 3.12 64-bit)", "Microsoft.AutoGenerated.{7A6B7C8D-0000-0000-0000-000000000005}", "start",
           r"C:\Python312\pythonw.exe"),
    ai.App("Git Bash", GIT_BASH_ID, "start"),                          # its target not visible
    ai.App("Run", "Microsoft.Windows.Shell.RunDialog", "start"),        # no target at all
], ids=lambda a: "%s|%s" % (a.name, a.runs or "no target"))
def test_a_start_entry_is_judged_by_what_it_really_runs(app):
    assert ai.AppIndex([app]).resolve(app.name).kind == "refuse"


def test_a_start_entry_whose_real_target_is_an_ordinary_program_launches():
    app = ai.App("Spotify", "Microsoft.AutoGenerated.{8A6B7C8D-0000-0000-0000-000000000006}", "start",
                 r"C:\Users\x\AppData\Roaming\Spotify\Spotify.exe")
    assert ai.AppIndex([app]).resolve("Spotify").kind == "launch"


def test_the_start_list_carries_each_entry_s_real_target():
    import json
    rows = json.dumps([{"Name": "Git Bash", "AppID": GIT_BASH_ID,
                        "Target": r"C:\Program Files\Git\git-bash.exe"}])
    (app,) = ai.parse_start_apps(rows)
    assert app.runs == r"C:\Program Files\Git\git-bash.exe"
    assert ai.AppIndex([app]).resolve("git bash").kind == "refuse"
    assert "TargetParsingPath" in ai._START_APPS_PS
