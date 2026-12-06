"""Friday recognises the screens where a slip costs most (NS-20.6-3): Windows settings and system tools, software
installers, permission prompts, and health sites. Recognising one never blocks it: desktop actions there ask each
time, and a health site is offered with the safer reader and no pictures (spec friday_operates_websites C4, O3)."""
from __future__ import annotations

import pytest

from agent_friday.services import sensitive_context as sc


@pytest.mark.parametrize("app", ["SystemSettings.exe", "control.exe", "mmc.exe", "regedit.exe", "C:\\Windows\\regedit.exe",
                                 "taskmgr.exe", "services.exe", "gpedit.exe", "useraccountcontrolsettings.exe"])
def test_windows_settings_and_system_tools_are_system_settings(app):
    assert sc.desktop_kind(app) == "system_settings"


@pytest.mark.parametrize("app", ["msiexec.exe", "setup.exe", "vlc-3.0.21-win64-setup.exe", "ZoomInstallerFull.exe",
                                 "installer.exe", "install.exe", "uninstall.exe", "unins000.exe"])
def test_installers_are_installers(app):
    assert sc.desktop_kind(app) == "installer"


@pytest.mark.parametrize("app", ["consent.exe", "CredentialUIBroker.exe", "credwiz.exe"])
def test_permission_prompts_are_permission_dialogs(app):
    assert sc.desktop_kind(app) == "permission_dialog"


@pytest.mark.parametrize("app", ["notepad.exe", "chrome.exe", "excel.exe", "code.exe", "outlook.exe", "", None])
def test_ordinary_apps_are_not_sensitive(app):
    assert sc.desktop_kind(app) is None


@pytest.mark.parametrize("site", ["mychart.org", "examplehealth.org", "springfieldclinic.com", "stmaryshospital.org",
                                  "medicalportal.example", "mypharmacy.com", "patientgateway.org", "kp.org",
                                  "mayoclinic.org", "followmyhealth.com", "athenahealth.com",
                                  # major portals with no health word in the name
                                  "myuhc.com", "aetna.com", "anthem.com", "zocdoc.com", "labcorp.com",
                                  "questdiagnostics.com", "nhs.uk", "va.gov", "cvs.com", "walgreens.com"])
def test_health_sites_are_health(site):
    assert sc.web_kind(site) == "health"


@pytest.mark.parametrize("site", ["example.com", "github.com", "bbc.co.uk", "amazon.com", "", None])
def test_ordinary_sites_are_not_health(site):
    assert sc.web_kind(site) is None


def test_a_health_site_is_offered_with_the_local_reader_and_no_pictures():
    assert sc.suggested_site_settings("health") == {"readers": "local_only", "pictures": "never", "keep_sign_in": False}
    assert sc.suggested_site_settings(None) == {}


def test_a_windows_app_frame_is_a_screen_that_asks():
    assert sc.desktop_kind("ApplicationFrameHost.exe") == "app_frame"
