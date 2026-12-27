"""Window in English and Spanish: dictionary parity, every key used exists, no Spanish left in app.js, installer language,
and voice notes that stop after one message (only a call keeps listening)."""

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[3]
"""The `app/` folder."""

FRONTEND = APP_DIR / "frontend"
"""The window's static files."""

I18N_JS = (FRONTEND / "js" / "i18n.js").read_text(encoding="utf-8")
"""Dictionaries."""

APP_JS = (FRONTEND / "js" / "app.js").read_text(encoding="utf-8")
"""Window logic."""

INDEX = (FRONTEND / "index.html").read_text(encoding="utf-8")
"""Window markup."""

ISS = (APP_DIR.parent / "packaging" / "IgniteAutopilot.iss").read_text(encoding="utf-8")
"""Installer script."""


def string_keys(language: str) -> set[str]:
    """Keys of STRINGS[language] in i18n.js."""
    block = I18N_JS.split(f"        {language}: {{", 1)[1].split("\n        },", 1)[0]
    return set(re.findall(r"(?:^|\s|,)(\w+): ['\"]", block))


def data_block(language: str) -> str:
    """Source of DATA[language] in i18n.js."""
    data = I18N_JS.split("const DATA = {", 1)[1]
    return data.split(f"        {language}: {{", 1)[1].split("\n        },\n", 1)[0]


def test_pending_proposals_stay_out_of_the_chat():
    """Only the on-demand proposal list can display vote cards and reasons."""
    poll = APP_JS.split("async function pollRun(run)", 1)[1].split("function handleEvent", 1)[0]
    assert "event.data?.proposal_release" in poll
    assert "api('cancel', run.id)" in poll and "api('decide'" not in poll
    assert "state.run = null;\n        onInput();" in poll
    results = APP_JS.split("case 'tool_result':", 1)[1].split("case 'error':", 1)[0]
    assert "appendApproval" not in results
    assert "appendApproval(proposal.run_id" in APP_JS
    assert "if (container && data.proposal_release && result.status === 403)" in APP_JS


def test_strings_exist_in_both_languages():
    """English and Spanish define exactly the same keys."""
    en, es = string_keys("en"), string_keys("es")
    assert len(en) > 100 and en == es, f"missing in es: {sorted(en - es)}; missing in en: {sorted(es - en)}"


def test_data_lists_exist_in_both_languages():
    """Every list (phrases, approval cards, welcome, suggestions) exists for both languages."""
    names = ("phrasesStart", "phrasesMiddle", "phrasesEnd", "phrasesByTopic", "serverPhrases", "actionLabels",
             "argLabels", "riskNotes", "welcomeCapabilities", "suggestions")
    for language in ("en", "es"):
        block = data_block(language)
        assert all(f"{name}:" in block for name in names), language


def test_every_key_used_by_the_window_exists():
    """Keys used with t('…'), L('…') and data-i18n* attributes are defined."""
    keys = string_keys("en")
    used = set(re.findall(r"\bt\('(\w+)'", APP_JS))
    used |= set(re.findall(r"data-i18n(?:-title|-placeholder|-aria)?=\"(\w+)\"", INDEX))
    used |= {key for pair in re.findall(r"t\([^()]*\? '(\w+)' : '(\w+)'\)", APP_JS) for key in pair}
    assert used and used <= keys, f"undefined keys: {sorted(used - keys)}"
    lists = set(re.findall(r"\bL\('(\w+)'\)", APP_JS))
    assert lists and all(f"{name}:" in data_block("en") for name in lists)


def test_no_spanish_left_in_app_js():
    """User-facing text lives in i18n.js; app.js only keeps the language names of the switch."""
    code = re.sub(r"/\*.*?\*/|^\s*//.*$", "", APP_JS, flags=re.S | re.M)
    leftovers = [line.strip() for line in code.splitlines() if re.search(r"[áéíóúñ¿¡]", line) and "Español" not in line]
    assert not leftovers, leftovers


def test_i18n_loads_before_the_app_and_the_switch_reaches_the_engine():
    """i18n.js runs before app.js; the switch calls set_language and the status keeps the window in sync."""
    assert INDEX.index('src="js/i18n.js"') < INDEX.index('src="js/app.js"')
    assert "api('set_language', code)" in APP_JS and "syncLanguage(status.profile)" in APP_JS


def test_installer_offers_english_and_spanish_and_hands_the_choice_to_the_app():
    """English is the default, the dialog always shows, and the choice is written for the engine to apply."""
    languages = ISS.split("[Languages]", 1)[1].split("[", 1)[0]
    assert languages.index('"english"') < languages.index('"spanish"')
    assert "ShowLanguageDialog=yes" in ISS and "UsePreviousLanguage=no" in ISS
    assert "install_language" in ISS and "ActiveLanguage = 'spanish'" in ISS
    for key in ("AutostartTask", "StartupGroup", "InstallWebView2", "DbtVenvStatus", "DbtVenvFailed"):
        assert f"english.{key}=" in ISS and f"spanish.{key}=" in ISS


def test_voice_note_stops_after_one_message():
    """The mic records one note; only call mode loops back to listening."""
    start = APP_JS.split("async function startRecording(", 1)[1].split("\n    async function ", 1)[0]
    assert "state.voiceLoop = true" not in start
    stop = APP_JS.split("async function stopRecording(", 1)[1].split("\n    function ", 1)[0]
    assert "state.voiceLoop || state.callActive" not in stop and "releaseMic()" in stop
    call = APP_JS.split("function startCall(", 1)[1].split("\n    function ", 1)[0]
    assert "state.voiceLoop = true" in call
