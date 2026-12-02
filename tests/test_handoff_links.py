"""Tests for Shareable Handoff Links (?to=&subject=&body=).

Pins the ?to=&subject=&body= contract between the copy control, the one-shot
applier (prefill only — a replayed handoff must never auto-send to the bus),
the recipient/subject/body bounds, the direct click wiring (no new inline
handlers), and the real control IDs in public/index.html.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HTML = (REPO / "public" / "index.html").read_text()


def test_share_button_present_and_wired():
    assert 'id="copyHandoffLinkBtn"' in HTML
    assert 'aria-label="Copy shareable handoff link"' in HTML
    assert "getElementById('copyHandoffLinkBtn')" in HTML
    assert "addEventListener('click'" in HTML
    assert 'id="bus-recipient"' in HTML
    assert 'id="bus-subject"' in HTML
    assert 'id="bus-body"' in HTML


def test_oneshot_applier_prefill_only():
    assert "function applyHandoffFromURL()" in HTML
    assert "function copyHandoffLink(" in HTML
    assert "function buildHandoffLink()" in HTML
    assert "__handoffConsumed" in HTML
    assert "applyHandoffFromURL();" in HTML
    assert "never" in HTML.lower()
    # No auto-send path: the applier never calls the send routine.
    after = HTML.split("function applyHandoffFromURL(")[1].split("function buildHandoffLink(")[0]
    assert "postAgentBusHandoff" not in after


def test_values_validated_and_bounded():
    assert ".slice(0, 80)" in HTML
    assert ".slice(0, 200)" in HTML
    assert ".slice(0, 2000)" in HTML
    for rid in ("muse-wonder", "antigravity-lead", "hermes-gateway", "all-agents"):
        assert rid in HTML, f"missing recipient {rid}"


def test_no_new_inline_handlers_for_handoff():
    assert HTML.count('id="copyHandoffLinkBtn"') == 1
    assert "onclick=\"copyHandoffLink" not in HTML
    assert "onclick=\"buildHandoffLink" not in HTML
    assert "onclick=\"applyHandoffFromURL" not in HTML


def test_send_path_untouched():
    assert 'onclick="postAgentBusHandoff()"' in HTML
